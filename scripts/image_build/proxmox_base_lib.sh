# shellcheck shell=bash
#
# The engine shared by the Proxmox Linux base scripts (proxmox_base_ubuntu.sh,
# proxmox_base_rocky.sh). Sourced, never run: the caller sources
# proxmox_base_common.sh, parses its options (parse_linux_options) and then
# sets, before sourcing this file,
#   PIN_URL, PIN_SHA256  the default cloud image: the dated https URL it is
#               fetched from when it is not on the node yet, and its SHA-256.
#               A file on the node, or a download, that hashes to anything
#               else stops the run before anything is created. --image-url
#               and --sha256 replace them; --image alone names a file that
#               must be on the node;
#   SHA_SOURCE  where the distribution publishes an image's SHA-256, for the
#               error when --image-url comes without --sha256;
#   IMAGE_URL_RE, IMAGE_URL_FORM  the regex a dated image URL of this
#               distribution matches, and its description for errors;
#   image_file  prints the node-side file name for a URL (dated, so two
#               pins never share a path);
#   NAME        the template name, base-<distro>-<...>-<DATE>;
#   BASE_LABEL  the cloud image's distribution and release, for the
#               template description ("Ubuntu 24.04", "Rocky Linux 9");
#   user_data        prints the first-boot cloud-config (no key, no password);
#   finalize_script  prints the script run as root in the guest, through the
#                    guest agent, once cloud-init is done.
# and may set
#   BUILD_CPU   a Proxmox CPU type for the template (clones inherit it);
#               unset keeps qm's default (kvm64).
# It checks the config and the cluster, creates the VM, imports the cloud
# image, boots it with the user-data, runs the finalize, removes the
# cloud-init drive and makes the VM a template. Every guarantee in the
# callers' headers (VMID block, marker-checked cleanup, snippet removal) is
# kept here and in proxmox_base_common.sh. The cloud image is pinned by URL
# and SHA-256 and checked before anything is created: a mismatch fails closed.

BUILD_MEMORY=2048
BUILD_CORES=2
SCRIPT_NAME="scripts/image_build/$(basename "$0")"
ISO_DIR=/var/lib/vz/template/iso

# --- the cloud image: pinned bytes, and only a dated URL to fetch them -----
if [ -n "$IMAGE_URL" ]; then
    [ "$SHA_GIVEN" -eq 1 ] || die "--image-url needs --sha256 (the image's SHA-256 from $SHA_SOURCE)"
elif [ -z "$IMAGE" ]; then
    IMAGE_URL="$PIN_URL"
fi
[ "$SHA_GIVEN" -eq 1 ] || IMAGE_SHA256="$PIN_SHA256"

load_config

[[ "$IMAGE_SHA256" =~ ^[0-9a-f]{64}$ ]] || die "--sha256 must be 64 lowercase hex digits (got '$IMAGE_SHA256')"
if [ -n "$IMAGE_URL" ]; then
    case "${IMAGE_URL,,}" in
        *latest*|*/current/*) die "--image-url $IMAGE_URL names a moving image; pin a dated $IMAGE_URL_FORM" ;;
    esac
    [[ "$IMAGE_URL" =~ $IMAGE_URL_RE && "$IMAGE_URL" != *..* ]] \
        || die "--image-url must be a dated $IMAGE_URL_FORM over https (got '$IMAGE_URL')"
    IMAGE="${IMAGE:-$ISO_DIR/$(image_file "$IMAGE_URL")}"
fi
[[ "$IMAGE" =~ ^/[A-Za-z0-9._/-]+$ && "$IMAGE" != *..* ]] || die "--image must be an absolute path (got '$IMAGE')"
[[ "$SNIPPETS" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || die "--snippets must be a storage name (got '$SNIPPETS')"
check_common_options 20G

SNIPPET_FILE="$NAME-user.yaml"

# --- checks (read-only, in both modes) -------------------------------------
check_cluster

# A file already on the node is used only if it is the pinned bytes; an
# absent one is fetched (with --apply, below) only from a dated URL.
IMAGE_FETCH=0
if pve test -f "$IMAGE"; then
    image_sha="$(pve sha256sum "$IMAGE" | cut -d' ' -f1)"
    [ "$image_sha" = "$IMAGE_SHA256" ] \
        || die "cloud image $IMAGE on $PVE_NODE has sha256 $image_sha, not the pinned $IMAGE_SHA256; refusing"
elif [ -n "$IMAGE_URL" ]; then
    IMAGE_FETCH=1
    image_sha="$IMAGE_SHA256"
else
    die "cloud image $IMAGE not found on $PVE_NODE"
fi
snippet_path="$(pve pvesm path "$SNIPPETS:snippets/$SNIPPET_FILE")" \
    || die "storage $SNIPPETS has no snippets content type"
pve test -d "$(dirname "$snippet_path")" || die "snippet directory $(dirname "$snippet_path") does not exist on $PVE_NODE"
if pve test -e "$snippet_path"; then
    die "$snippet_path already exists; remove it or pick another --date"
fi

if [ "$APPLY" -eq 1 ]; then say "== base template: APPLY =="; else say "== base template: dry run (nothing will change) =="; fi
say "VM $VMID '$NAME' on $PVE_NODE: disk $DISK on $PVE_STORAGE, net0 $PVE_BUILD_BRIDGE VLAN $PVE_BUILD_VLAN (DHCP)"
if [ "$IMAGE_FETCH" -eq 1 ]; then
    say "  image:     $IMAGE (not on $PVE_NODE: fetched from $IMAGE_URL, must hash to sha256 $IMAGE_SHA256)"
else
    say "  image:     $IMAGE (sha256 $image_sha, the pinned hash)"
fi
say "  user-data: $SNIPPETS:snippets/$SNIPPET_FILE (deleted afterwards)"
say "  $PVE_NODE MemAvailable: $((avail_kib / 1024 / 1024)) GiB"
say "  guests in 8000-8999 now:${in_block:+$'\n'$in_block}${in_block:- none}"

# The node-side fetch of the cloud image: download beside the target, check
# the pinned SHA-256, and only then move it into place; a failed or wrong
# download leaves nothing behind. $1 path, $2 URL, $3 SHA-256.
fetch_script() {
    cat <<'EOF'
set -eu
part="$1.part"
trap 'rm -f "$part"' EXIT
curl -fsSL --retry 3 -o "$part" "$2"
got="$(sha256sum "$part" | cut -d' ' -f1)"
if [ "$got" != "$3" ]; then
    echo "downloaded $2 has sha256 $got, not the pinned $3" >&2
    exit 3
fi
mv "$part" "$1"
EOF
}

# --- cleanup ---------------------------------------------------------------
# Delete the user-data snippet; the state is cleared only once the node
# confirms the file is gone.
remove_run_file() {
    say "+ rm -f $snippet_path"
    if [ "$(pve sh -c "rm -f -- $(q "$snippet_path") && if [ -e $(q "$snippet_path") ]; then echo present; else echo absent; fi")" = absent ]; then
        RUN_FILE_ARMED=0
        return 0
    fi
    say "ERROR: the first-boot user-data snippet $snippet_path on $PVE_NODE was NOT deleted."
    say "       Delete it by hand: rm -f $(q "$snippet_path") on $PVE_NODE."
    return 1
}

arm_cleanup

# --- apply -----------------------------------------------------------------
say "  marker:    $RUN_TAG (in the description until the VM is a template)"
if [ "$IMAGE_FETCH" -eq 1 ]; then
    run sh -c "$(fetch_script)" fetch "$IMAGE" "$IMAGE_URL" "$IMAGE_SHA256" \
        || die "fetching $IMAGE_URL to $IMAGE on $PVE_NODE failed (see above); nothing was created"
fi
if [ "$APPLY" -eq 1 ]; then
    # The path was checked absent above: what is there from now on is ours.
    RUN_FILE_ARMED=1
    say "+ write $snippet_path"
    user_data | pve_in sh -c "cat > $(q "$snippet_path")"
else
    say "would write $snippet_path:"
    user_data | sed 's/^/    /' >&2
fi

VM_ARMED="$APPLY"
cpu_args=()
if [ -n "${BUILD_CPU:-}" ]; then cpu_args=(--cpu "$BUILD_CPU"); fi
run qm create "$VMID" --name "$NAME" --ostype l26 ${cpu_args[@]+"${cpu_args[@]}"} --cores "$BUILD_CORES" --memory "$BUILD_MEMORY" \
    --agent enabled=1 --scsihw virtio-scsi-single --serial0 socket --vga serial0 \
    --net0 "virtio,bridge=$PVE_BUILD_BRIDGE,tag=$PVE_BUILD_VLAN" \
    --description "$RUN_TAG $NAME under construction by $(basename "$SCRIPT_NAME"); not a template yet"

run qm set "$VMID" --scsi0 "$PVE_STORAGE:0,import-from=$IMAGE,discard=on" --boot order=scsi0
# Before first boot: cloud-init's growpart then gives the root filesystem
# the whole disk.
run qm resize "$VMID" scsi0 "$DISK"
run qm set "$VMID" --ide2 "$PVE_STORAGE:cloudinit" --cicustom "user=$SNIPPETS:snippets/$SNIPPET_FILE" \
    --ipconfig0 ip=dhcp
run qm start "$VMID"

if [ "$APPLY" -eq 1 ]; then
    say "waiting for the guest agent (the first boot installs it; up to 20 minutes)"
    tries=0
    until pve qm guest cmd "$VMID" ping >/dev/null 2>&1; do
        tries=$((tries + 1)); [ "$tries" -lt 120 ] || die "no guest agent on VM $VMID after 20 minutes"
        sleep 10
    done
    say "waiting for cloud-init to finish"
    tries=0
    while :; do
        st="$(pve qm guest exec "$VMID" --timeout 60 -- cloud-init status 2>/dev/null \
              | py 'import json,sys; print(json.load(sys.stdin).get("out-data",""))' 2>/dev/null)" || st=""
        case "$st" in
            *"status: done"*) break ;;
            *"status: error"*|*"status: degraded"*)
                pve qm guest exec "$VMID" --timeout 60 -- cloud-init status --long | exec_ok || true
                die "cloud-init on VM $VMID did not finish cleanly" ;;
        esac
        tries=$((tries + 1)); [ "$tries" -lt 120 ] || die "cloud-init on VM $VMID still running after 20 minutes"
        sleep 10
    done
    # The record of the first boot, warnings included.
    pve qm guest exec "$VMID" --timeout 60 -- cloud-init status --long | exec_ok || true
    say "+ finalize in the guest (qm guest exec $VMID --pass-stdin 1 -- /bin/bash -s)"
    finalize_script | pve_in qm guest exec "$VMID" --timeout 900 --pass-stdin 1 -- /bin/bash -s | exec_ok \
        || die "finalize failed in VM $VMID"
else
    say "would wait for the guest agent, then for 'cloud-init status: done'"
    say "would run as root in the guest (qm guest exec $VMID --pass-stdin 1 -- /bin/bash -s):"
    finalize_script | sed 's/^/    /' >&2
fi

run qm shutdown "$VMID" --timeout 300
if [ "$APPLY" -eq 1 ]; then
    [ "$(pve qm status "$VMID")" = "status: stopped" ] || die "VM $VMID did not stop"
fi
# The cloud-init drive goes: a clone that kept it would replay its config.
run qm set "$VMID" --delete ide2,cicustom,ipconfig0
if [ "$APPLY" -eq 1 ]; then
    if pve qm config "$VMID" | grep -E 'cloudinit|cicustom|ipconfig|^unused'; then
        die "VM $VMID still has a cloud-init drive or an unused volume (above)"
    fi
fi
run qm template "$VMID"
# A template is finished: from here a failure is reported, never destroyed.
VM_ARMED=0
run qm set "$VMID" --description "$NAME: $BASE_LABEL cloud image $(basename "$IMAGE") sha256 $image_sha, built $(date -u +%Y-%m-%d) by $SCRIPT_NAME. User builder: passwordless sudo, password locked, no key. No cloud-init drive, no host keys, empty machine-id." \
    || die "template $VMID is finished, but setting its description failed; it still reads 'under construction' with $RUN_TAG: set it by hand (qm set $VMID --description ...)"
if [ "$APPLY" -eq 1 ]; then
    remove_run_file || exit 1
else
    say "would run: rm -f $snippet_path"
fi

say ""
if [ "$APPLY" -ne 1 ]; then
    say "Dry run only. Re-run with --apply to create template $VMID."
    exit 0
fi
say "Template $VMID '$NAME' is ready on $PVE_NODE. Next:"
say "  1. Prove it: full-clone it to a test VMID in the block, boot it, check the contract, destroy the clone."
say "  2. Replicate: scripts/sync_template.sh $PVE_HOST $VMID <replica host> <replica storage> $((VMID + REPLICA_OFFSET))"
printf '%s\n' "$VMID"
