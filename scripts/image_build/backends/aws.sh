# AWS EC2 backend for build_image.sh. Sourced by the core; the contract is in
# build_image.sh's header.
#
# Config (config.env):
#   AWS_BUILD_REGION     every call names it; a profile's default never decides
#   AWS_BUILD_SUBNET_ID  a public subnet of the build VPC (not the lab VPC)
#   AWS_BUILD_SG_ID      admits SSH from the build host only
# Recipe: BASE_AWS=<owner>:<AMI name glob> (owner: self, amazon or an account
# ID), AWS_INSTANCE_TYPE, DISK_GB (AWS_DISK_GB overrides it here), OS_FAMILY.
#
# Reads go through `query`. Everything that creates, changes or deletes a
# resource goes through `mutate`, and so do the waiters: they only wait on what
# a mutation made, so a dry run has nothing to wait for. Every call names
# --region and --output; a scalar is read with --query and --output text.
#
# The build instance and its volumes carry exactly image-build=<run ID> and
# image-build-expires=<yyyymmddhhmm UTC>. Every EBS volume the launch creates,
# including any the base AMI maps besides its root, is deleted when the
# instance is terminated, so no cleanup looks for volumes. The image maps
# those extra volumes with the base AMI's own setting, not the build's. The
# image and its snapshots carry image-build-recipe and image-build-commit
# instead: the product never expires.
#
# A Linux build VM ends by itself MAX_RUN_MINUTES after its launch: a timer in it
# (guest/aws-max-run.sh) shuts it down, and it is launched so that a shutdown
# terminates it. The seal removes the timer, so that no image has it. A Windows
# build VM has no such timer.

# The config keys this backend reads (the core imports only these).
BACKEND_CONFIG_PREFIX=AWS_

# One `aws ec2 wait image-available` gives up after 10 minutes (40 x 15 s);
# a Windows AMI can take longer, so it is re-run while the AMI is pending. The stop
# before it, up to 10 minutes more, needs no room in the VM's time limit: by then
# the seal has removed the timer.
_AWS_IMAGE_WAIT_ROUNDS=6
BACKEND_SAVE_MINUTES=$((_AWS_IMAGE_WAIT_ROUNDS * 10))

# JSON for --tag-specifications: each resource type in $1 (space-separated)
# gets the key/value pairs that follow. Values are held to AWS's tag alphabet,
# which has no character JSON needs escaped.
_aws_tag_specs() {
  local types="$1" type tags="" sep="" out="" re='^[A-Za-z0-9 +=._:/@-]{1,256}$'
  shift
  while [ $# -gt 0 ]; do
    [[ "$2" =~ $re ]] || die "aws: tag $1='$2' has a character AWS does not allow in a tag value"
    tags+="$sep{\"Key\":\"$1\",\"Value\":\"$2\"}"
    sep=","
    shift 2
  done
  sep=""
  for type in $types; do
    out+="$sep{\"ResourceType\":\"$type\",\"Tags\":[$tags]}"
    sep=","
  done
  printf '[%s]\n' "$out"
}

# Write the first-boot user data that admits the build key.
#   Linux: cloud-config creates `builder` with the key and passwordless sudo, and
#   arms the timer that ends the VM at $3 (Unix time).
#   Windows: EC2Launch v2 runs the <powershell> block as SYSTEM: it installs
#   OpenSSH Server, writes administrators_authorized_keys (readable only by
#   Administrators and SYSTEM, as sshd requires), starts sshd and opens tcp/22.
_aws_user_data() {
  local pubkey="$1" out="$2" deadline="$3"
  if [ "$OS_FAMILY" = linux ]; then
    {
      printf '#cloud-config\n'
      printf 'users:\n'
      printf '  - name: builder\n'
      printf '    shell: /bin/bash\n'
      printf '    lock_passwd: true\n'
      printf '    sudo: "ALL=(ALL) NOPASSWD:ALL"\n'
      printf '    ssh_authorized_keys:\n'
      printf '      - "%s"\n' "$pubkey"
      printf 'ssh_pwauth: false\n'
      printf 'write_files:\n'
      printf '  - path: /usr/local/sbin/image-build-max-run\n'
      printf "    permissions: '0755'\n"
      printf '    content: |\n'
      sed 's/^/      /' "$SCRIPT_DIR/guest/aws-max-run.sh"
      printf 'runcmd:\n'
      printf '  - [/usr/local/sbin/image-build-max-run, arm, "%s"]\n' "$deadline"
    } > "$out"
  else
    {
      printf '<powershell>\n'
      printf "\$key = '%s'\n" "$pubkey"
      cat <<'EOF'
$ErrorActionPreference = 'Stop'
Add-WindowsCapability -Online -Name 'OpenSSH.Server~~~~0.0.1.0' | Out-Null
$dir = Join-Path $env:ProgramData 'ssh'
New-Item -ItemType Directory -Force -Path $dir | Out-Null
$keys = Join-Path $dir 'administrators_authorized_keys'
Set-Content -LiteralPath $keys -Value $key -Encoding ascii
# S-1-5-32-544 Administrators, S-1-5-18 SYSTEM: language-independent names.
icacls.exe $keys /inheritance:r /grant '*S-1-5-32-544:F' /grant '*S-1-5-18:F' | Out-Null
if ($LASTEXITCODE -ne 0) { throw "icacls exited $LASTEXITCODE" }
Set-Service -Name sshd -StartupType Automatic
Start-Service -Name sshd
if (Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue) {
  Enable-NetFirewallRule -Name 'OpenSSH-Server-In-TCP'
} else {
  New-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -DisplayName 'OpenSSH Server (sshd)' -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22 | Out-Null
}
</powershell>
EOF
    } > "$out"
  fi
}

# Terminate one instance after re-reading its tags.
#   own      the image-build tag must equal this run's RUN_ID.
#   expired  the image-build tag must be a run ID and image-build-expires must
#            be in the past (the reaper's re-check).
# An instance that is already terminated needs nothing more. A reap sets no
# RUN_ID, hence the defaults (the placeholder is only read in a build's dry run).
_aws_terminate() {
  local id="$1" mode="$2" row state tag expires now
  row="$(query "running"$'\t'"${RUN_ID:-}"$'\t'"${BUILD_EXPIRES_UTC:-}" \
    aws ec2 describe-instances --region "$AWS_BUILD_REGION" --instance-ids "$id" \
    --query "Reservations[0].Instances[0].[State.Name, Tags[?Key=='image-build'].Value | [0], Tags[?Key=='image-build-expires'].Value | [0]]" \
    --output text)"
  IFS=$'\t' read -r state tag expires <<< "$row"
  case "$mode" in
    own)
      [ "$tag" = "$RUN_ID" ] \
        || die "aws: $id carries image-build='$tag', not this run's $RUN_ID; not terminated"
      ;;
    expired)
      now="$(date -u +%Y%m%d%H%M)"
      [[ "$tag" =~ ^ib-[0-9]{12}-[0-9a-f]{4}([0-9a-f]{12})?$ ]] \
        || die "aws: $id carries image-build='$tag', not a build run ID; not terminated"
      [[ "$expires" =~ ^[0-9]{12}$ ]] && [ "$expires" -lt "$now" ] \
        || die "aws: $id has image-build-expires='$expires', not expired (now $now); not terminated"
      ;;
  esac
  case "$state" in
    terminated) return 0 ;;
    pending|running|stopping|stopped|shutting-down) ;;
    *) die "aws: $id is in state '$state'; not terminated" ;;
  esac
  mutate aws ec2 terminate-instances --region "$AWS_BUILD_REGION" --instance-ids "$id" \
    --query 'TerminatingInstances[0].CurrentState.Name' --output text >&2
  mutate aws ec2 wait instance-terminated --region "$AWS_BUILD_REGION" --instance-ids "$id" \
    --output json >&2
}

backend_check_config() {
  local rc=0
  if ! [[ "${AWS_BUILD_REGION:-}" =~ ^[a-z]{2}(-[a-z]+)+-[0-9]+$ ]]; then
    echo "aws: AWS_BUILD_REGION must be a region name such as us-east-1 (got '${AWS_BUILD_REGION:-}')" >&2
    rc=1
  fi
  if ! [[ "${AWS_BUILD_SUBNET_ID:-}" =~ ^subnet-[0-9a-f]+$ ]]; then
    echo "aws: AWS_BUILD_SUBNET_ID must be a subnet ID, subnet-... (got '${AWS_BUILD_SUBNET_ID:-}')" >&2
    rc=1
  fi
  if ! [[ "${AWS_BUILD_SG_ID:-}" =~ ^sg-[0-9a-f]+$ ]]; then
    echo "aws: AWS_BUILD_SG_ID must be a security group ID, sg-... (got '${AWS_BUILD_SG_ID:-}')" >&2
    rc=1
  fi
  if [ "$DRY_RUN" != 1 ] && ! command -v aws >/dev/null 2>&1; then
    echo "aws: the AWS CLI (aws, v2) is not on PATH" >&2
    rc=1
  fi
  return "$rc"
}

# <owner>:<glob>: the newest available AMI of that owner whose name matches.
backend_resolve_base() {
  local owner="${1%%:*}" glob="${1#*:}" id
  if [ "$owner" = "$1" ] || [ -z "$owner" ] || [ -z "$glob" ]; then
    die "aws: BASE_AWS must be <owner>:<AMI name glob> (got '$1')"
  fi
  # A comma would split the filter into two values.
  [[ "$glob" != *,* ]] || die "aws: BASE_AWS's name glob may not contain ',' (got '$glob')"
  id="$(query ami-dryrunbase aws ec2 describe-images --region "$AWS_BUILD_REGION" \
    --owners "$owner" --filters "Name=name,Values=$glob" Name=state,Values=available \
    --query 'sort_by(Images, &CreationDate)[-1].ImageId' --output text)"
  if [ -z "$id" ] || [ "$id" = None ]; then
    die "aws: no available AMI named '$glob' owned by $owner in $AWS_BUILD_REGION"
  fi
  [[ "$id" =~ ^ami-[0-9a-z]+$ ]] || die "aws: describe-images returned '$id' for '$glob', not one AMI ID"
  printf '%s\n' "$id"
}

# AMI $1's name for its root device.
_aws_root_device() {
  query /dev/sda1 aws ec2 describe-images --region "$AWS_BUILD_REGION" \
    --image-ids "$1" --query 'Images[0].RootDeviceName' --output text
}

# Whether the recipe's disk holds base AMI $1. EC2 refuses a root volume smaller
# than the snapshot it is made from. The size the AMI maps is usually that of the
# snapshot, but an AMI may map more: only the snapshot decides.
_aws_check_disk() {
  local disk="${AWS_DISK_GB:-$DISK_GB}" what="the size of base $1" root mapped size snapshot
  check_read root "$what" "" _aws_root_device "$1" || return
  check_read mapped "$what" "" query "$disk"$'\tsnap-dryrun' \
    aws ec2 describe-images --region "$AWS_BUILD_REGION" --image-ids "$1" \
    --query "Images[0].BlockDeviceMappings[?DeviceName=='$root'] | [0].Ebs.[VolumeSize, SnapshotId]" --output text || return
  IFS=$'\t' read -r size snapshot <<<"$mapped"
  if is_posint "$size" && [ "$size" -le "$disk" ]; then
    return 0
  fi
  # Most owners of a public AMI do not let others read its snapshot, which AWS
  # then says does not exist.
  check_read size "$what (its AMI maps $size GB, and the recipe asks for $disk)" "" query "$disk" \
    aws ec2 describe-snapshots --region "$AWS_BUILD_REGION" --snapshot-ids "$snapshot" \
    --query 'Snapshots[0].VolumeSize' --output text || return
  if ! is_posint "$size"; then
    check_warning "$what"
  elif [ "$size" -gt "$disk" ]; then
    echo "aws: base $1 needs a disk of at least $size GB, and the recipe asks for $disk (DISK_GB, or AWS_DISK_GB for AWS alone)" >&2
    return 1
  fi
}

# Whether the build subnet exists and its zone offers the recipe's type.
_aws_check_zone() {
  local zone offered
  check_read zone "subnet $AWS_BUILD_SUBNET_ID" "(InvalidSubnetID.NotFound)" query zone-dryrun \
    aws ec2 describe-subnets --region "$AWS_BUILD_REGION" --subnet-ids "$AWS_BUILD_SUBNET_ID" \
    --query 'Subnets[0].AvailabilityZone' --output text || return
  check_read offered "whether $zone offers $AWS_INSTANCE_TYPE" "" query "$AWS_INSTANCE_TYPE" \
    aws ec2 describe-instance-type-offerings --region "$AWS_BUILD_REGION" --location-type availability-zone \
    --filters "Name=location,Values=$zone" "Name=instance-type,Values=$AWS_INSTANCE_TYPE" \
    --query 'InstanceTypeOfferings[].InstanceType' --output text || return
  if [ "$offered" != "$AWS_INSTANCE_TYPE" ]; then
    echo "aws: AWS does not offer $AWS_INSTANCE_TYPE in $zone, the zone of $AWS_BUILD_SUBNET_ID" >&2
    return 1
  fi
}

# create-image's block device mappings for the base's extra volumes (JSON
# entries, comma-separated); set by backend_start, empty when it maps none.
_AWS_IMAGE_MAPPINGS=""

backend_check_recipe() {
  local bad=0 rc group
  if [ "$OS_FAMILY" = windows ]; then
    log "NOTE: AWS does not end a Windows build VM by itself. If this builder is killed, the VM runs and costs money until '$PROG --reap aws' deletes it, which it does once the VM has expired ($TTL_MINUTES minutes after the start of the build)."
  fi
  if [[ "$AWS_INSTANCE_TYPE" =~ ^[a-z0-9-]+\.[a-z0-9-]+$ ]]; then
    rc=0
    _aws_check_zone || rc=$?
    [ "$rc" -ne 1 ] || bad=1
  else
    echo "aws: AWS_INSTANCE_TYPE must look like t3.small (got '$AWS_INSTANCE_TYPE')" >&2
    bad=1
  fi
  rc=0
  check_read group "security group $AWS_BUILD_SG_ID" "(InvalidGroup.NotFound)" query "$AWS_BUILD_SG_ID" \
    aws ec2 describe-security-groups --region "$AWS_BUILD_REGION" --group-ids "$AWS_BUILD_SG_ID" \
    --query 'SecurityGroups[0].GroupId' --output text || rc=$?
  [ "$rc" -ne 1 ] || bad=1
  rc=0
  _aws_check_disk "$1" || rc=$?
  [ "$rc" -ne 1 ] || bad=1
  return "$bad"
}

# Run a command with its errors on stdout.
_aws_with_errors() { "$@" 2>&1; }

# Whether the save may stop instance $1, asked now and not after an hour of setup.
# AWS answers such a question with an error in any case: DryRunOperation is a yes.
_aws_check_stop() {
  local answer="" ask=(aws ec2 stop-instances --dry-run --region "$AWS_BUILD_REGION" --instance-ids "$1" --output json)
  if [ "$DRY_RUN" = 1 ]; then
    mutate "${ask[@]}"
    return 0
  fi
  capture answer _aws_with_errors "${ask[@]}" || true
  if [[ "$answer" != *"(DryRunOperation)"* ]]; then
    printf '%s\n' "$answer" >&2
    die "aws: the save could not stop the build VM $1 (see above), so the build ends here. The builder's AWS identity needs ec2:StopInstances"
  fi
}

backend_start() {
  local base="$2" pubkey_file="$3" pubkey root volumes device size delete mappings specs user_data iid host
  local key_re='^ssh-[a-z0-9-]+ [A-Za-z0-9+/=]+( [A-Za-z0-9@._:-]+)?$'
  pubkey="$(cat "$pubkey_file")"
  [[ "$pubkey" =~ $key_re ]] || die "aws: $pubkey_file is not a one-line OpenSSH public key"

  # The root volume is sized on the AMI's own root device name.
  capture root _aws_root_device "$base"
  [[ "$root" =~ ^/dev/[a-z0-9]+$ ]] || die "aws: cannot read the root device of $base (got '$root')"
  mappings="{\"DeviceName\":\"$root\",\"Ebs\":{\"VolumeSize\":${AWS_DISK_GB:-$DISK_GB},\"VolumeType\":\"gp3\",\"DeleteOnTermination\":true}}"

  # An AMI's other volumes keep the AMI's own DeleteOnTermination, false
  # unless its maker set it, and would outlive the build. An entry that names
  # an AMI's device overrides that device; its snapshot still comes from the
  # AMI, so the entry repeats only the size. create-image would copy the
  # build's setting into the new AMI, whose users may count on the base's, so
  # the base's is kept for it.
  _AWS_IMAGE_MAPPINGS=""
  capture volumes query "$root"$'\t'"${AWS_DISK_GB:-$DISK_GB}"$'\tTrue' \
    aws ec2 describe-images --region "$AWS_BUILD_REGION" --image-ids "$base" \
    --query 'Images[0].BlockDeviceMappings[?Ebs].[DeviceName, Ebs.VolumeSize, Ebs.DeleteOnTermination]' --output text
  while IFS=$'\t' read -r device size delete; do
    [[ "$device" =~ ^[A-Za-z0-9/._-]+$ && "$size" =~ ^[1-9][0-9]*$ && "$delete" =~ ^(True|False)$ ]] \
      || die "aws: cannot read the EBS volumes $base maps (got '$volumes')"
    if [ "$device" != "$root" ]; then
      mappings+=",{\"DeviceName\":\"$device\",\"Ebs\":{\"VolumeSize\":$size,\"DeleteOnTermination\":true}}"
      _AWS_IMAGE_MAPPINGS+="${_AWS_IMAGE_MAPPINGS:+,}{\"DeviceName\":\"$device\",\"Ebs\":{\"DeleteOnTermination\":${delete,,}}}"
    fi
  done <<< "$volumes"

  specs="$(_aws_tag_specs "instance volume" image-build "$RUN_ID" image-build-expires "$BUILD_EXPIRES_UTC")"
  user_data="$(dirname "$pubkey_file")/aws-user-data"
  _aws_user_data "$pubkey" "$user_data" "$(($(date -u +%s) + MAX_RUN_MINUTES * 60))"

  # --subnet-id, --security-group-ids and --associate-public-ip-address are
  # the CLI's documented single-instance form: it folds all three into the
  # primary network interface (they cannot be combined with
  # --network-interfaces). The client token makes a repeated call a no-op
  # instead of a second instance. Not `capture`: a signal waits for the reply
  # (the CLI has its own timeouts), so the instance ID is known to the cleanup.
  iid="$(mutate aws ec2 run-instances --region "$AWS_BUILD_REGION" \
    --image-id "$base" --count 1 --instance-type "$AWS_INSTANCE_TYPE" \
    --subnet-id "$AWS_BUILD_SUBNET_ID" --security-group-ids "$AWS_BUILD_SG_ID" \
    --associate-public-ip-address \
    --block-device-mappings "[$mappings]" \
    --tag-specifications "$specs" \
    --metadata-options HttpTokens=required,HttpEndpoint=enabled \
    --instance-initiated-shutdown-behavior terminate \
    --user-data "file://$user_data" \
    --client-token "$RUN_ID" \
    --query 'Instances[0].InstanceId' --output text)"
  if [ "$DRY_RUN" = 1 ]; then
    iid=i-dryrun
  fi
  [[ "$iid" =~ ^i-[0-9a-z]+$ ]] \
    || die "aws: run-instances returned '$iid', not an instance ID; the cleanup looks the instance up by this run's tag"
  BUILD_VM_ID="$iid"

  mutate aws ec2 wait instance-running --region "$AWS_BUILD_REGION" --instance-ids "$iid" \
    --output json >&2
  _aws_check_stop "$iid"
  capture host query 192.0.2.10 aws ec2 describe-instances --region "$AWS_BUILD_REGION" \
    --instance-ids "$iid" --query 'Reservations[0].Instances[0].PublicIpAddress' --output text
  [[ "$host" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] \
    || die "aws: $iid has no public IPv4 address (got '$host'); is $AWS_BUILD_SUBNET_ID a public subnet?"
  BUILD_SSH_HOST="$host"
  if [ "$OS_FAMILY" = windows ]; then
    BUILD_SSH_USER=Administrator
  else
    BUILD_SSH_USER=builder
  fi
  BUILD_SSH_JUMP=""
}

# cloud-init arms the timer that ends the VM late in its first boot, so SSH can
# answer long before that.
backend_check_max_run() {
  local deadline=$((SECONDS + SSH_WAIT_SECONDS)) check="sudo /usr/local/sbin/image-build-max-run check"
  if [ "$OS_FAMILY" != linux ]; then
    return 0
  fi
  if [ "$DRY_RUN" = 1 ]; then
    rssh "$check"
  else
    log "aws: waiting up to ${SSH_WAIT_SECONDS}s for the build VM to arm its automatic shutdown"
    while ! rssh "$check" >/dev/null 2>&1; do
      if [ "$SECONDS" -ge "$deadline" ]; then
        die "aws: the build VM's automatic shutdown is not armed after ${SSH_WAIT_SECONDS}s, so nothing would end the VM if this builder were killed; the build stops here"
      fi
      run_bg sleep "$SSH_POLL_SECONDS"
    done
  fi
  log "aws: the build VM ends by itself at the latest $MAX_RUN_MINUTES minutes after its start (IMAGE_BUILD_MAX_RUN_MINUTES)"
}

# The instance is stopped first, and stays so: a boot after the seal would run the
# launch data again, which puts the timer and the build key back. --no-reboot keeps
# create-image from starting it; on a stopped instance the disks are consistent
# without a reboot. A stop through the API does not terminate the instance, whatever
# its shutdown behavior.
# Then the AMI is waited on until available.
backend_save() {
  local name="$1" specs ami state round=1 mappings=()
  if [ -n "$_AWS_IMAGE_MAPPINGS" ]; then
    mappings=(--block-device-mappings "[$_AWS_IMAGE_MAPPINGS]")
  fi
  specs="$(_aws_tag_specs "image snapshot" \
    image-build-recipe "$IMAGE_BUILD_RECIPE" image-build-commit "$IMAGE_BUILD_COMMIT")"
  mutate aws ec2 stop-instances --region "$AWS_BUILD_REGION" --instance-ids "$BUILD_VM_ID" \
    --query 'StoppingInstances[0].CurrentState.Name' --output text >&2
  mutate aws ec2 wait instance-stopped --region "$AWS_BUILD_REGION" --instance-ids "$BUILD_VM_ID" \
    --output json >&2
  ami="$(mutate aws ec2 create-image --region "$AWS_BUILD_REGION" \
    --instance-id "$BUILD_VM_ID" --no-reboot --name "$name" --tag-specifications "$specs" \
    ${mappings[@]+"${mappings[@]}"} --query ImageId --output text)"
  if [ "$DRY_RUN" = 1 ]; then
    ami=ami-dryrunimage
  fi
  [[ "$ami" =~ ^ami-[0-9a-z]+$ ]] || die "aws: create-image returned '$ami', not an AMI ID"
  until mutate aws ec2 wait image-available --region "$AWS_BUILD_REGION" --image-ids "$ami" \
    --output json >&2; do
    capture state query pending aws ec2 describe-images --region "$AWS_BUILD_REGION" \
      --image-ids "$ami" --query 'Images[0].State' --output text
    if [ "$state" = available ]; then
      break
    fi
    if [ "$state" != pending ] || [ "$round" -ge "$_AWS_IMAGE_WAIT_ROUNDS" ]; then
      die "aws: AMI $ami is '$state' after $round wait round(s); it is not recorded. Deregister it and delete its snapshots (tag image-build-commit=$IMAGE_BUILD_COMMIT)."
    fi
    round=$((round + 1))
  done
  IMAGE_ID="$ami"
}

# The build instance, re-checked and terminated. With no instance ID recorded
# (run-instances failed, or was interrupted, after AWS may already have made
# the instance), whatever carries this run's image-build tag is looked up and
# terminated through the same re-check.
backend_destroy() {
  local rows id ids=()
  if [ -n "$BUILD_VM_ID" ]; then
    _aws_terminate "$BUILD_VM_ID" own
    BUILD_VM_ID=""
    return 0
  fi
  [ -n "${RUN_ID:-}" ] || return 0
  rows="$(query "" aws ec2 describe-instances --region "$AWS_BUILD_REGION" \
    --filters "Name=tag:image-build,Values=$RUN_ID" \
    Name=instance-state-name,Values=pending,running,stopping,stopped \
    --query 'Reservations[].Instances[].[InstanceId]' --output text)"
  read -r -d '' -a ids <<< "$rows" || true
  for id in ${ids[@]+"${ids[@]}"}; do
    [[ "$id" =~ ^i-[0-9a-f]+$ ]] || die "aws: looking up run $RUN_ID returned '$id', not an instance ID"
    echo "aws: $id was launched by this run but its ID was never recorded; terminating it" >&2
    _aws_terminate "$id" own
  done
}

# Build instances (tag key image-build) not yet terminated whose
# image-build-expires is in the past. One without a readable expiry is reported
# and left alone.
backend_leftovers() {
  local rows now id expires
  now="$(date -u +%Y%m%d%H%M)"
  rows="$(query "" aws ec2 describe-instances --region "$AWS_BUILD_REGION" \
    --filters Name=tag-key,Values=image-build \
    Name=instance-state-name,Values=pending,running,shutting-down,stopping,stopped \
    --query "Reservations[].Instances[].[InstanceId, Tags[?Key=='image-build-expires'].Value | [0]]" \
    --output text)"
  while IFS=$'\t' read -r id expires; do
    if [ -z "$id" ]; then
      continue
    fi
    if ! [[ "$expires" =~ ^[0-9]{12}$ ]]; then
      echo "aws: $id has image-build but no valid image-build-expires ('$expires'); left alone" >&2
      continue
    fi
    if [ "$expires" -lt "$now" ]; then
      printf '%s\n' "$id"
    fi
  done <<< "$rows"
}

backend_destroy_id() {
  [[ "$1" =~ ^i-[0-9a-f]+$ ]] || die "aws: '$1' is not an instance ID"
  _aws_terminate "$1" expired
}

backend_templates_yaml() {
  printf 'aws: {image_id: "%s", instance_type: "%s", disk_gb: %s}\n' "$1" "$AWS_INSTANCE_TYPE" "${AWS_DISK_GB:-$DISK_GB}"
}
