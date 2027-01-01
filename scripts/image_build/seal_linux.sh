#!/usr/bin/env bash
# Seal a Linux build VM just before its image is saved.
#
# Usage: seal_linux.sh <yes|no> [lab-values]      (keep_ssh, then LAB_VALUES=yes)
#
# Removes the uploaded payload, empties the build key, and strips the identity
# the image would otherwise share with the build VM. Also removes the timer that
# ends an AWS build VM (guest/aws-max-run.sh). Fails (exit 1) if any payload file
# or any part of that timer is still present, so the build stops before the image
# is saved.
# Always removes a per-deployment values file and fails if one survives; with
# lab-values it also fails unless the values receiver is installed as
# guest/lab-values requires.
# Every path is prefixed with ${SEAL_ROOT:-} so tests can run against a temp tree.
set -euo pipefail

keep_ssh="${1:-}"
case "$keep_ssh" in
  yes|no) ;;
  *) echo "seal_linux.sh: keep_ssh must be 'yes' or 'no' (got '${keep_ssh}')" >&2; exit 2 ;;
esac
lab_values="${2:-}"
case "$lab_values" in
  ''|lab-values) ;;
  *) echo "seal_linux.sh: the second argument may only be 'lab-values' (got '${lab_values}')" >&2; exit 2 ;;
esac

R="${SEAL_ROOT:-}"
shopt -s nullglob

# Which OpenSSH the image has, from the unit file its package ships: Debian
# and Ubuntu ship ssh.service (plus ssh.socket since 22.10), the RHEL family
# (Rocky) ships sshd.service (plus sshd.socket). Decided before anything is
# changed, so an image with neither stops the seal untouched.
unit_file() {
  [ -e "$R/usr/lib/systemd/system/$1" ] || [ -e "$R/lib/systemd/system/$1" ]
}
if unit_file ssh.service; then
  ssh_family=debian
elif unit_file sshd.service; then
  ssh_family=rhel
else
  echo "seal_linux.sh: neither ssh.service nor sshd.service is installed; cannot tell how host SSH is turned off" >&2
  exit 1
fi

# Disable and mask one systemd unit. A unit that does not exist (ssh.socket on
# a base older than Ubuntu 22.10, sshd.socket on an older RHEL) is skipped;
# any other failure fails the seal.
ssh_unit_off() {
  local unit="$1" err
  if ! err="$(systemctl disable "$unit" 2>&1)"; then
    case "$err" in
      *"does not exist"*)
        echo "seal_linux.sh: $unit does not exist; skipped" >&2
        return 0 ;;
      *)
        echo "seal_linux.sh: systemctl disable $unit failed: $err" >&2
        return 1 ;;
    esac
  fi
  systemctl mask "$unit"
}

# 1. The payload: setup, verify (solve steps), tarballs.
rm -rf "$R/tmp/image-build"

# 2. The build key, and the account's password. Locked even on a base
#    (keep_ssh=yes): with UsePAM (Ubuntu's and Rocky's default) sshd still admits a
#    public key to a password-locked account, so the next build logs in.
if [ -f "$R/home/builder/.ssh/authorized_keys" ]; then
  truncate -s 0 "$R/home/builder/.ssh/authorized_keys"
fi
passwd -l builder

# 3. Host SSH ships off (this session survives until the VM is stopped).
#    Since Ubuntu 22.10 ssh.socket owns port 22 and starts ssh.service on
#    demand, so both units are disabled and masked; both Debian/Ubuntu units
#    also refuse to start while sshd_not_to_be_run exists. On the RHEL family
#    the units are sshd.service and sshd.socket, which honour no such file.
if [ "$keep_ssh" = no ]; then
  if [ "$ssh_family" = debian ]; then
    ssh_unit_off ssh.service
    ssh_unit_off ssh.socket
    touch "$R/etc/ssh/sshd_not_to_be_run"
  else
    ssh_unit_off sshd.service
    ssh_unit_off sshd.socket
  fi
fi

# 4. cloud-init state, so the clone runs first-boot again.
if command -v cloud-init >/dev/null 2>&1; then
  cloud-init clean --logs
fi

# 5. Machine identity. systemd fills an empty /etc/machine-id from D-Bus's
#    copy when that is a file of its own, which would give every clone the
#    build VM's ID; the usual symlink to /etc/machine-id stays.
truncate -s 0 "$R/etc/machine-id"
if [ -e "$R/var/lib/dbus/machine-id" ] && [ ! -L "$R/var/lib/dbus/machine-id" ]; then
  rm -f "$R/var/lib/dbus/machine-id"
fi

# 6. Host keys. On Debian/Ubuntu, plus a drop-in that regenerates them at
#    boot on a base without cloud-init: ssh.service's own
#    `ExecStartPre=/usr/sbin/sshd -t` fails with no host keys, and a
#    drop-in's ExecStartPre= lines run after the unit's, so the list is reset
#    and the check re-added after ssh-keygen. On the RHEL family
#    sshd.service already wants sshd-keygen.target, which makes them.
rm -f "$R"/etc/ssh/ssh_host_*
if [ "$ssh_family" = debian ]; then
  mkdir -p "$R/etc/systemd/system/ssh.service.d"
  printf '[Service]\nExecStartPre=\nExecStartPre=/usr/bin/ssh-keygen -A\nExecStartPre=/usr/sbin/sshd -t\n' \
    > "$R/etc/systemd/system/ssh.service.d/10-regen-hostkeys.conf"
fi

# 7. Shell history.
for f in "$R"/root/.bash_history "$R"/home/*/.bash_history; do
  truncate -s 0 "$f"
done

# 8. Per-deployment values (guest/lab-values). A values file belongs to one
#    deployment and never ships in an image, nor does a temporary one; this
#    runs whether or not the recipe set LAB_VALUES. Nothing is removed
#    through a path someone else could redirect: /, /etc and the values
#    directory must be real directories (not symlinks) that only root can
#    change, checked in that order before anything below them is touched,
#    and no removal recurses.
#    With lab-values (LAB_VALUES=yes) the installation must also be one the
#    receiver accepts. This seal checks every path itself, from / down,
#    before it runs anything from the image; only then does it run the
#    receiver's own check. A bad installation stops this build instead of
#    every deployment of the image.
export LC_ALL=C
values_dir="$R/etc/lab-playground"

# Owner, octal mode and type of a path itself (a symlink is not followed).
path_info() {
  stat -c '%u:%a:%F' -- "$1"
}

# Exit 1 unless $1 is a real directory, root's, that group and others
# cannot write. $2 says what the check guards.
require_root_dir() {
  local info mode
  info="$(path_info "$1")" || info=""
  mode="${info#*:}"
  mode="${mode%%:*}"
  if [ "${info%%:*}" != 0 ] || [ "${info##*:}" != directory ] || (( (8#${mode:-0} & 8#022) != 0 )); then
    echo "seal_linux.sh: $1 is not a directory only root can change (${info:-missing}); $2" >&2
    exit 1
  fi
}

if [ -e "$values_dir" ] || [ -L "$values_dir" ]; then
  for d in "${R:-/}" "$R/etc" "$values_dir"; do
    require_root_dir "$d" "nothing is removed through it"
  done
  for f in "$values_dir/deployment.json" "$values_dir"/.deployment.json.*; do
    # rm without -r: a symlink goes, its target stays; a directory stays and
    # is reported below.
    if [ -L "$f" ] || [ -f "$f" ]; then
      rm -f -- "$f"
    fi
  done
  leftover=""
  for f in "$values_dir/deployment.json" "$values_dir"/.deployment.json.*; do
    if [ -e "$f" ] || [ -L "$f" ]; then
      leftover="$leftover $f"
    fi
  done
  if [ -n "$leftover" ]; then
    echo "seal_linux.sh: a per-deployment values file survives:$leftover" >&2
    exit 1
  fi
fi

if [ "$lab_values" = lab-values ]; then
  receiver="$R/usr/local/sbin/lab-values"
  for d in "${R:-/}" "$R/usr" "$R/usr/local" "$R/usr/local/sbin" "$R/etc"; do
    require_root_dir "$d" "lab-values: the receiver is not run"
  done
  info="$(path_info "$receiver")" || info=""
  if [ "$info" != "0:755:regular file" ]; then
    echo "seal_linux.sh: lab-values: $receiver must be a regular file, owned by root, mode 0755 (${info:-missing}); it is not run" >&2
    exit 1
  fi
  info="$(path_info "$values_dir")" || info=""
  if [ "$info" != "0:700:directory" ]; then
    echo "seal_linux.sh: lab-values: $values_dir must be a directory, owned by root, mode 0700 (${info:-missing})" >&2
    exit 1
  fi
  hook="$values_dir/on-values"
  if [ -e "$hook" ] || [ -L "$hook" ]; then
    info="$(path_info "$hook")" || info=""
    mode="${info#*:}"
    mode="${mode%%:*}"
    # Root runs a hook with any execute bit; without one every delivery fails.
    if [ "${info%%:*}" != 0 ] || [[ "${info##*:}" != "regular file" && "${info##*:}" != "regular empty file" ]] \
        || (( (8#${mode:-0} & 8#022) != 0 || (8#${mode:-0} & 8#111) == 0 )); then
      echo "seal_linux.sh: lab-values: $hook must be a regular file, owned by root, executable, not writable by group or others (${info:-missing})" >&2
      exit 1
    fi
  fi
  rc=0
  LAB_VALUES_ROOT="$R" "$receiver" check || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "seal_linux.sh: lab-values: '$receiver check' refused the installation (exit $rc)" >&2
    exit 1
  fi
fi

# 9. The timer that ends an AWS build VM, which no VM made from the image may
#    have. Late, so that it covers the seal. From here until the VM has restarted
#    for the save, only the builder or a reap deletes the VM.
max_run=image-build-max-run
if [ -e "$R/etc/systemd/system/$max_run.timer" ]; then
  systemctl disable --now "$max_run.timer"
fi
max_run_paths=("$R/etc/systemd/system/$max_run.timer" "$R/etc/systemd/system/$max_run.service"
               "$R/etc/systemd/system/timers.target.wants/$max_run.timer"
               "$R/usr/local/sbin/$max_run" "$R/var/lib/$max_run" "$R/run/$max_run")
rm -f -- "${max_run_paths[@]}"

# 10. Self-check: the payload and that timer must be gone.
for f in "${max_run_paths[@]}"; do
  if [ -e "$f" ] || [ -L "$f" ]; then
    echo "seal_linux.sh: $f still exists after removal; the build VM's shutdown timer must not be in the image" >&2
    exit 1
  fi
done
if [ -e "$R/tmp/image-build" ]; then
  echo "seal_linux.sh: /tmp/image-build still exists after removal" >&2
  exit 1
fi
leftover=""
for dir in "$R/tmp" "$R/root" "$R/home"; do
  [ -d "$dir" ] || continue
  leftover="$leftover$(find "$dir" \( -name images.tar -o -name verify.sh -o -name setup.sh \) 2>/dev/null)"
done
if [ -n "$leftover" ]; then
  echo "seal_linux.sh: payload files survive:" >&2
  echo "$leftover" >&2
  exit 1
fi
echo "sealed"
