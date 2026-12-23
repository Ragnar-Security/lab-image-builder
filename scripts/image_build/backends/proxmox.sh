# Proxmox backend for build_image.sh (sourced; the contract is in its header).
#
# A build full-clones the newest base template matching BASE_PROXMOX into the
# build block on $PVE_NODE, reaches it over SSH through root@$PVE_HOST, turns
# the build VM itself into the template and copies that to $PVE_REPLICA_NODE
# with sync_template.sh.
#
# With a proof (PROOF in the recipe), the template is a candidate at first: it
# keeps the run ID as its name, which backend_resolve_base never picks, and its
# description is "image-candidate=<image-name> image-run=<run-id>", with the ID
# of the run that built it. A proof VM is a full clone of it, in the build block
# like a build VM, on the node that holds the copy being proven. backend_accept
# gives both copies the image's name and describes them as "image=<image-name>
# image-run=<run-id>"; backend_reject describes each as
# "image-failed=<image-name> image-run=<run-id>" and leaves the run ID as its
# name. Both match the run, not only the image: two builds of one commit that
# start in the same minute give their images the same name.
#
# VMIDs: a build VM is V in 8000-8499 on $PVE_NODE, and its replica is V+500
# (8500-8999) on $PVE_REPLICA_NODE; V is the lowest value with both halves
# free. No command here names a VMID >= 9000: the portal's allocator takes the
# cluster's highest VMID as a permanent high-water mark
# (app/proxmox_service.py).
#
# Tags live in the description: "image-build=<run-id>
# image-build-expires=<yyyymmddhhmm UTC>" from the clone onwards (qm clone
# sets it; while the clone is still running the new guest may not carry it
# yet, being held as `lock: clone`, and a destroy that finds no tag refuses
# it), and "image=<image-name>", or one of the marks above, once it is a
# template. A destroy re-checks the tag on the node, in the same remote
# command, immediately before `qm stop` and again before `qm destroy`, and
# never destroys a template. The build checks it the same way before each step
# that changes the VM, from the clone to the template (configure, start, guest
# key, shutdown or stop, rename, template): past the build's expiry a reap may
# destroy the VM, and another build may then own its VMID. A template's mark is
# checked the same way before a proof's outcome replaces it. Each of these
# remote commands holds the VMID's lock on the node (_pve_locked), so a build
# step and a destroy never overlap.
#
# Config: PVE_HOST and PVE_REPLICA_HOST are SSH addresses (root, key auth);
# PVE_NODE and PVE_REPLICA_NODE are the cluster's node names, as in
# templates.yaml ([a-z0-9-]). Every value that reaches a remote shell is
# checked against a strict pattern by backend_check_config, and every remote
# argument is quoted by pve(). Needs python3 locally to read pvesh/qm JSON.

# The config keys this backend reads (the core imports only these).
BACKEND_CONFIG_PREFIX=PVE_

_PVE_BLOCK_MIN=8000
_PVE_BLOCK_MAX=8499
_PVE_LEFTOVER_MAX=8999
_PVE_REPLICA_OFFSET=500
# How long a build step or a destroy waits for the VMID's lock: longer than
# the longest holder, a save's `qm shutdown --timeout 300`. The holder itself
# has no limit: killing `qm template` or `qm destroy` halfway is worse.
_PVE_LOCK_WAIT=600
# Connecting is bounded, and a connection whose node stops answering ends
# after two minutes; a long command that prints nothing is not cut.
_PVE_SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=8)
# A node name as templates.yaml takes it; the config check uses the same.
_PVE_NODE_CHARS='[a-z0-9-]+'
_PVE_SYNC="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/sync_template.sh"
# The node every command goes to: build (PVE_NODE) or replica. See _pve_use_node.
_PVE_SIDE=build
# The VMID of the candidate on the build node, set once a save may make one,
# and the ID of the run that built it: the candidate's name, and its tag until
# it is marked.
_PVE_CANDIDATE=""
_PVE_CANDIDATE_RUN=""
# 1 once the candidate's copy to the replica node has begun.
_PVE_COPY_BEGUN=0

# JSON from pvesh and qm, read locally. Exit 0/1 is the answer for a check,
# 2 a malformed reply.
_PVE_PY="$(cat <<'PY'
import base64, fnmatch, json, re, sys
from fractions import Fraction


def fail(msg, code=2):
    print("proxmox: " + msg, file=sys.stderr)
    sys.exit(code)


def load():
    try:
        return json.load(sys.stdin)
    except ValueError as e:
        fail("cannot parse JSON from Proxmox: %s" % e)


def vmid(r):
    return int(r.get("vmid", 0))


def tags(cfg):
    return str(cfg.get("description") or "").split()


mode, args = sys.argv[1], sys.argv[2:]
if mode == "free":
    lo, hi, off = map(int, args)
    used = {vmid(r) for r in load()}
    for v in range(lo, hi + 1):
        if v not in used and v + off not in used:
            print(v)
            sys.exit(0)
    fail("no free VMID pair: every V in %d-%d has V or V+%d in use" % (lo, hi, off), 1)
elif mode == "newest":
    # A template named by a run ID is an image that has not passed its proof.
    node, pattern, limit = args[0], args[1], int(args[2])
    found = [r for r in load()
             if r.get("type") == "qemu" and int(r.get("template") or 0) == 1
             and r.get("node") == node and vmid(r) < limit
             and fnmatch.fnmatchcase(str(r.get("name", "")), pattern)
             and not re.fullmatch(r"ib-[0-9]{12}-[0-9a-f]{16}", str(r.get("name", "")))]
    if not found:
        fail("no template on node %s matches '%s'" % (node, pattern), 1)

    # The last hyphen-separated field is the date or timestamp; the git SHA
    # before it must not decide.
    def key(r):
        last = str(r["name"]).rsplit("-", 1)[-1]
        return (last.isdigit(), int(last) if last.isdigit() else 0, vmid(r))
    print(vmid(max(found, key=key)))
elif mode == "ip":
    for iface in load():
        name = iface.get("name", "")
        if name == "lo" or name.startswith(("docker", "veth", "br-", "virbr")):
            continue
        for a in iface.get("ip-addresses") or []:
            ip = a.get("ip-address", "")
            if a.get("ip-address-type") == "ipv4" and not ip.startswith(("127.", "169.254.")):
                print(ip)
                sys.exit(0)
    sys.exit(1)
elif mode == "inrange":
    # Build VMs only: a template is never a leftover (destroy refuses one).
    node, lo, hi = args[0], int(args[1]), int(args[2])
    for v in sorted(vmid(r) for r in load()
                    if r.get("type") == "qemu" and r.get("node") == node
                    and int(r.get("template") or 0) == 0 and lo <= vmid(r) <= hi):
        print(v)
elif mode == "nodeof":
    # The node that holds a VMID, or an empty line.
    print(next((str(r.get("node")) for r in load() if vmid(r) == int(args[0])), ""))
elif mode == "saved":
    # The VM is a template and still carries this run's tag.
    cfg = load()
    print(1 if int(cfg.get("template") or 0) == 1 and "image-build=" + args[0] in tags(cfg) else 0)
elif mode == "disksize":
    # scsi0 reads like "store:vm-100-disk-0,discard=on,size=20G"; the size may
    # be written as 20.5G or 3584M. Prints "<whole GiB, or - if not whole>
    # <the size as written>".
    size = ""
    for opt in str(load().get("scsi0") or "").split(","):
        k, _, v = opt.partition("=")
        if k.strip() == "size":
            size = v.strip()
    m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([KMGT])", size)
    if not m:
        fail("cannot read the size of the scsi0 disk of base template %s: "
             "no size=<number>K, M, G or T in its config" % args[0], 1)
    gib = Fraction(m.group(1)) * Fraction(1024) ** "KMGT".index(m.group(2)) / 1024 ** 2
    print("%s\t%s" % (gib.numerator if gib.denominator == 1 else "-", size))
elif mode == "storage":
    # For each <node> <storage> given: "missing", or its status, or "unknown". A
    # storage that is disabled on a node is not among that node's. Only a list
    # that names a node and a storage in every entry can prove one missing.
    found = load()
    if not isinstance(found, list) or not found or not all(
            isinstance(s, dict) and s.get("node") and s.get("storage") for s in found):
        fail("cannot read the list of storages")
    for node, storage in zip(args[::2], args[1::2]):
        status = [s.get("status") for s in found if (s["node"], s["storage"]) == (node, storage)]
        print(("unknown" if status[0] is None else status[0]) if status else "missing")
elif mode == "expired":
    # A reapable VM carries exactly one image-build tag in the core's RUN_ID
    # format (ib-<yyyymmddhhmm>-<16 hex>, or 4 hex from older builds), and one
    # expiry in the past.
    now, t = int(args[0]), tags(load())
    runs = [x[len("image-build="):] for x in t if x.startswith("image-build=")]
    tagged = len(runs) == 1 and re.fullmatch(r"ib-[0-9]{12}-[0-9a-f]{4}(?:[0-9a-f]{12})?", runs[0]) is not None
    exp = [x[len("image-build-expires="):] for x in t if x.startswith("image-build-expires=")]
    ok = tagged and len(exp) == 1 and len(exp[0]) == 12 and exp[0].isdigit() and int(exp[0]) < now
    sys.exit(0 if ok else 1)
elif mode == "execok":
    r = load()
    if r.get("exited") in (1, True) and r.get("exitcode") == 0:
        sys.exit(0)
    detail = str(r.get("err-data") or r.get("out-data") or "").strip()
    fail("guest command failed (exited=%s exitcode=%s) %s"
         % (r.get("exited"), r.get("exitcode"), detail), 1)
elif mode == "encps":
    print(base64.b64encode(sys.stdin.read().encode("utf-16-le")).decode())
else:
    fail("unknown mode " + mode)
PY
)"

_pve_py() { python3 -c "$_PVE_PY" "$@"; }

# One argument for the node's root shell: bare when it holds only characters
# no shell reads, single-quoted otherwise.
_pve_q() {
  if [[ "$1" =~ ^[A-Za-z0-9._/:=,@+%-]+$ ]]; then
    printf '%s' "$1"
  else
    sq "$1"
  fi
}

# _pve_use_node <build|replica>: the node that pve() and everything built on it
# work on from now on. The core runs some backend functions in a child, where a
# change is lost, so each function that needs a side selects it.
_pve_use_node() { _PVE_SIDE="$1"; }

# HOST, NODE or STORAGE of the selected node, from the config.
_pve_here() {
  local key="PVE_$1"
  [ "$_PVE_SIDE" = build ] || key="PVE_REPLICA_$1"
  printf '%s' "${!key}"
}

# Every Proxmox command runs on the selected node as root, each argument quoted.
pve() {
  local arg line=""
  for arg in "$@"; do
    line+="${line:+ }$(_pve_q "$arg")"
  done
  ssh -n "${_PVE_SSH_OPTS[@]}" root@"$(_pve_here HOST)" "$line"
}

_pve_now() { date -u +%Y%m%d%H%M; }

# Die unless $1 is a VMID in 8000..$2; called before any command naming one.
_pve_guard_vmid() {
  if ! [[ "$1" =~ ^[1-9][0-9]{3}$ ]] || [ "$1" -lt "$_PVE_BLOCK_MIN" ] || [ "$1" -gt "$2" ]; then
    die "proxmox: VMID '$1' is outside the build block $_PVE_BLOCK_MIN-$2; refusing"
  fi
}

_pve_resources() { pve pvesh get /cluster/resources --type vm --output-format json; }

_pve_config() { pve pvesh get "/nodes/$(_pve_here NODE)/qemu/$1/config" --output-format json; }

# --- read-only helpers, each run through `query` ----------------------------

_pve_newest_template() {
  _pve_resources | _pve_py newest "$PVE_NODE" "$1" 9000
}

_pve_free_vmid() {
  _pve_resources | _pve_py free "$_PVE_BLOCK_MIN" "$_PVE_BLOCK_MAX" "$_PVE_REPLICA_OFFSET"
}

_pve_is_saved() {
  _pve_config "$1" | _pve_py saved "$RUN_ID"
}

# The base's boot disk (scsi0) size in GB, from its config.
_pve_base_disk_gb() {
  _pve_config "$1" | _pve_py disksize "$1"
}

# The state of both storages, one per line, the build node's first. From the
# cluster's own records: the list a node gives of its storages would activate,
# and so mount, every one that is enabled.
_pve_storage_states() {
  pve pvesh get /cluster/resources --type storage --output-format json \
    | _pve_py storage "$PVE_NODE" "$PVE_STORAGE" "$PVE_REPLICA_NODE" "$PVE_REPLICA_STORAGE"
}

_pve_wait_agent() {
  local tries=0
  until pve qm guest cmd "$1" ping >/dev/null 2>&1; do
    tries=$((tries + 1))
    if [ "$tries" -ge 60 ]; then
      echo "proxmox: no guest agent on VM $1 after 5 minutes" >&2
      return 1
    fi
    sleep 5
  done
}

# The first non-loopback IPv4 address the guest agent reports.
_pve_guest_ip() {
  local tries=0 json ip
  while :; do
    json="$(pve qm guest cmd "$1" network-get-interfaces 2>/dev/null)" || json=""
    ip="$(printf '%s' "$json" | _pve_py ip 2>/dev/null)" || ip=""
    if [ -n "$ip" ]; then
      printf '%s\n' "$ip"
      return 0
    fi
    tries=$((tries + 1))
    if [ "$tries" -ge 60 ]; then
      echo "proxmox: VM $1 reported no IPv4 address after 5 minutes" >&2
      return 1
    fi
    sleep 5
  done
}

# On both nodes: a proof of the replica runs on the replica node. The build
# node lists the whole cluster, but each config is read on the node that holds
# the VM, as the destroy will read it. A VM whose config cannot be read (it is
# gone by now, or its node does not answer) is reported and skipped, so that it
# does not hide the others; the result is then a failure all the same.
_pve_leftovers() {
  local now resources sides=(build) side ids vmid cfg rc failed=0
  now="$(_pve_now)"
  _pve_use_node build
  resources="$(_pve_resources)"
  if [ "$PVE_REPLICA_NODE" != "$PVE_NODE" ]; then
    sides+=(replica)
  fi
  for side in "${sides[@]}"; do
    _pve_use_node "$side"
    ids="$(printf '%s' "$resources" | _pve_py inrange "$(_pve_here NODE)" "$_PVE_BLOCK_MIN" "$_PVE_LEFTOVER_MAX")"
    for vmid in $ids; do
      rc=0
      cfg="$(_pve_config "$vmid")" || rc=2
      if [ "$rc" -eq 0 ]; then
        printf '%s' "$cfg" | _pve_py expired "$now" || rc=$?
      fi
      case "$rc" in
        0) printf '%s\n' "$vmid" ;;
        1) ;;
        *)
          echo "proxmox: cannot read the config of VM $vmid on $(_pve_here NODE); skipping it" >&2
          failed=1 ;;
      esac
    done
  done
  return "$failed"
}

# The node that holds VMID $1, or nothing.
_pve_node_of() {
  _pve_resources | _pve_py nodeof "$1"
}

# --- mutations ----------------------------------------------------------------

# Run a command in this run's guest as root/SYSTEM and fail unless it exited 0.
_pve_guest_exec() {
  local vmid="$1" out arg line=""
  shift
  for arg in "$@"; do
    line+=" $(_pve_q "$arg")"
  done
  capture out _pve_owned_step "$vmid" "check
qm guest exec \$v --timeout 120 --$line"
  if [ "$DRY_RUN" != 1 ]; then
    printf '%s' "$out" | _pve_py execok
  fi
}

_pve_windows_key_script() {
  cat <<EOF
\$ErrorActionPreference = 'Stop'
\$dir = 'C:\ProgramData\ssh'
\$file = 'C:\ProgramData\ssh\administrators_authorized_keys'
New-Item -ItemType Directory -Force -Path \$dir | Out-Null
Set-Content -Path \$file -Value '$1' -Encoding Ascii
# sshd ignores this file unless only Administrators (S-1-5-32-544) and SYSTEM
# (S-1-5-18) can write it: full control for both, inheritance removed.
& icacls.exe \$file /inheritance:r /grant '*S-1-5-32-544:F' /grant '*S-1-5-18:F' | Out-Null
if (\$LASTEXITCODE -ne 0) { exit \$LASTEXITCODE }
EOF
}

# Run sh script $2 on the node with VMID $1's lock held, so a build step and a
# destroy (a cleanup's or a reap's, from any build host) exclude each other.
# flock holds it on the node until the script is done, even after the SSH
# session was cut; -o keeps the descriptor from the tools the script runs
# (LVM warns about one). The file is never removed, or a later holder could
# lock a different one.
_pve_locked() {
  local rc=0
  mutate pve flock -o -w "$_PVE_LOCK_WAIT" -E 75 "/run/lock/image-build-$1.lock" sh -c "$2" || rc=$?
  if [ "$rc" -eq 75 ]; then
    echo "proxmox: another build step or destroy held /run/lock/image-build-$1.lock on $(_pve_here NODE) for ${_PVE_LOCK_WAIT}s; nothing was changed (see \"The VMID lock\" in the runbook)" >&2
  fi
  return "$rc"
}

# The start of a node-side script that changes VMID $1: it defines `check`,
# which the script calls immediately before each change, so the tag is checked
# by the node itself, with no round trip in which the VMID could be freed and
# reused. $2 is a shell condition on $w (the description's words, one per
# line); $3 says why a VM failing it is refused; $4 is what did not happen
# then ("not destroyed"). A VM that does not exist ends the script with $5 and
# exit $6: qm must report exactly that, /etc/pve/nodes must be readable, and
# no node may hold the VMID. One that fails $2, is a template, or is not a VM
# on this node is refused (exit 3). A config that cannot be read for any other
# reason (the cluster filesystem down, say) fails the script (exit 4). With $7
# set to template-ok, a template is not refused for being one.
_pve_check_script() {
  local refuse_template='  if printf '\''%s\n'\'' "$c" | grep -qx '\''template: 1'\''; then
    echo "proxmox: VM $v is a template; '"$4"'" >&2
    exit 3
  fi'
  if [ "${7:-}" = template-ok ]; then
    refuse_template=""
  fi
  cat <<EOF
set -e
v=$1
check() {
  if ! c=\$(qm config \$v 2>/dev/null); then
    e=\$(qm config \$v 2>&1 >/dev/null) || true
    case "\$e" in
      *"/\$v.conf' does not exist"*) ;;
      *)
        echo "proxmox: cannot read the config of VM \$v (\${e:-qm config failed}); $4" >&2
        exit 4 ;;
    esac
    if ! ls -d /etc/pve/nodes >/dev/null 2>&1; then
      echo "proxmox: /etc/pve/nodes is not readable (cluster filesystem down?); VM \$v $4" >&2
      exit 4
    fi
    if [ -n "\$(ls /etc/pve/nodes/*/qemu-server/\$v.conf /etc/pve/nodes/*/lxc/\$v.conf 2>/dev/null)" ]; then
      echo "proxmox: VMID \$v is not a VM on this node; $4" >&2
      exit 3
    fi
    echo "proxmox: VM \$v does not exist; $5" >&2
    exit $6
  fi
$refuse_template
  w=\$(printf '%s\n' "\$c" | sed -n 's/^description: //p' | tr ' ' '\n')
  if ! { $2; }; then
    echo "proxmox: VM \$v $3; $4" >&2
    exit 3
  fi
}
EOF
}

# The node-side destroy of VMID $1; $2 and $3 as for _pve_check_script. A VM
# that does not exist is fine.
_pve_destroy_script() {
  _pve_check_script "$1" "$2" "$3" "not destroyed" "nothing to destroy" 0
  cat <<'EOF'
check
qm stop $v
check
qm destroy $v --purge 1
EOF
}

# Sets _PVE_OWNED, the condition on $w that a VM carries this run's tag.
_PVE_OWNED=""
_pve_set_owned() {
  [[ "$RUN_ID" =~ ^ib-[0-9]{12}-[0-9a-f]{4}([0-9a-f]{12})?$ ]] || die "proxmox: unexpected run ID '$RUN_ID'"
  _PVE_OWNED='printf "%s\n" "$w" | grep -qxF image-build='"$RUN_ID"
}

# One step of the build: run $2 (sh commands on $v, each change after a
# `check`) on this run's VM $1 only.
_pve_owned_step() {
  local script
  _pve_set_owned
  script="$(_pve_check_script "$1" "$_PVE_OWNED" "is not tagged image-build=$RUN_ID" \
    "not changed" "not changed" 3)"
  _pve_locked "$1" "$script"$'\n'"$2"
}

# The condition that a guest's description has the word $1.
_pve_has_word() {
  printf 'printf "%%s\\n" "$w" | grep -qxF %s' "$1"
}

# The condition that a guest is a template.
_PVE_IS_TEMPLATE='printf "%s\n" "$c" | grep -qx "template: 1"'

# One change to a copy of this build's image: run qm command $4 on VMID $1 only
# if condition $2 holds on the node ($w and $c as in _pve_check_script), else
# refuse with $3. Exit 5 if there is no such guest.
_pve_image_step() {
  local script
  script="$(_pve_check_script "$1" "$2" "$3" "not changed" "not changed" 5 template-ok)"
  _pve_locked "$1" "$script"$'\n'"check"$'\n'"$4"
}

# Clone template $2 on the selected node as the VM of run $1, configure and
# start it, and wait for its guest agent. Sets BUILD_VM_ID.
_pve_start_vm() {
  local run_id="$1" template="$2" vmid
  capture vmid query "$_PVE_BLOCK_MIN" _pve_free_vmid
  _pve_guard_vmid "$vmid" "$_PVE_BLOCK_MAX"
  # Set before the clone: a clone that fails half-way, leaving a tagged guest,
  # is still destroyed.
  BUILD_VM_ID="$vmid"
  # Tagged by the clone command itself. While the clone runs, the guest may
  # not carry the description yet (`lock: clone`); a destroy that finds no
  # tag refuses it (fails closed, so --reap or a hand cleanup is needed).
  mutate pve qm clone "$template" "$vmid" --name "$run_id" --full 1 --storage "$(_pve_here STORAGE)" \
    --description "image-build=$RUN_ID image-build-expires=$BUILD_EXPIRES_UTC" >&2
  _pve_owned_step "$vmid" "check
qm set \$v --memory $PVE_MEMORY_MB --cores $PVE_CORES --net0 virtio,bridge=$PVE_BUILD_BRIDGE,tag=$PVE_BUILD_VLAN
check
qm start \$v" >&2
  query "" _pve_wait_agent "$vmid" >/dev/null
}

# How the core reaches this run's VM, once the guest has its key. The jump host
# is the build node even for a VM on the replica node: it reaches the build
# network already, and the replica node need not have an address there.
_pve_set_ssh() {
  if [ "$OS_FAMILY" = windows ]; then
    BUILD_SSH_USER=Administrator
  else
    BUILD_SSH_USER=builder
  fi
  capture BUILD_SSH_HOST query build-vm-ip _pve_guest_ip "$BUILD_VM_ID"
  BUILD_SSH_JUMP="root@$PVE_HOST"
}

# Copy template $1 to the replica node as VMID $2. The script is told of a
# candidate, so that it does not offer the copy for use.
_pve_copy_to_replica() {
  local as_candidate=()
  if [ "$CANDIDATE" = 1 ]; then
    as_candidate=(env SYNC_TEMPLATE_CANDIDATE=1)
  fi
  mutate ${as_candidate[@]+"${as_candidate[@]}"} \
    bash "$_PVE_SYNC" "$PVE_HOST" "$1" "$PVE_REPLICA_HOST" "$PVE_REPLICA_STORAGE" "$2" </dev/null >&2
}

# --- contract -------------------------------------------------------------------

backend_check_config() {
  local key bad=0
  for key in PVE_HOST PVE_NODE PVE_REPLICA_NODE PVE_REPLICA_HOST PVE_STORAGE \
             PVE_REPLICA_STORAGE PVE_BUILD_BRIDGE PVE_BUILD_VLAN; do
    if [ -z "${!key:-}" ]; then
      echo "proxmox: $key is not set" >&2
      bad=1
    fi
  done
  # Each of these reaches a root shell on a node.
  for key in PVE_HOST PVE_NODE PVE_REPLICA_NODE PVE_REPLICA_HOST PVE_STORAGE \
             PVE_REPLICA_STORAGE PVE_BUILD_BRIDGE; do
    if [ -n "${!key:-}" ] && ! [[ "${!key}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
      echo "proxmox: $key must match [A-Za-z0-9][A-Za-z0-9._-]* (got '${!key}')" >&2
      bad=1
    fi
  done
  # templates.yaml names the nodes: a name it cannot take fails here, not
  # after the image is saved and logged.
  for key in PVE_NODE PVE_REPLICA_NODE; do
    if [ -n "${!key:-}" ] && ! [[ "${!key}" =~ ^${_PVE_NODE_CHARS}$ ]]; then
      echo "proxmox: $key must match $_PVE_NODE_CHARS, as in templates.yaml (got '${!key}')" >&2
      bad=1
    fi
  done
  if [ -n "${PVE_BUILD_VLAN:-}" ] && { ! [[ "$PVE_BUILD_VLAN" =~ ^[1-9][0-9]{0,3}$ ]] \
       || [ "$PVE_BUILD_VLAN" -gt 4094 ]; }; then
    echo "proxmox: PVE_BUILD_VLAN must be a VLAN number 1-4094 (got '$PVE_BUILD_VLAN')" >&2
    bad=1
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    echo "proxmox: python3 is required" >&2
    bad=1
  fi
  if [ ! -f "$_PVE_SYNC" ]; then
    echo "proxmox: $_PVE_SYNC is missing" >&2
    bad=1
  fi
  return "$bad"
}

backend_resolve_base() {
  query "<$1>" _pve_newest_template "$1"
}

# Whether node $1 has storage $2, given its state $3. The records may be behind,
# so only a storage that is not there refuses the build.
_pve_check_storage() {
  case "$3" in
    available) ;;
    missing)
      echo "proxmox: node $1 has no storage $2, or it is disabled there" >&2
      return 1 ;;
    *) check_warning "storage $2 on node $1 (Proxmox gives its status as '${3:-unknown}')" ;;
  esac
}

# The replica node, which must answer by the time the image is copied to it, and
# have the build bridge if a proof starts a VM there.
_pve_check_replica() {
  local found rc=0
  _pve_use_node replica
  if ! query "" pve true; then
    check_warning "node $PVE_REPLICA_NODE (root@$PVE_REPLICA_HOST), which does not answer over SSH"
    return 0
  fi
  if [ "$PROOF" = off ]; then
    return 0
  fi
  check_read found "bridge $PVE_BUILD_BRIDGE on node $PVE_REPLICA_NODE" \
    "'/sys/class/net/$PVE_BUILD_BRIDGE': No such file or directory" \
    query "" pve env LC_ALL=C ls -d "/sys/class/net/$PVE_BUILD_BRIDGE" || rc=$?
  [ "$rc" -ne 1 ]
}

# Proxmox does not resize: the image gets the disk of base template $1, so
# DISK_GB must be that size. The dry-run placeholder is DISK_GB itself, so the
# check passes there. The query prints the size in whole GiB ("-" when it is not
# a whole number) and as Proxmox wrote it. A size that cannot be read is refused
# too: the clone needs that config, and the image must not get another disk than
# the recipe says.
_pve_check_disk() {
  local base_disk base_gb base_written hint
  if ! capture base_disk query "$DISK_GB"$'\t'"${DISK_GB}G" _pve_base_disk_gb "$1"; then
    echo "proxmox: cannot compare DISK_GB with the disk of base template $1" >&2
    return 1
  fi
  IFS=$'\t' read -r base_gb base_written <<<"$base_disk"
  if [ "$base_gb" != "$DISK_GB" ]; then
    hint="build a base of the wanted size (proxmox_base_ubuntu.sh --disk)"
    [ "$base_gb" = - ] || hint="set DISK_GB=$base_gb in the recipe, or $hint"
    echo "proxmox: DISK_GB is ${DISK_GB}G but base template $1 has a $base_written disk. Proxmox images take the base template's disk size: $hint" >&2
    return 1
  fi
}

backend_check_recipe() {
  local bad=0 rc=0 vmid states here="" there=""
  _pve_check_disk "$1" || bad=1
  capture vmid query "$_PVE_BLOCK_MIN" _pve_free_vmid || rc=$?
  case "$rc" in
    0) ;;
    1) bad=1 ;;
    *) check_warning "for a free VMID pair" ;;
  esac
  # Without an answer, both states stay empty.
  capture states query $'available\navailable' _pve_storage_states || states=""
  { read -r here; read -r there; } <<<"$states" || true
  _pve_check_storage "$PVE_NODE" "$PVE_STORAGE" "$here" || bad=1
  _pve_check_storage "$PVE_REPLICA_NODE" "$PVE_REPLICA_STORAGE" "$there" || bad=1
  _pve_check_replica || bad=1
  return "$bad"
}

backend_start() {
  local run_id="$1" base="$2" key
  key="$(cat "$3")"
  # The key reaches three shells (node, guest exec, guest); admit nothing a
  # shell would read.
  [[ "$key" =~ ^[A-Za-z0-9@.+/=_:-]+(\ [A-Za-z0-9@.+/=_:-]+)*$ ]] \
    || die "proxmox: public key $3 has an unexpected format"
  [[ "$run_id" =~ ^ib-[0-9]{12}-[0-9a-f]{4}([0-9a-f]{12})?$ ]] || die "proxmox: unexpected run ID '$run_id'"
  # Recipe values (absent in a reap, so not checked with the config).
  [[ "$PVE_MEMORY_MB" =~ ^[1-9][0-9]{0,8}$ && "$PVE_CORES" =~ ^[1-9][0-9]{0,8}$ ]] \
    || die "proxmox: PVE_MEMORY_MB and PVE_CORES must be positive integers"
  if ! [[ "$base" =~ ^[1-9][0-9]*$ && "$base" -lt 9000 ]] && [ "$DRY_RUN" != 1 ]; then
    die "proxmox: base '$base' is not a VMID below 9000"
  fi

  _pve_start_vm "$run_id" "$base"

  if [ "$OS_FAMILY" = windows ]; then
    _pve_guest_exec "$BUILD_VM_ID" powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass \
      -EncodedCommand "$(_pve_windows_key_script "$key" | _pve_py encps)"
  else
    _pve_guest_exec "$BUILD_VM_ID" /bin/sh -c "mkdir -p /home/builder/.ssh \
&& printf '%s\n' '$key' >> /home/builder/.ssh/authorized_keys \
&& chown -R builder: /home/builder/.ssh && chmod 700 /home/builder/.ssh \
&& chmod 600 /home/builder/.ssh/authorized_keys"
  fi
  _pve_set_ssh
}

# <image_ref> is <node>:<vmid>. The open script goes in through the guest
# agent, as root or SYSTEM: a sealed image lets nobody log in.
backend_prove_start() {
  local run_id="$1" node="${2%%:*}" template="${2##*:}" script
  case "$node" in
    "$PVE_NODE") _pve_use_node build ;;
    "$PVE_REPLICA_NODE") _pve_use_node replica ;;
    *) die "proxmox: image '$2' is on neither $PVE_NODE nor $PVE_REPLICA_NODE" ;;
  esac
  _pve_guard_vmid "$template" "$_PVE_LEFTOVER_MAX"
  _pve_start_vm "$run_id" "$template"
  if [ "$OS_FAMILY" = windows ]; then
    _pve_guest_exec "$BUILD_VM_ID" powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass \
      -EncodedCommand "$(_pve_py encps <"$4")"
  else
    # In base64: a script of many lines and quotes crosses three shells.
    script="$(base64 <"$4" | tr -d '\n')"
    _pve_guest_exec "$BUILD_VM_ID" /bin/bash -c "bash -c \"\$(echo $script | base64 -d)\""
  fi
  _pve_set_ssh
}

backend_save() {
  local name="$1" vmid="$BUILD_VM_ID" replica rc=0 saved
  _pve_guard_vmid "$vmid" "$_PVE_BLOCK_MAX"
  replica=$((vmid + _PVE_REPLICA_OFFSET))
  if [ "$CANDIDATE" = 1 ]; then
    _PVE_CANDIDATE="$vmid"
    _PVE_CANDIDATE_RUN="$RUN_ID"
  fi

  # Three remote commands, not one: a node goes on with a command whose SSH
  # session was cut, and an interrupted build must not become a template.
  _pve_owned_step "$vmid" 'check
if ! qm shutdown $v --timeout 300; then
  echo "proxmox: shutdown of VM $v failed; stopping it" >&2
  check
  qm stop $v
fi' >&2
  # The build tag stays until the VM is a template, so a VM whose save fails
  # before that is still destroyed (by the core) or reaped.
  if [ "$CANDIDATE" != 1 ]; then
    _pve_owned_step "$vmid" "check
qm set \$v --name $(_pve_q "$name")" >&2
  fi
  _pve_owned_step "$vmid" 'check
qm template $v' >&2 || rc=$?
  if [ "$rc" -ne 0 ]; then
    # The conversion may have happened even though the call failed. Only a
    # template with this run's tag counts: the VMID may be another build's.
    capture saved query 0 _pve_is_saved "$vmid" || saved=unknown
    if [ "$saved" = 1 ]; then
      BUILD_VM_ID=""
      if [ "$CANDIDATE" = 1 ]; then
        # Not one to finish by hand: it has not been proven. backend_reject
        # marks it and says how to delete it.
        die "proxmox: 'qm template $vmid' reported failure (exit $rc), but VM $vmid is now a template; it is neither proven nor logged"
      fi
      die "proxmox: 'qm template $vmid' reported failure (exit $rc), but VM $vmid is now a template; it is neither replicated nor logged: delete it on $PVE_NODE (qm destroy $vmid) or finish the save by hand"
    fi
    die "proxmox: 'qm template $vmid' failed (exit $rc); this run's VM $vmid is not known to be a template"
  fi
  # The build VM is the template now: the core must not destroy it.
  BUILD_VM_ID=""
  if [ "$CANDIDATE" = 1 ]; then
    _pve_set_owned
    _pve_image_step "$vmid" "$_PVE_OWNED && $_PVE_IS_TEMPLATE" "is not the template this build made" \
      "qm set \$v --description 'image-candidate=$name image-run=$RUN_ID'" >&2
    IMAGE_ID="$PVE_NODE:$vmid"
    return 0
  fi
  # Before the copy, so the replica carries the same description.
  rc=0
  mutate pve qm set "$vmid" --description "image=$name" >&2 || rc=$?
  if [ "$rc" -ne 0 ]; then
    die "proxmox: setting the description of template $vmid on $PVE_NODE to image=$name failed (exit $rc); the template still carries its build tags (image-build=$RUN_ID) and is neither replicated nor logged: set it by hand (qm set $vmid --description image=$name) and copy it with scripts/sync_template.sh, or delete it (qm destroy $vmid --purge)"
  fi

  rc=0
  _pve_copy_to_replica "$vmid" "$replica" || rc=$?
  if [ "$rc" -ne 0 ]; then
    die "proxmox: copying template $vmid to $PVE_REPLICA_NODE as VMID $replica failed (exit $rc); template $vmid on $PVE_NODE is not logged: re-run scripts/sync_template.sh $PVE_HOST $vmid $PVE_REPLICA_HOST $PVE_REPLICA_STORAGE $replica, or delete it"
  fi
  IMAGE_ID="$PVE_NODE:$vmid,$PVE_REPLICA_NODE:$replica"
}

# The copy carries the candidate's name and mark.
backend_replicate() {
  local replica=$((_PVE_CANDIDATE + _PVE_REPLICA_OFFSET)) rc=0
  _pve_use_node build
  _PVE_COPY_BEGUN=1
  _pve_copy_to_replica "$_PVE_CANDIDATE" "$replica" || rc=$?
  if [ "$rc" -ne 0 ]; then
    die "proxmox: copying template $_PVE_CANDIDATE to $PVE_REPLICA_NODE as VMID $replica failed (exit $rc)"
  fi
  REPLICA_REF="$PVE_REPLICA_NODE:$replica"
}

# The build node last: its names are what backend_resolve_base reads, so a
# build that stops in between has published nothing.
backend_accept() {
  local name="$1" replica=$((_PVE_CANDIDATE + _PVE_REPLICA_OFFSET)) ours why change
  ours="$(_pve_has_word "image-candidate=$name") && $(_pve_has_word "image-run=$_PVE_CANDIDATE_RUN")"
  why="is not the candidate for $name that run $_PVE_CANDIDATE_RUN built"
  change="qm set \$v --name $name --description 'image=$name image-run=$_PVE_CANDIDATE_RUN'"
  _pve_use_node replica
  _pve_image_step "$replica" "$ours" "$why" "$change" >&2
  _pve_use_node build
  _pve_image_step "$_PVE_CANDIDATE" "$ours" "$why" "$change" >&2
  IMAGE_ID="$PVE_NODE:$_PVE_CANDIDATE,$PVE_REPLICA_NODE:$replica"
}

# Mark each copy there is, on the build node first. A copy that is not this
# build's is left alone, and so is a build VM that is no template: it keeps
# the tags by which --reap finds it. A copy that already has the image's name,
# from an accept that got half-way, loses it again.
backend_reject() {
  local name="$1" step="$2" sides=(build) side vmid rc failed=0 ours
  if [ -z "$_PVE_CANDIDATE" ]; then
    return 0
  fi
  if [ "$_PVE_COPY_BEGUN" = 1 ]; then
    sides+=(replica)
  fi
  ours="{ $(_pve_has_word "image-run=$_PVE_CANDIDATE_RUN") && { $(_pve_has_word "image-candidate=$name") || $(_pve_has_word "image=$name"); }; }"
  ours+=" || { $(_pve_has_word "image-build=$_PVE_CANDIDATE_RUN") && $_PVE_IS_TEMPLATE; }"
  for side in "${sides[@]}"; do
    _pve_use_node "$side"
    vmid="$_PVE_CANDIDATE"
    if [ "$side" = replica ]; then
      vmid=$((vmid + _PVE_REPLICA_OFFSET))
    fi
    rc=0
    _pve_image_step "$vmid" "$ours" "is not a copy of $name that run $_PVE_CANDIDATE_RUN built" \
      "qm set \$v --name $_PVE_CANDIDATE_RUN --description 'image-failed=$name image-run=$_PVE_CANDIDATE_RUN'" >&2 || rc=$?
    case "$rc" in
      0)
        echo "proxmox: $name failed during $step. Its template $vmid on $(_pve_here NODE) is kept; to delete it:" >&2
        echo "  ssh root@$(_pve_here HOST) qm destroy $vmid --purge" >&2 ;;
      5)
        if [ "$side" = replica ]; then
          echo "proxmox: the copy to $PVE_REPLICA_NODE was not finished. If the restore still completes, it leaves a guest $vmid there with image-run=$_PVE_CANDIDATE_RUN in its description: delete it" >&2
        fi ;;
      *)
        echo "proxmox: could not mark VM $vmid on $(_pve_here NODE) as failed (exit $rc); check whose it is before you delete it" >&2
        failed=1 ;;
    esac
  done
  return "$failed"
}

# On the node backend_start or backend_prove_start left selected.
backend_destroy() {
  local vmid="$BUILD_VM_ID"
  if [ -z "$vmid" ]; then
    return 0
  fi
  _pve_guard_vmid "$vmid" "$_PVE_BLOCK_MAX"
  _pve_set_owned
  _pve_locked "$vmid" "$(_pve_destroy_script "$vmid" "$_PVE_OWNED" "is not tagged image-build=$RUN_ID")" >&2
  BUILD_VM_ID=""
  _pve_use_node build
}

backend_leftovers() {
  query "" _pve_leftovers
}

# A VMID is unique in the cluster, so the ID alone says which node it is on.
backend_destroy_id() {
  local now node cfg rc=0 expired
  _pve_guard_vmid "$1" "$_PVE_LEFTOVER_MAX"
  _pve_use_node build
  node="$(query "$PVE_NODE" _pve_node_of "$1")"
  if [ "$node" != "$PVE_NODE" ] && [ "$node" = "$PVE_REPLICA_NODE" ]; then
    _pve_use_node replica
  fi
  now="$(_pve_now)"
  cfg="$(query '{"description": "image-build=ib-000000000000-0000 image-build-expires=000000000000"}' \
    _pve_config "$1")"
  printf '%s' "$cfg" | _pve_py expired "$now" || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "proxmox: VM $1 is not a tagged, expired build VM on $(_pve_here NODE); not destroyed" >&2
    return 1
  fi
  # Re-checked on the node, in the destroy command itself: one image-build tag
  # in RUN_ID format, and one 12-digit expiry in the past.
  expired='[ "$(printf "%s\n" "$w" | grep -c "^image-build=")" = 1 ] && printf "%s\n" "$w" | grep -qx "image-build=ib-[0-9]\{12\}-[0-9a-f]\{4\}\([0-9a-f]\{12\}\)\{0,1\}" && e=$(printf "%s\n" "$w" | sed -n "s/^image-build-expires=//p") && [ "$(printf "%s\n" "$e" | grep -cx "[0-9]\{12\}")" = 1 ] && [ "$e" -lt '"$now"' ]'
  _pve_locked "$1" "$(_pve_destroy_script "$1" "$expired" "is not a tagged, expired build VM")" >&2
}

backend_templates_yaml() {
  if ! [[ "$1" =~ ^(${_PVE_NODE_CHARS}):([0-9]+),(${_PVE_NODE_CHARS}):([0-9]+)$ ]]; then
    die "proxmox: image ID '$1' is not <node>:<vmid>,<node>:<vmid>"
  fi
  printf 'template_locations: {%s: %s, %s: %s}\n' "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}" \
    "${BASH_REMATCH[3]}" "${BASH_REMATCH[4]}"
}
