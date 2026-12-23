#!/usr/bin/env bash
# Open a copy of a saved image for its proof, after reporting what the image
# should not have carried.
#
# Usage: proof_open_linux.sh <build_key> <yes|no> <proof_pubkey>
#        (build_key: the base64 field of the build's own public key; yes|no is
#        keep_ssh; proof_pubkey: a whole authorized_keys line)
#
# Runs as root in the copy, started by the platform (a guest agent, first-boot
# user data), before anyone can log in. The findings are complete before the
# first change, so nothing done here is reported. Access is opened whatever
# was found: the builder then reads the finding instead of waiting for an SSH
# that never answers. Exit 0 means access was opened.
#
# The result is /run/image-proof/result, root's only: "ok" or "failed" on the
# first line, then one finding per line.
#
# An image that keeps SSH (yes) must start sshd by itself, so only the key is
# added there: starting sshd here would hide an image whose sshd is broken.
# Every path is prefixed with ${SEAL_ROOT:-} so tests can run against a temp tree.
set -euo pipefail

build_key="${1:-}"
keep_ssh="${2:-}"
pubkey="${3:-}"
case "$keep_ssh" in
  yes|no) ;;
  *) echo "proof_open_linux.sh: keep_ssh must be 'yes' or 'no' (got '${keep_ssh}')" >&2; exit 2 ;;
esac
if [ -z "$build_key" ] || [ -z "$pubkey" ]; then
  echo "proof_open_linux.sh: the build's key and the proof's public key are required" >&2
  exit 2
fi

R="${SEAL_ROOT:-}"
shopt -s nullglob
umask 077

# The units seal_linux.sh turns off, told apart the same way: Debian and
# Ubuntu ship ssh.service, the RHEL family sshd.service.
ssh_name=sshd
for dir in "$R/usr/lib/systemd/system" "$R/lib/systemd/system"; do
  if [ -e "$dir/ssh.service" ]; then
    ssh_name=ssh
  fi
done

# --- findings, before any change ---------------------------------------------

findings=()
if [ -e "$R/tmp/image-build" ]; then
  findings+=("build payload present")
fi
for keys in "$R"/root/.ssh/authorized_keys "$R"/home/*/.ssh/authorized_keys; do
  if [ -f "$keys" ] && grep -qF -- "$build_key" "$keys"; then
    findings+=("build key present")
    break
  fi
done
if [ -e "$R/etc/lab-playground/deployment.json" ] || [ -L "$R/etc/lab-playground/deployment.json" ]; then
  findings+=("deployment values present")
fi
if [ "$keep_ssh" = no ]; then
  # Enabled counts as well as active: this can run before the units start.
  for unit in "$ssh_name.service" "$ssh_name.socket"; do
    if systemctl is-active --quiet "$unit" || systemctl is-enabled --quiet "$unit"; then
      findings+=("ssh is on")
      break
    fi
  done
fi

mkdir -p "$R/run/image-proof"
if [ "${#findings[@]}" -eq 0 ]; then
  echo ok > "$R/run/image-proof/result"
else
  printf '%s\n' failed "${findings[@]}" > "$R/run/image-proof/result"
fi

# --- access for the proof's key ------------------------------------------------

keys="$R/home/builder/.ssh/authorized_keys"
mkdir -p "$R/home/builder/.ssh"
if [ -s "$keys" ]; then
  # What is there may not end in a newline.
  echo >> "$keys"
fi
printf '%s\n' "$pubkey" >> "$keys"
chown -R builder: "$R/home/builder/.ssh"
chmod 700 "$R/home/builder/.ssh"
chmod 600 "$keys"

if [ "$keep_ssh" = no ]; then
  systemctl unmask "$ssh_name.service" "$ssh_name.socket"
  rm -f "$R/etc/ssh/sshd_not_to_be_run"
  systemctl start "$ssh_name.service"
fi
