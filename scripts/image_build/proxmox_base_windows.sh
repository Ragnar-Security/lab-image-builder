#!/usr/bin/env bash
#
# Create the Proxmox base template for Windows image builds,
# base-<os>-<yyyymmdd>: Windows Server 2022, 2019 or 2016 Standard Evaluation
# (Desktop Experience), installed unattended from the evaluation ISO,
# updated, and sysprepped. Runs on the build host, next to config.env, and
# reaches PVE_HOST as root over SSH (key auth), as build_image.sh does.
#
# Usage: scripts/image_build/proxmox_base_windows.sh [--apply] [options]
#   --os ws2022|ws2019|ws2016
#                       Windows Server release (default ws2022). Selects the
#                       image in the ISO (Windows Server <year>
#                       SERVERSTANDARD), the virtio-win driver directory
#                       (2k22, 2k19, 2k16), the default --iso and the name.
#                       ws2016 has no OpenSSH capability: the base installs a
#                       pinned Win32-OpenSSH release instead
#                       (windows_base/install-openssh.ps1)
#   --iso VOLID         installation ISO
#                       (default local:iso/Windows_Server_<year>_EVAL.iso)
#   --virtio-iso VOLID  virtio-win ISO (default local:iso/virtio-win-0.1.302.iso)
#   --iso-store STORE   storage with the `iso` content type for the run's own
#                       answer-file ISO, deleted afterwards (default local)
#   --vmid N            VMID in 8000-8499 (default: the lowest V with V and
#                       V+500 free, so the replica can sit at V+500)
#   --date YYYYMMDD     date in the name (default today, UTC)
#   --disk SIZE         system disk, e.g. 40G (default 40G); the Proxmox
#                       backend does not resize, so this is every image's
#                       disk size and the recipe's DISK_GB
#   --skip-updates      do not run Windows Update (the template then carries
#                       the ISO's build; say so wherever it is used)
#
# Dry run by default: reads the cluster and prints every command that would
# change it. --apply runs them. It never touches an existing guest: a VMID in
# use, a VMID outside 8000-8499, or a template name already taken is an
# error. Config: the PVE_ keys of config.env (IMAGE_BUILD_CONFIG overrides
# the path); it uses PVE_HOST, PVE_NODE, PVE_STORAGE, PVE_BUILD_BRIDGE and
# PVE_BUILD_VLAN. The guest-side files are in windows_base/ next to it.
#
# The template meets the README's base-template contract for Windows:
#   - Administrator is the only account; each clone gets its own random
#     password in the specialize pass (randomize-admin.ps1, never output);
#     no answer file holds a password;
#   - OpenSSH Server installed; key login for Administrator through
#     C:\ProgramData\ssh\administrators_authorized_keys (sshd's default
#     `Match Group administrators`), password login off, default shell
#     cmd.exe, tcp/22 open on every firewall profile;
#   - QEMU guest agent (and the virtio drivers) installed, starting
#     automatically;
#   - DHCP on its network interface, with no cached lease (released before
#     sysprep), so each clone asks for its own address;
#   - no SSH key, no host keys: sysprep /generalize /oobe /mode:vm, then
#     shut down. On a clone's first boot Windows runs specialize, reboots
#     once, runs OOBE unattended, and only then SetupComplete.cmd enables and
#     starts sshd, which writes the clone's own host keys, and deletes the
#     answer file and the password script. So an SSH session the builder
#     opens can no longer be cut by setup's own reboot.
#   - Windows Update applied until no update is left (unless --skip-updates),
#     superseded components removed.
# First boot installs from the ISO with an answer file on a per-run ISO
# (autounattend.xml with a random install password, plus the scripts); one
# automatic logon installs the virtio drivers and the guest agent; the rest is
# done through the guest agent, each long step as a SYSTEM scheduled task.
#
# A run that fails or is interrupted (INT, TERM, HUP) after it began to
# create the VM destroys that VM, but only after the node shows it is not a
# template and its description carries this run's construction marker
# (proxmox-base-build=<time>-<random>, written by qm create itself); any
# other VM at that VMID is named and left alone. The run's ISO is deleted on
# every exit, and an error names it if the node cannot confirm it is gone.
#
# Then prove the base (README "Base-template contract") with a test clone and
# replicate it: scripts/sync_template.sh <PVE_HOST> <vmid> <replica host>
#   <replica storage> <vmid+500>.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=proxmox_base_common.sh
source "$SCRIPT_DIR/proxmox_base_common.sh"
# Hashing an ISO or rebooting the guest can be silent for many minutes.
SSH_OPTS+=(-o ServerAliveInterval=30)
FILES_DIR="$SCRIPT_DIR/windows_base"
# Copied onto the run's ISO; autounattend.xml is generated from its .in.
GUEST_FILES=(firstlogon.ps1 step.ps1 prepare.ps1 windows_update.ps1 cleanup.ps1 finalize.ps1
             sysprep-unattend.xml randomize-admin.ps1 SetupComplete.cmd)

OS_ID=ws2022
ISO=""
VIRTIO_ISO=local:iso/virtio-win-0.1.302.iso
ISO_STORE=local
DISK=40G
UPDATES=1
# More while building (updates are CPU-bound); the template keeps what the
# Windows recipe asks for. The builder sets both per build anyway.
BUILD_MEMORY=8192
BUILD_CORES=4
TEMPLATE_MEMORY=4096
TEMPLATE_CORES=2
MAX_UPDATE_ROUNDS=8

stamp() { date -u +%H:%M:%S; }

while [ $# -gt 0 ]; do
    case "$1" in
        --apply) APPLY=1 ;;
        --dry-run) APPLY=0 ;;
        --os)
            [ $# -ge 2 ] || { printf 'ERROR: --os needs ws2022, ws2019 or ws2016\n' >&2; exit 2; }
            OS_ID="$2"; shift ;;
        --iso) ISO="${2:?--iso needs a volume ID}"; shift ;;
        --virtio-iso) VIRTIO_ISO="${2:?--virtio-iso needs a volume ID}"; shift ;;
        --iso-store) ISO_STORE="${2:?--iso-store needs a storage}"; shift ;;
        --vmid) VMID="${2:?--vmid needs a VMID}"; shift ;;
        --date) DATE="${2:?--date needs YYYYMMDD}"; shift ;;
        --disk) DISK="${2:?--disk needs a size}"; shift ;;
        --skip-updates) UPDATES=0 ;;
        -h|--help) print_help; exit 0 ;;
        *) unknown_option "$1" ;;
    esac
    shift
done

# --- the Windows Server release ---------------------------------------------
# YEAR names the image in the ISO and the default ISO; VIRTIO_DIR is the
# virtio-win driver directory for that release; OSTYPE is Proxmox's.
case "$OS_ID" in
    ws2022) YEAR=2022 VIRTIO_DIR=2k22 OSTYPE=win11 ;;
    ws2019) YEAR=2019 VIRTIO_DIR=2k19 OSTYPE=win10 ;;
    ws2016) YEAR=2016 VIRTIO_DIR=2k16 OSTYPE=win10
        # No OpenSSH.Server capability on Server 2016 (prepare.ps1).
        GUEST_FILES+=(install-openssh.ps1) ;;
    *) printf "ERROR: --os must be one of ws2022, ws2019, ws2016 (got '%s')\n" "$OS_ID" >&2; exit 2 ;;
esac
ISO="${ISO:-local:iso/Windows_Server_${YEAR}_EVAL.iso}"

load_config

for opt in "--iso=$ISO" "--virtio-iso=$VIRTIO_ISO"; do
    [[ "${opt#*=}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*:iso/[A-Za-z0-9._+-]+\.[iI][sS][oO]$ ]] \
        || die "${opt%%=*} must be a <storage>:iso/<file>.iso volume ID (got '${opt#*=}')"
done
[[ "$ISO_STORE" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || die "--iso-store must be a storage name (got '$ISO_STORE')"
check_common_options 40G
for f in autounattend.xml.in "${GUEST_FILES[@]}"; do
    [ -f "$FILES_DIR/$f" ] || die "$FILES_DIR/$f is missing"
done

NAME="base-$OS_ID-$DATE"
GEN_ISO_FILE="$NAME-answer.iso"
GEN_ISO="$ISO_STORE:iso/$GEN_ISO_FILE"

# --- guest layer (through the QEMU guest agent, as SYSTEM) ------------------
# PowerShell from stdin, run in the guest; prints the agent's JSON. The
# script travels as -EncodedCommand, so no shell or cmd.exe quoting applies.
gexec() {
    local enc
    # No progress records: over the agent they arrive as CLIXML on stderr.
    enc="$({ printf "\$ProgressPreference = 'SilentlyContinue'\n"; cat; } \
        | py 'import base64, sys; print(base64.b64encode(sys.stdin.read().encode("utf-16-le")).decode())')"
    pve qm guest exec "$VMID" --timeout "$1" -- powershell.exe -NoProfile -NonInteractive \
        -ExecutionPolicy Bypass -EncodedCommand "$enc"
}

# stdout of a guest command that exited 0; non-zero (and no output) otherwise.
exec_out() {
    py '
import json, sys
r = json.load(sys.stdin)
if r.get("exited") not in (1, True) or r.get("exitcode") != 0:
    sys.exit(1)
sys.stdout.write(r.get("out-data", ""))
'
}

wait_agent() {
    local limit="$1" start=$SECONDS
    say "$(stamp) waiting up to $((limit / 60)) min for the guest agent"
    until pve qm guest cmd "$VMID" ping >/dev/null 2>&1; do
        [ $((SECONDS - start)) -lt "$limit" ] || die "no guest agent on VM $VMID after $((limit / 60)) minutes"
        sleep 15
    done
    say "$(stamp) guest agent answers ($((SECONDS - start)) s)"
}

# PowerShell that prints this boot's identity: the record ID of the newest
# "operating system started" event (Kernel-General 12) in the System log.
# Each boot writes one and normal log rotation keeps record IDs growing, so
# any change is a reboot (LastBootUpTime is not: it changed within one boot
# on an image build, and a fast reboot can land within the same minute). The
# one exception is finalize.ps1, which clears the System log; it must stay
# the last step, because no step after it may rely on BOOT_PS.
BOOT_PS="[string](Get-WinEvent -MaxEvents 1 -FilterHashtable @{LogName='System'; ProviderName='Microsoft-Windows-Kernel-General'; Id=12}).RecordId"

# Wait until the guest has settled after a boot: Windows servicing
# (TrustedInstaller) can restart it on its own shortly after an update
# reboot, and a step started before that is killed with it. Settled: the
# same boot and TrustedInstaller stopped on three reads 30 s apart.
settle() {
    local start=$SECONDS boot="" quiet=0 cur
    say "$(stamp) waiting for the guest to settle (no servicing restart)"
    while [ "$quiet" -lt 3 ]; do
        [ $((SECONDS - start)) -lt 3600 ] || die "VM $VMID did not settle within 60 minutes (Windows servicing still running or rebooting)"
        sleep 30
        cur="$(printf '"%s" + " " + (Get-Service TrustedInstaller).Status\n' "\$($BOOT_PS)" \
               | gexec 30 2>/dev/null | exec_out 2>/dev/null | tr -d '\r\n')" || cur=""
        if [[ "$cur" =~ ^([0-9]+)\ Stopped$ ]] && [ "${BASH_REMATCH[1]}" = "$boot" ]; then
            quiet=$((quiet + 1))
        else
            quiet=0
            if [[ "$cur" =~ ^([0-9]+)\  ]]; then
                [ -z "$boot" ] || [ "${BASH_REMATCH[1]}" = "$boot" ] || say "$(stamp) the guest booted again (Windows servicing)"
                boot="${BASH_REMATCH[1]}"
                [[ "$cur" == *Stopped ]] && quiet=1
            fi
        fi
    done
    say "$(stamp) settled on boot $boot ($((SECONDS - start)) s)"
}

# Run windows_base/<name>.ps1 in the guest as a SYSTEM scheduled task
# (step.ps1) and wait for it; prints its output and returns its exit code,
# or 99 if the guest rebooted while the step ran (the step was killed).
run_step() {
    local name="$1" limit="$2" start=$SECONDS st="" rc boot now
    say "$(stamp) step $name (up to $((limit / 60)) min)"
    boot="$(printf '%s\n' "$BOOT_PS" | gexec 30 | exec_out | tr -d '\r\n')" \
        && [[ "$boot" =~ ^[0-9]+$ ]] || die "cannot read the boot identity of VM $VMID"
    printf '& C:\\basebuild\\step.ps1 -Start -Name %s\n' "$name" | gexec 60 | exec_ok \
        || die "could not start step $name in VM $VMID"
    while :; do
        sleep 20
        # The agent can be briefly busy or unreachable: keep polling.
        st="$(printf '(Get-Content -LiteralPath C:\\basebuild\\%s.status) + "|" + (%s)\n' "$name" "$BOOT_PS" \
              | gexec 30 2>/dev/null | exec_out 2>/dev/null | tr -d '\r\n')" || st=""
        now="${st#*|}"
        st="${st%%|*}"
        case "$st" in
            "exit "*) break ;;
        esac
        if [[ "$now" =~ ^[0-9]+$ ]] && [ "$now" != "$boot" ]; then
            say "$(stamp) step $name: the guest rebooted while it ran (boot $boot -> $now); the step was killed"
            return 99
        fi
        [ $((SECONDS - start)) -lt "$limit" ] || die "step $name in VM $VMID still running after $((limit / 60)) minutes"
    done
    rc="${st#exit }"
    say "$(stamp) step $name: exit $rc ($((SECONDS - start)) s)"
    printf 'Get-Content -LiteralPath C:\\basebuild\\%s.out -ErrorAction SilentlyContinue\nGet-Content -LiteralPath C:\\basebuild\\%s.err -ErrorAction SilentlyContinue | ForEach-Object { "[stderr] $_" }\n' \
        "$name" "$name" | gexec 60 | exec_out | sed 's/^/    /' >&2 || true
    [[ "$rc" =~ ^[0-9]+$ ]] || die "step $name reported '$st'"
    return "$rc"
}

# Run a step that must exit 0; one killed by a servicing reboot runs again
# once the guest has settled (every step is safe to repeat).
run_step_ok() {
    local rc tries=0
    while :; do
        rc=0
        run_step "$@" || rc=$?
        case "$rc" in
            0) return 0 ;;
            99) tries=$((tries + 1)); [ "$tries" -lt 3 ] || die "step $1 was cut by a reboot three times"; settle ;;
            *) die "step $1 failed in VM $VMID (exit $rc)" ;;
        esac
    done
}

# Reboot the guest, wait for the agent, and let it settle.
reboot_guest() {
    run qm reboot "$VMID" --timeout 1800
    wait_agent 3600
    settle
}

# --- checks (read-only, in both modes) -------------------------------------
check_cluster

iso_path="$(pve pvesm path "$ISO")" || die "cannot resolve $ISO on $PVE_NODE"
virtio_path="$(pve pvesm path "$VIRTIO_ISO")" || die "cannot resolve $VIRTIO_ISO on $PVE_NODE"
pve test -f "$iso_path" || die "installation ISO $iso_path not found on $PVE_NODE"
pve test -f "$virtio_path" || die "virtio-win ISO $virtio_path not found on $PVE_NODE"
gen_iso_path="$(pve pvesm path "$GEN_ISO")" || die "storage $ISO_STORE has no iso content type"
pve test -d "$(dirname "$gen_iso_path")" || die "ISO directory $(dirname "$gen_iso_path") does not exist on $PVE_NODE"
if pve test -e "$gen_iso_path"; then
    die "$gen_iso_path already exists; remove it or pick another --date"
fi
pve sh -c 'command -v genisoimage' >/dev/null || die "genisoimage is not installed on $PVE_NODE"
say "hashing $iso_path (a few minutes over NFS)"
iso_sha="$(pve sha256sum "$iso_path" | cut -d' ' -f1)"
virtio_sha="$(pve sha256sum "$virtio_path" | cut -d' ' -f1)"

if [ "$APPLY" -eq 1 ]; then say "== Windows base template: APPLY =="; else say "== Windows base template: dry run (nothing will change) =="; fi
say "VM $VMID '$NAME' on $PVE_NODE: disk $DISK on $PVE_STORAGE, net0 $PVE_BUILD_BRIDGE VLAN $PVE_BUILD_VLAN (DHCP)"
say "  install:   $ISO (sha256 $iso_sha)"
say "  virtio:    $VIRTIO_ISO (sha256 $virtio_sha)"
say "  answer:    $GEN_ISO (this run's; deleted afterwards)"
say "  updates:   $([ "$UPDATES" -eq 1 ] && echo "Windows Update until none is left (at most $MAX_UPDATE_ROUNDS rounds)" || echo 'SKIPPED (--skip-updates)')"
say "  $PVE_NODE MemAvailable: $((avail_kib / 1024 / 1024)) GiB"
say "  guests in 8000-8999 now:${in_block:+$'\n'$in_block}$([ -n "$in_block" ] || echo ' none')"

# --- the run's answer-file ISO ---------------------------------------------
# autounattend.xml with this run's install password; never printed.
INSTALL_PASSWORD="$(py '
import secrets, string
alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789!#%*-_=+"
while True:
    p = "".join(secrets.choice(alphabet) for _ in range(32))
    if any(c.isupper() for c in p) and any(c.islower() for c in p) and any(c.isdigit() for c in p) \
       and any(not c.isalnum() for c in p):
        print(p)
        break
')"
# autounattend.xml for this release: @@YEAR@@ and @@VIRTIO_DIR@@ first, then
# the password, so nothing in a password is read as a placeholder.
answer_file() {
    PW="$1" YEAR="$YEAR" VIRTIO_DIR="$VIRTIO_DIR" py '
import os, re, sys
t = open(sys.argv[1], encoding="utf-8").read()
for key in ("YEAR", "VIRTIO_DIR", "ADMIN_PASSWORD"):
    if "@@%s@@" % key not in t:
        sys.exit("no @@%s@@ in %s" % (key, sys.argv[1]))
t = t.replace("@@YEAR@@", os.environ["YEAR"]).replace("@@VIRTIO_DIR@@", os.environ["VIRTIO_DIR"])
left = sorted(set(re.findall(r"@@[A-Z_]+@@", t)) - {"@@ADMIN_PASSWORD@@"})
if left:
    sys.exit("unknown placeholder(s) %s in %s" % (", ".join(left), sys.argv[1]))
sys.stdout.write(t.replace("@@ADMIN_PASSWORD@@", os.environ["PW"]))
' "$FILES_DIR/autounattend.xml.in"
}
answer_file "$INSTALL_PASSWORD" | py 'import sys, xml.dom.minidom; xml.dom.minidom.parseString(sys.stdin.read())' \
    || die "autounattend.xml.in does not produce well-formed XML"

# --- cleanup ---------------------------------------------------------------
# Delete the run's ISO (and its staging directory); the state is cleared only
# once the node confirms both are gone.
stage_dir="/tmp/$NAME-answer.$$"
remove_run_file() {
    say "+ rm -rf $stage_dir $gen_iso_path"
    if [ "$(pve sh -c "rm -rf -- $(q "$stage_dir") $(q "$gen_iso_path") && if [ -e $(q "$gen_iso_path") ] || [ -e $(q "$stage_dir") ]; then echo present; else echo absent; fi")" = absent ]; then
        RUN_FILE_ARMED=0
        return 0
    fi
    say "ERROR: the run's answer-file ISO $gen_iso_path (or $stage_dir) on $PVE_NODE was NOT deleted;"
    say "       it holds the install password. Delete it by hand: rm -rf $(q "$gen_iso_path") $(q "$stage_dir")."
    return 1
}

arm_cleanup

# --- apply -----------------------------------------------------------------
say "  marker:    $RUN_TAG (in the description until the VM is a template)"
START=$SECONDS
if [ "$APPLY" -eq 1 ]; then
    # The paths were checked absent above: what is there from now on is ours.
    RUN_FILE_ARMED=1
    say "+ write $gen_iso_path (autounattend.xml, BASEBUILD.TAG, ${GUEST_FILES[*]})"
    pve mkdir -m 700 "$stage_dir"
    answer_file "$INSTALL_PASSWORD" | pve_in sh -c "cat > $(q "$stage_dir/autounattend.xml")"
    for f in "${GUEST_FILES[@]}"; do
        pve_in sh -c "cat > $(q "$stage_dir/$f")" < "$FILES_DIR/$f"
    done
    printf 'proxmox_base_windows.sh %s\n' "$RUN_TAG" | pve_in sh -c "cat > $(q "$stage_dir/BASEBUILD.TAG")"
    pve genisoimage -quiet -J -r -V BASEBUILD -o "$gen_iso_path" "$stage_dir"
    pve chmod 600 "$gen_iso_path"
    pve rm -rf "$stage_dir"
else
    say "would write $gen_iso_path from $stage_dir: autounattend.xml (password elided), BASEBUILD.TAG, ${GUEST_FILES[*]}"
    answer_file '<random, never printed>' | sed 's/^/    /' >&2
fi
unset INSTALL_PASSWORD

VM_ARMED="$APPLY"
# The RTC in UTC (Proxmox's default for Windows is the node's local time):
# Windows runs in UTC here, so it boots with the right clock instead of
# stepping it at the first time sync.
run qm create "$VMID" --name "$NAME" --ostype "$OSTYPE" --localtime 0 --cores "$BUILD_CORES" --memory "$BUILD_MEMORY" \
    --agent enabled=1 --scsihw virtio-scsi-single --scsi0 "$PVE_STORAGE:${DISK%G},discard=on" \
    --ide2 "$ISO,media=cdrom" --ide0 "$VIRTIO_ISO,media=cdrom" --ide3 "$GEN_ISO,media=cdrom" \
    --net0 "virtio,bridge=$PVE_BUILD_BRIDGE,tag=$PVE_BUILD_VLAN" --boot 'order=scsi0;ide2' \
    --description "$RUN_TAG $NAME under construction by proxmox_base_windows.sh; not a template yet"
run qm start "$VMID"

if [ "$APPLY" -eq 1 ]; then
    # Setup (about 10-20 minutes) ends with one automatic logon, whose
    # first-logon script installs the agent.
    wait_agent 5400
    fl="$(printf 'Get-Content -LiteralPath C:\\basebuild\\firstlogon.done\n' | gexec 30 | exec_out | tr -d '\r\n')" || fl=""
    printf 'Get-Content -LiteralPath C:\\basebuild\\firstlogon.log\n' | gexec 30 | exec_out | sed 's/^/    /' >&2 || true
    [ "$fl" = ok ] || die "the first-logon script did not finish cleanly ('$fl')"

    run_step_ok prepare 2700

    if [ "$UPDATES" -eq 1 ]; then
        round=0 failures=0 rc=0
        while :; do
            round=$((round + 1))
            [ "$round" -le "$MAX_UPDATE_ROUNDS" ] || die "Windows Update still had updates after $MAX_UPDATE_ROUNDS rounds"
            say "== Windows Update round $round"
            rc=0
            run_step windows_update 7200 || rc=$?
            case "$rc" in
                0) say "$(stamp) Windows Update: nothing left to install"; break ;;
                10) failures=0 ;;
                11) failures=0; reboot_guest ;;
                99) settle ;;
                *)
                    failures=$((failures + 1))
                    [ "$failures" -lt 2 ] || die "Windows Update failed in two rounds running"
                    say "Windows Update round $round failed; rebooting and trying again"
                    reboot_guest ;;
            esac
        done
    fi

    run_step_ok cleanup 5400
    # Servicing may finish at the next boot (or the one after); sysprep
    # refuses a pending reboot.
    reboots=0
    while :; do
        reboot_guest
        pending="$(gexec 30 <<'PS' | exec_out | tr -d '\r\n'
(Test-Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending') -or
(Test-Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired')
PS
)" || die "cannot read the pending-reboot state of VM $VMID"
        [ "$pending" = True ] || break
        reboots=$((reboots + 1))
        [ "$reboots" -lt 3 ] || die "VM $VMID still has a reboot pending after three reboots"
        say "$(stamp) a reboot is still pending; rebooting again"
    done
    run_step_ok finalize 1800

    say "$(stamp) sysprep /generalize /oobe /shutdown /mode:vm"
    gexec 60 <<'PS' | exec_ok || die "could not start sysprep in VM $VMID"
$ErrorActionPreference = 'Stop'
Get-ScheduledTask -TaskName 'basebuild-*' | Unregister-ScheduledTask -Confirm:$false
Remove-Item -Recurse -Force -LiteralPath 'C:\basebuild'
# Without this every clone boots with the template's cached lease (dnsmasq,
# not authoritative, ignores a request for another client's address, and
# Windows keeps an unexpired lease when its gateway answers): all clones on
# one VLAN would share one address. Released, a clone asks with its own MAC.
& ipconfig.exe /release | Out-Null
Start-Process -FilePath 'C:\Windows\System32\Sysprep\sysprep.exe' -ArgumentList @(
    '/generalize', '/oobe', '/shutdown', '/mode:vm', '/quiet',
    '/unattend:C:\Windows\System32\Sysprep\base-unattend.xml')
PS
    # Sysprep that fails exits and leaves the VM running; one that succeeds
    # shuts it down. Six reads in a row (about two minutes) with the agent
    # answering and no sysprep.exe left mean it failed.
    t0=$SECONDS gone=0
    until [ "$(pve qm status "$VMID")" = "status: stopped" ]; do
        sp="$(printf '@(Get-Process -Name sysprep -ErrorAction SilentlyContinue).Count\n' | gexec 30 2>/dev/null \
              | exec_out 2>/dev/null | tr -d '\r\n')" || sp=""
        if [ "$sp" = 0 ]; then gone=$((gone + 1)); else gone=0; fi
        if [ "$gone" -ge 6 ] || [ $((SECONDS - t0)) -ge 2700 ]; then
            printf 'Get-Content -LiteralPath C:\\Windows\\System32\\Sysprep\\Panther\\setuperr.log -ErrorAction SilentlyContinue\n' \
                | gexec 60 | exec_out | sed 's/^/    /' >&2 || true
            die "sysprep in VM $VMID ended without shutting the VM down (setuperr.log above)"
        fi
        sleep 15
    done
    say "$(stamp) sysprep shut the VM down ($((SECONDS - t0)) s)"
else
    say "would wait for the guest agent (installed by the first automatic logon), then run as SYSTEM"
    say "  through the agent: step prepare; Windows Update rounds (reboot when asked); step cleanup;"
    say "  reboot; step finalize; sysprep /generalize /oobe /shutdown /mode:vm; wait for 'stopped'."
fi

# The ISOs go: a clone needs none of them.
run qm set "$VMID" --delete ide0,ide2,ide3
run qm set "$VMID" --memory "$TEMPLATE_MEMORY" --cores "$TEMPLATE_CORES" --boot order=scsi0
if [ "$APPLY" -eq 1 ]; then
    if pve qm config "$VMID" | grep -E '^(ide[0-9]|sata[0-9]|unused[0-9]*):'; then
        die "VM $VMID still has a CD drive or an unused volume (above)"
    fi
fi
run qm template "$VMID"
# A template is finished: from here a failure is reported, never destroyed.
VM_ARMED=0
run qm set "$VMID" --description "$NAME: Windows Server $YEAR Standard Evaluation (Desktop Experience) from $(basename "$iso_path") sha256 $iso_sha, virtio-win $(basename "$virtio_path") sha256 $virtio_sha, $([ "$UPDATES" -eq 1 ] && echo 'Windows Update applied' || echo 'NO Windows Update'), built $(date -u +%Y-%m-%d) by scripts/image_build/proxmox_base_windows.sh. Sysprepped (generalize, oobe, mode:vm). Administrator only, random unrecorded password. OpenSSH Server, key login only, no keys; sshd starts after first-boot setup. QEMU guest agent. Evaluation licence." \
    || die "template $VMID is finished, but setting its description failed; it still reads 'under construction' with $RUN_TAG: set it by hand (qm set $VMID --description ...)"
if [ "$APPLY" -eq 1 ]; then
    remove_run_file || exit 1
else
    say "would run: rm -f $gen_iso_path"
fi

say ""
if [ "$APPLY" -ne 1 ]; then
    say "Dry run only. Re-run with --apply to create template $VMID."
    exit 0
fi
say "Template $VMID '$NAME' is ready on $PVE_NODE ($(( (SECONDS - START) / 60 )) min). Next:"
say "  1. Prove it: full-clone it to a test VMID in the block, boot it, check the contract, destroy the clone."
say "  2. Replicate: scripts/sync_template.sh $PVE_HOST $VMID <replica host> <replica storage> $((VMID + REPLICA_OFFSET))"
printf '%s\n' "$VMID"
