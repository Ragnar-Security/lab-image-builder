# shellcheck shell=bash
#
# Host-side helpers shared by the Proxmox base scripts: the Linux engine
# (proxmox_base_lib.sh, for proxmox_base_ubuntu.sh and proxmox_base_rocky.sh)
# and proxmox_base_windows.sh. Sourced, never run, before the caller parses
# its options and with SCRIPT_DIR set. Sourcing sets defaults and defines
# functions; it reads nothing and reaches no node. The caller sets NAME (the
# template name) before name_run and check_cluster, and defines
# remove_run_file before arm_cleanup.

CONFIG="${IMAGE_BUILD_CONFIG:-$SCRIPT_DIR/config.env}"
APPLY=0
VMID=""
DATE="$(date -u +%Y%m%d)"
MIN_AVAILABLE_KIB=$((16 * 1024 * 1024))
BLOCK_MIN=8000
BLOCK_MAX=8499
REPLICA_OFFSET=500
# Connecting is bounded, and a connection whose node stops answering ends
# after two minutes; a long command that prints nothing (hashing an ISO, a
# guest's reboot) is kept alive.
SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=8)

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
say() { printf '%s\n' "$*" >&2; }

# --- options ---------------------------------------------------------------
# The help is the calling script's header comment, up to its first blank line.
print_help() { sed -n '3,/^$/p' "$0" | sed -e '$d' -e 's/^# \{0,1\}//'; }
unknown_option() { printf 'ERROR: unknown option %s\n' "$1" >&2; exit 2; }

# The options of the two Linux scripts. They are parsed here, not in
# proxmox_base_lib.sh, because sourcing that file runs the build. --release
# is an option only for a caller that set TAKES_RELEASE=1.
TAKES_RELEASE=0
parse_linux_options() {
    IMAGE=""
    IMAGE_URL=""
    IMAGE_SHA256=""
    SHA_GIVEN=0
    SNIPPETS=local
    DISK=20G
    while [ $# -gt 0 ]; do
        case "$1" in
            --apply) APPLY=1 ;;
            --dry-run) APPLY=0 ;;
            --release)
                [ "$TAKES_RELEASE" -eq 1 ] || unknown_option "$1"
                RELEASE="${2?--release needs 2004, 2204 or 2404}"; shift ;;
            --image) IMAGE="${2:?--image needs a path}"; shift ;;
            --image-url) IMAGE_URL="${2:?--image-url needs a URL}"; shift ;;
            --sha256) IMAGE_SHA256="${2?--sha256 needs a SHA-256}"; SHA_GIVEN=1; shift ;;
            --snippets) SNIPPETS="${2:?--snippets needs a storage}"; shift ;;
            --vmid) VMID="${2:?--vmid needs a VMID}"; shift ;;
            --date) DATE="${2:?--date needs YYYYMMDD}"; shift ;;
            --disk) DISK="${2:?--disk needs a size}"; shift ;;
            -h|--help) print_help; exit 0 ;;
            *) unknown_option "$1" ;;
        esac
        shift
    done
}

vmid_in_block() {
    [[ "$1" =~ ^[0-9]{4}$ ]] && [ "$1" -ge "$BLOCK_MIN" ] && [ "$1" -le "$BLOCK_MAX" ]
}

# The options every base script has. $1: an example --disk, for the error.
check_common_options() {
    [[ "$DATE" =~ ^20[0-9]{6}$ ]] || die "--date must be YYYYMMDD (got '$DATE')"
    [[ "$DISK" =~ ^[1-9][0-9]*G$ ]] || die "--disk must look like $1 (got '$DISK')"
    [ -z "$VMID" ] || vmid_in_block "$VMID" \
        || die "--vmid must be in $BLOCK_MIN-$BLOCK_MAX (got '$VMID'); never 9000 or above"
    command -v python3 >/dev/null || die "python3 is required"
}

# Choose this run's identity: RUN_TAG, the construction marker qm create puts
# in the VM's description, and RUN_NAME, the start of the name of every file
# the run writes on the node. Two runs for one base and date share NAME, never
# these, so neither can remove the other's files.
name_run() {
    local id
    id="$(date -u +%Y%m%d%H%M%S)-$(py 'import secrets; print(secrets.token_hex(4))')"
    [[ "$id" =~ ^[0-9]{14}-[0-9a-f]{8}$ ]] || die "unexpected run ID '$id'"
    RUN_TAG="proxmox-base-build=$id"
    RUN_NAME="$NAME-$id"
}

# --- config: only the PVE_ keys come back, as in build_image.sh ------------
load_config() {
    local assignments key
    [ -f "$CONFIG" ] || die "config $CONFIG does not exist"
    assignments="$(
        # shellcheck source=/dev/null
        source "$CONFIG" >&2 || exit 1
        for name in $(compgen -v PVE_); do
            printf '%s=%q\n' "$name" "${!name}"
        done
    )" || die "config $CONFIG could not be loaded"
    eval "$assignments"
    PVE_NODE="${PVE_NODE:-pve}"
    for key in PVE_HOST PVE_NODE PVE_STORAGE PVE_BUILD_BRIDGE PVE_BUILD_VLAN; do
        [ -n "${!key:-}" ] || die "$key is not set in $CONFIG"
    done
    for key in PVE_HOST PVE_NODE PVE_STORAGE PVE_BUILD_BRIDGE; do
        [[ "${!key}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || die "$key must match [A-Za-z0-9][A-Za-z0-9._-]* (got '${!key}')"
    done
    [[ "$PVE_BUILD_VLAN" =~ ^[1-9][0-9]{0,3}$ && "$PVE_BUILD_VLAN" -le 4094 ]] \
        || die "PVE_BUILD_VLAN must be 1-4094 (got '$PVE_BUILD_VLAN')"
}

# --- remote layer ----------------------------------------------------------
# One argument for the node's root shell: bare when it holds only characters
# no shell reads, single-quoted otherwise.
q() {
    if [[ "$1" =~ ^[A-Za-z0-9._/:=,@+%-]+$ ]]; then
        printf '%s' "$1"
    else
        printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
    fi
}
line_of() {
    local arg line=""
    for arg in "$@"; do line+="${line:+ }$(q "$arg")"; done
    printf '%s' "$line"
}
# Reads, always run. pve_in passes this script's stdin through.
pve() { ssh -n "${SSH_OPTS[@]}" root@"$PVE_HOST" "$(line_of "$@")"; }
pve_in() { ssh "${SSH_OPTS[@]}" root@"$PVE_HOST" "$(line_of "$@")"; }
# Changes: printed in a dry run, run with --apply.
run() {
    if [ "$APPLY" -eq 1 ]; then say "+ $(line_of "$@")"; pve "$@"; else say "would run: $(line_of "$@")"; fi
}

py() { python3 -c "$1" "${@:2}"; }

# The agent's JSON for one finished command: print its output, fail unless
# it exited 0.
exec_ok() {
    py '
import json, sys
r = json.load(sys.stdin)
for k in ("out-data", "err-data"):
    if r.get(k):
        sys.stderr.write(r[k] if r[k].endswith("\n") else r[k] + "\n")
if r.get("exited") not in (1, True):
    sys.exit("guest command did not finish within the timeout")
sys.exit(0 if r.get("exitcode") == 0 else "guest command exited %s" % r.get("exitcode"))
'
}

# --- checks (read-only, in both modes) -------------------------------------
# Is PVE_HOST the node PVE_NODE, is the VMID (chosen here unless given) free
# and the name unused, and has the node enough memory? Sets VMID, avail_kib
# and in_block (the guests now in 8000-8999, one per line).
check_cluster() {
    local node resources
    node="$(pve hostname)" || die "cannot reach root@$PVE_HOST over SSH"
    [ "${node%%.*}" = "$PVE_NODE" ] || die "root@$PVE_HOST is node '${node%%.*}', but PVE_NODE is '$PVE_NODE'"

    resources="$(pve pvesh get /cluster/resources --type vm --output-format json)"
    # Prints the chosen VMID, or exits 1 naming why.
    VMID="$(printf '%s' "$resources" | py '
import json, sys
want, name, lo, hi, off = sys.argv[1], sys.argv[2], *map(int, sys.argv[3:6])
r = json.load(sys.stdin)
used = {int(x["vmid"]) for x in r}
for x in r:
    if x.get("name") == name:
        sys.exit("a guest named %s already exists (VMID %s); pick another --date" % (name, x["vmid"]))
if want:
    v = int(want)
    if v in used or v + off in used:
        sys.exit("VMID %d or its replica %d is in use; this script never touches an existing guest" % (v, v + off))
    print(v)
    sys.exit(0)
for v in range(lo, hi + 1):
    if v not in used and v + off not in used:
        print(v)
        sys.exit(0)
sys.exit("no free VMID pair in %d-%d" % (lo, hi))
' "$VMID" "$NAME" "$BLOCK_MIN" "$BLOCK_MAX" "$REPLICA_OFFSET")" || die "no usable VMID (see above)"
    vmid_in_block "$VMID" || die "VMID '$VMID' is outside $BLOCK_MIN-$BLOCK_MAX; refusing"
    # The config file is the last word on whether a VMID exists.
    if [ -n "$(pve sh -c "ls /etc/pve/nodes/*/qemu-server/$VMID.conf /etc/pve/nodes/*/lxc/$VMID.conf 2>/dev/null || true")" ]; then
        die "VMID $VMID is in use"
    fi

    avail_kib="$(pve sh -c "sed -n 's/^MemAvailable: *\([0-9]*\) kB/\1/p' /proc/meminfo")"
    [[ "$avail_kib" =~ ^[0-9]+$ ]] || die "cannot read MemAvailable on $PVE_NODE"
    [ "$avail_kib" -ge "$MIN_AVAILABLE_KIB" ] \
        || die "$PVE_NODE has $((avail_kib / 1024 / 1024)) GiB available; 16 GiB is the floor"

    in_block="$(printf '%s' "$resources" | py '
import json, sys
for x in sorted(json.load(sys.stdin), key=lambda x: x["vmid"]):
    if 8000 <= int(x["vmid"]) <= 8999:
        print("  %s %s %s %s" % (x["vmid"], x.get("node"), x.get("name"), "template" if x.get("template") else x.get("status")))
')"
}

# --- the last check before qm template --------------------------------------
# Die unless VM $VMID's config can be read and has no line matching the
# extended regex $1. $2 names what such a line means. A read that fails says
# nothing about the VM, so it stops the run too.
require_config_without() {
    local config
    config="$(pve qm config "$VMID")" || die "cannot read the config of VM $VMID to check it for $2"
    if printf '%s\n' "$config" | grep -E "$1" >&2; then
        die "VM $VMID still has $2 (above)"
    fi
}

# --- cleanup ---------------------------------------------------------------
# The node-side destroy of VM $VMID: one sh script, so the node itself checks
# the marker immediately before `qm stop` and again before `qm destroy`, with
# no round trip in which the VMID could change hands (as the Proxmox
# backend's destroy does). Exit 0: destroyed. 5: no such VMID anywhere.
# 3: refused (a template, another node's guest, or no marker). 4: the config
# could not be read. 6: qm stop or qm destroy failed (255: SSH failed).
cleanup_script() {
    cat <<EOF
set -e
v=$VMID
check() {
  if ! c=\$(qm config \$v 2>/dev/null); then
    e=\$(qm config \$v 2>&1 >/dev/null) || true
    case "\$e" in
      *"/\$v.conf' does not exist"*) ;;
      *) echo "cannot read the config of VM \$v (\${e:-qm config failed})" >&2; exit 4 ;;
    esac
    if ! ls -d /etc/pve/nodes >/dev/null 2>&1; then
      echo "/etc/pve/nodes is not readable (cluster filesystem down?)" >&2; exit 4
    fi
    if [ -n "\$(ls /etc/pve/nodes/*/qemu-server/\$v.conf /etc/pve/nodes/*/lxc/\$v.conf 2>/dev/null)" ]; then
      echo "VMID \$v is a guest on another node" >&2; exit 3
    fi
    exit 5
  fi
  if printf '%s\n' "\$c" | grep -qx 'template: 1'; then
    echo "VM \$v is a template" >&2; exit 3
  fi
  if ! printf '%s\n' "\$c" | grep -qxF 'name: $NAME' \\
     || ! printf '%s\n' "\$c" | sed -n 's/^description: //p' | tr ' ' '\n' | grep -qxF '$RUN_TAG'; then
    echo "VM \$v is not named $NAME or does not carry this run's marker $RUN_TAG" >&2; exit 3
  fi
}
check
qm stop \$v || exit 6
check
qm destroy \$v --purge 1 || exit 6
EOF
}

# Destroy VM $VMID if, and only if, the node shows it carries RUN_TAG.
destroy_vm() {
    local rc=0
    if ! vmid_in_block "$VMID"; then
        say "ERROR: VMID '$VMID' is outside $BLOCK_MIN-$BLOCK_MAX; not touched"
        return 1
    fi
    say "+ destroy VM $VMID on $PVE_NODE if it carries $RUN_TAG"
    pve sh -c "$(cleanup_script)" >&2 || rc=$?
    case "$rc" in
        0)
            VM_ARMED=0
            say "VM $VMID ('$NAME', $RUN_TAG) was destroyed: the run stopped before the template was finished." ;;
        5)
            VM_ARMED=0
            say "No VM $VMID exists on the cluster now; nothing was destroyed. If this run stopped while"
            say "  qm create was still running on $PVE_NODE, check again: a VM $VMID named $NAME whose"
            say "  description carries $RUN_TAG is this run's (qm config $VMID; qm destroy $VMID --purge 1)." ;;
        *)
            say "ERROR: VM $VMID was NOT destroyed (exit $rc; reason above). Inspect it on $PVE_NODE: qm config $VMID."
            say "       Remove it by hand (qm destroy $VMID --purge 1) only if it is not a template and its"
            say "       description carries this run's marker $RUN_TAG."
            return 1 ;;
    esac
}

on_exit() {
    local status=$?
    set +e
    trap '' INT TERM HUP
    if [ "$VM_ARMED" -eq 1 ]; then
        [ "$status" -ne 0 ] || status=1
        say ""
        say "ERROR: the run stopped before template $VMID was finished; cleaning up."
        destroy_vm
    fi
    if [ "$RUN_FILE_ARMED" -eq 1 ]; then
        remove_run_file || { [ "$status" -ne 0 ] || status=1; }
    fi
    exit "$status"
}

# Clean up on every exit from here on. qm create writes RUN_TAG into the
# description, so the VM is recognised by what the node holds, not by a flag
# set after a call returns: a create that succeeds but whose SSH session
# drops, or a run interrupted while qm create runs, still leaves a VM this run
# can prove is its own. The marker stays until the VM is a template.
#
# The caller sets VM_ARMED=1 before qm create, and RUN_FILE_ARMED=1 before it
# writes its file on the node (user-data snippet, answer-file ISO), so an
# interruption at any point is covered. Each is cleared only once its cleanup
# is confirmed: remove_run_file, the caller's, deletes that file and clears
# RUN_FILE_ARMED, or reports the failure and returns non-zero.
arm_cleanup() {
    VM_ARMED=0
    RUN_FILE_ARMED=0
    trap on_exit EXIT
    trap 'exit 129' HUP
    trap 'exit 130' INT
    trap 'exit 143' TERM
}
