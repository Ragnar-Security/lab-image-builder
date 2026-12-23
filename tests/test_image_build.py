"""The image builder uploads a payload (setup, verify, tarballs) into a build VM
and seals it before the image is saved. A sealed image must carry none of the
payload, no usable build key, and no identity shared with the build VM."""

import json
import os
import re
import shlex
import shutil
import signal
import struct
import subprocess
import tarfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
IMAGE_BUILD = ROOT / "scripts" / "image_build"
SEAL_LINUX = IMAGE_BUILD / "seal_linux.sh"

LOG_CALL = 'printf "%s %s\\n" "$(basename "$0")" "$*" >> "$CALL_LOG"\n'


# systemctl <verb> <unit>: logged. A unit in FAKE_SYSTEMCTL_MISSING does not
# exist (disable fails as systemd 255 does); one in FAKE_SYSTEMCTL_FAIL fails
# for another reason.
FAKE_SYSTEMCTL = LOG_CALL + (
    'case " ${FAKE_SYSTEMCTL_MISSING:-} " in *" $2 "*)\n'
    '  [ "$1" = disable ] && { echo "Failed to disable unit: Unit file $2 does not exist." >&2; exit 1; } ;;\n'
    'esac\n'
    'case " ${FAKE_SYSTEMCTL_FAIL:-} " in *" $2 "*)\n'
    '  echo "Failed to $1 unit: Access denied" >&2; exit 1 ;;\n'
    'esac\n'
)


def _tool(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


def _seal_env(tmp_path: Path, family: str = "debian") -> dict:
    """A temp root laid out like a freshly built VM, plus logging fakes for the
    commands that act on the live system. `family` picks the OpenSSH unit the
    distribution ships: ssh.service (Debian/Ubuntu) or sshd.service (RHEL)."""
    root = tmp_path / "root"
    for rel in ("tmp/image-build/sub", "home/builder/.ssh", "home/other", "root", "etc/ssh",
                "usr/lib/systemd/system"):
        (root / rel).mkdir(parents=True)
    unit = {"debian": "ssh.service", "rhel": "sshd.service"}[family]
    (root / "usr/lib/systemd/system" / unit).write_text("[Service]\n")
    (root / "tmp/image-build/images.tar").write_text("tarball")
    (root / "tmp/image-build/sub/verify.sh").write_text("solve steps")
    (root / "home/builder/.ssh/authorized_keys").write_text("ssh-ed25519 AAAA build-key\n")
    (root / "etc/machine-id").write_text("0123456789abcdef0123456789abcdef\n")
    (root / "etc/ssh/ssh_host_ed25519_key").write_text("private")
    (root / "etc/ssh/ssh_host_ed25519_key.pub").write_text("public")
    (root / "etc/ssh/sshd_config").write_text("keep me")
    (root / "root/.bash_history").write_text("secret command\n")
    (root / "home/other/.bash_history").write_text("another secret\n")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("passwd", "cloud-init"):
        _tool(bin_dir, name, LOG_CALL)
    _tool(bin_dir, "systemctl", FAKE_SYSTEMCTL)
    env = dict(os.environ)
    env.update(
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        CALL_LOG=str(tmp_path / "calls.log"),
        SEAL_ROOT=str(root),
    )
    return env


def _seal(tmp_path: Path, env: dict, keep_ssh: str):
    return subprocess.run(
        ["bash", str(SEAL_LINUX), keep_ssh] if keep_ssh is not None else ["bash", str(SEAL_LINUX)],
        env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
    )


def _calls(tmp_path: Path) -> str:
    log = tmp_path / "calls.log"
    return log.read_text() if log.exists() else ""


# --- seal_linux.sh ----------------------------------------------------------

def test_seal_linux_removes_payload_and_key(tmp_path):
    env = _seal_env(tmp_path)
    root = Path(env["SEAL_ROOT"])
    result = _seal(tmp_path, env, "no")
    assert result.returncode == 0, result.stderr
    assert not (root / "tmp/image-build").exists()
    assert (root / "home/builder/.ssh/authorized_keys").read_text() == ""
    assert (root / "etc/machine-id").read_text() == ""
    assert not list((root / "etc/ssh").glob("ssh_host_*"))
    assert (root / "etc/ssh/sshd_config").read_text() == "keep me"
    assert (root / "root/.bash_history").read_text() == ""
    assert (root / "home/other/.bash_history").read_text() == ""
    calls = _calls(tmp_path)
    assert "passwd -l builder" in calls
    assert "cloud-init clean --logs" in calls


def test_seal_linux_removes_a_standalone_dbus_machine_id(tmp_path):
    # systemd fills an empty /etc/machine-id from this file.
    env = _seal_env(tmp_path / "file")
    dbus = Path(env["SEAL_ROOT"]) / "var/lib/dbus/machine-id"
    dbus.parent.mkdir(parents=True)
    dbus.write_text("0123456789abcdef0123456789abcdef\n")
    result = _seal(tmp_path / "file", env, "no")
    assert result.returncode == 0, result.stderr
    assert not dbus.exists()

    # The usual symlink stays, and what it names is only emptied.
    env = _seal_env(tmp_path / "link")
    root = Path(env["SEAL_ROOT"])
    dbus = root / "var/lib/dbus/machine-id"
    dbus.parent.mkdir(parents=True)
    dbus.symlink_to("../../../etc/machine-id")
    result = _seal(tmp_path / "link", env, "no")
    assert result.returncode == 0, result.stderr
    assert dbus.is_symlink() and dbus.read_text() == ""
    assert (root / "etc/machine-id").is_file()


def test_seal_linux_ssh_off_includes_socket(tmp_path):
    # Ubuntu >= 22.10: ssh.socket owns port 22, so disabling ssh.service alone
    # leaves sshd reachable. Both units are disabled and masked, and the
    # marker both Debian/Ubuntu units honour is written.
    env = _seal_env(tmp_path)
    root = Path(env["SEAL_ROOT"])
    result = _seal(tmp_path, env, "no")
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path).splitlines()
    for unit in ("ssh.service", "ssh.socket"):
        assert f"systemctl disable {unit}" in calls, calls
        assert f"systemctl mask {unit}" in calls, calls
    assert (root / "etc/ssh/sshd_not_to_be_run").is_file()
    # The RHEL unit names are not touched on Debian/Ubuntu.
    assert not [c for c in calls if " sshd." in c], calls


def test_seal_linux_ssh_off_tolerates_missing_unit_only(tmp_path):
    # A base without ssh.socket (pre-22.10) still seals.
    env = _seal_env(tmp_path)
    root = Path(env["SEAL_ROOT"])
    env["FAKE_SYSTEMCTL_MISSING"] = "ssh.socket"
    result = _seal(tmp_path, env, "no")
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path).splitlines()
    assert "systemctl mask ssh.service" in calls, calls
    assert "systemctl mask ssh.socket" not in calls, calls
    assert (root / "etc/ssh/sshd_not_to_be_run").is_file()
    # Any other failure fails the seal, so the image is not saved.
    for unit in ("ssh.socket", "ssh.service"):
        env = _seal_env(tmp_path / unit)
        env["FAKE_SYSTEMCTL_FAIL"] = unit
        result = _seal(tmp_path / unit, env, "no")
        assert result.returncode != 0, unit
        assert unit in result.stderr, (unit, result.stderr)


def test_seal_linux_keep_ssh(tmp_path):
    env = _seal_env(tmp_path)
    root = Path(env["SEAL_ROOT"])
    result = _seal(tmp_path, env, "yes")
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path)
    assert "systemctl" not in calls
    assert not (root / "etc/ssh/sshd_not_to_be_run").exists()
    # The account is locked either way: key login still works under UsePAM.
    assert "passwd -l builder" in calls
    assert (root / "home/builder/.ssh/authorized_keys").read_text() == ""
    assert not (root / "tmp/image-build").exists()
    assert (root / "etc/machine-id").read_text() == ""
    assert not list((root / "etc/ssh").glob("ssh_host_*"))
    # A KEEP_SSH=yes image is cloned with sshd on: each clone makes its own
    # host keys when ssh.service starts (measured on two clones of one
    # Proxmox template: different keys, written after first boot).
    assert (root / "etc/systemd/system/ssh.service.d/10-regen-hostkeys.conf").is_file()


def test_seal_linux_installs_hostkey_regen_dropin(tmp_path):
    env = _seal_env(tmp_path)
    root = Path(env["SEAL_ROOT"])
    result = _seal(tmp_path, env, "no")
    assert result.returncode == 0, result.stderr
    dropin = root / "etc/systemd/system/ssh.service.d/10-regen-hostkeys.conf"
    assert dropin.is_file()
    # The unit's own `ExecStartPre=/usr/sbin/sshd -t` fails without host keys,
    # so the list is reset and the keys are made before sshd checks them.
    assert dropin.read_text().splitlines() == [
        "[Service]",
        "ExecStartPre=",
        "ExecStartPre=/usr/bin/ssh-keygen -A",
        "ExecStartPre=/usr/sbin/sshd -t",
    ]


# --- seal_linux.sh on the RHEL family (Rocky): sshd.service, sshd-keygen ----

def test_seal_linux_ssh_off_rhel_units(tmp_path):
    # RHEL's OpenSSH units are sshd.service and sshd.socket (also shipped,
    # disabled). Neither honours sshd_not_to_be_run, so only disable+mask
    # turns host SSH off there.
    env = _seal_env(tmp_path, "rhel")
    env["FAKE_SYSTEMCTL_MISSING"] = "ssh.service ssh.socket"
    root = Path(env["SEAL_ROOT"])
    result = _seal(tmp_path, env, "no")
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path).splitlines()
    for unit in ("sshd.service", "sshd.socket"):
        assert f"systemctl disable {unit}" in calls, calls
        assert f"systemctl mask {unit}" in calls, calls
    assert not [c for c in calls if " ssh." in c], calls
    assert not (root / "etc/ssh/sshd_not_to_be_run").exists()
    assert not list((root / "etc/ssh").glob("ssh_host_*"))


def test_seal_linux_rhel_needs_no_hostkey_dropin(tmp_path):
    # sshd.service Wants sshd-keygen.target, whose sshd-keygen@ units make
    # any missing host key before sshd starts; an ssh.service drop-in there
    # would be a drop-in for a unit that does not exist.
    for keep in ("no", "yes"):
        env = _seal_env(tmp_path / keep, "rhel")
        root = Path(env["SEAL_ROOT"])
        result = _seal(tmp_path / keep, env, keep)
        assert result.returncode == 0, result.stderr
        assert not (root / "etc/systemd/system/ssh.service.d").exists(), keep
        assert not (root / "etc/systemd/system/sshd.service.d").exists(), keep
    assert "systemctl" not in _calls(tmp_path / "yes")


def test_seal_linux_rhel_tolerates_missing_socket_only(tmp_path):
    env = _seal_env(tmp_path, "rhel")
    env["FAKE_SYSTEMCTL_MISSING"] = "sshd.socket"
    result = _seal(tmp_path, env, "no")
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path).splitlines()
    assert "systemctl mask sshd.service" in calls, calls
    assert "systemctl mask sshd.socket" not in calls, calls
    for unit in ("sshd.socket", "sshd.service"):
        env = _seal_env(tmp_path / unit, "rhel")
        env["FAKE_SYSTEMCTL_FAIL"] = unit
        result = _seal(tmp_path / unit, env, "no")
        assert result.returncode != 0, unit
        assert unit in result.stderr, (unit, result.stderr)


def test_seal_linux_refuses_an_image_without_openssh_units(tmp_path):
    # Neither ssh.service nor sshd.service: the seal cannot say what turns
    # host SSH off, so it stops before it changes anything.
    env = _seal_env(tmp_path)
    root = Path(env["SEAL_ROOT"])
    (root / "usr/lib/systemd/system/ssh.service").unlink()
    for keep in ("no", "yes"):
        result = _seal(tmp_path, env, keep)
        assert result.returncode == 1, (keep, result.stderr)
        assert "ssh.service" in result.stderr and "sshd.service" in result.stderr, result.stderr
    assert (root / "tmp/image-build").exists()
    assert _calls(tmp_path) == ""


def test_seal_linux_fails_if_payload_survives(tmp_path):
    env = _seal_env(tmp_path)
    _tool(Path(env["PATH"].split(":")[0]), "rm", "exit 0\n")
    result = _seal(tmp_path, env, "no")
    assert result.returncode == 1
    assert "image-build" in result.stderr


def test_seal_linux_fails_if_stray_payload_file_survives(tmp_path):
    env = _seal_env(tmp_path)
    root = Path(env["SEAL_ROOT"])
    (root / "home/other/setup.sh").write_text("stray")
    result = _seal(tmp_path, env, "no")
    assert result.returncode == 1
    assert "setup.sh" in result.stderr


def test_seal_linux_rejects_bad_keep_ssh(tmp_path):
    env = _seal_env(tmp_path)
    root = Path(env["SEAL_ROOT"])
    for value in ("maybe", "YES", "true", ""):
        result = _seal(tmp_path, env, value)
        assert result.returncode == 2, value
        assert "keep_ssh" in result.stderr
    result = _seal(tmp_path, env, None)
    assert result.returncode == 2
    # Nothing was touched.
    assert (root / "tmp/image-build").exists()
    assert _calls(tmp_path) == ""


# --- build_image.sh ---------------------------------------------------------

BUILD = IMAGE_BUILD / "build_image.sh"
FAKE_BACKENDS = ROOT / "tests" / "fixtures" / "image_build" / "backends"
KEY_MATERIAL = "FAKE-PRIVATE-KEY-MATERIAL"
FULL_SHA = "abc1234def5678901234567890abcdef12345678"

BASE_RECIPE = {
    "IMAGE_PREFIX": "example-lab-linux",
    "OS_FAMILY": "linux",
    "PAYLOAD_DIR": "payload",
    "SETUP": "setup.sh",
    "VERIFY": "verify.sh",
    "BASE_PROXMOX": "base-ubuntu-2404-*",
    "BASE_AWS": "self:base-ubuntu-2404-*",
    "BASE_GCP": "ubuntu-os-cloud/ubuntu-2404-lts-amd64",
    "BASE_FAKE": "fake-base-*",  # the recipe's BASE_<BACKEND>
    "DISK_GB": "20",
    "AWS_INSTANCE_TYPE": "t3.small",
    "GCP_MACHINE_TYPE": "e2-small",
    "PVE_MEMORY_MB": "2048",
    "PVE_CORES": "2",
}

# The build VM. Every remote command line is kept intact (NUL-separated) and,
# with the boot it ran in, in $CALL_LOG.timeline. A boot-ID read prints
# boot-<n>. A reboot command (or one matching FAKE_SSH_REBOOT_ON) makes the
# boot ID change, but only after FAKE_BOOT_FLIP_AFTER more reads (default 0):
# a VM still going down answers with its old boot.
# FAKE_SSH_FAIL_ON fails every matching call with FAKE_SSH_FAIL_RC, or only
# the first FAKE_SSH_FAIL_TIMES of them. FAKE_SSH_PROBES lists the exit codes
# of successive readiness probes (`exit 0`); its last code repeats. The first
# FAKE_BOOT_FAIL_TIMES boot-ID reads fail, as on a Windows VM that answers SSH
# before the read works. FAKE_BOOT_HANG makes every boot-ID read hang.
# FAKE_LAST_BOOT_TIME_DRIFT makes a LastBootUpTime read print a new value
# every time within one boot, as one did on a Windows domain controller build.
# A call matching FAKE_SSH_STDIN_ON copies its stdin to FAKE_SSH_STDIN_TO.
# In a copy of the saved image, the result file reads FAKE_PROOF_RESULT
# (default ok). Host keys name the run whose VM was started last (the fake
# backend records it), so every VM has its own, unless FAKE_SAME_HOST_KEYS is
# set.
FAKE_SSH = LOG_CALL + (
    'for a in "$@"; do last="$a"; done; printf "%s\\0" "$last" >> "$CALL_LOG.remote"\n'
    'case "$*" in *"${FAKE_SSH_STDIN_ON:-@none@}"*) cat > "$FAKE_SSH_STDIN_TO" ;; esac\n'
    'boot="$CALL_LOG.boot"; pending="$CALL_LOG.reboot-pending"\n'
    '[ -f "$boot" ] || echo 1 > "$boot"\n'
    'case "$last" in *boot_id*|*StartTime*|*LastBootUpTime*)\n'
    '  if [ -f "$pending" ]; then\n'
    '    n=$(cat "$pending")\n'
    '    if [ "$n" -le 0 ]; then echo $(( $(cat "$boot") + 1 )) > "$boot"; rm -f "$pending"\n'
    '    else echo $((n - 1)) > "$pending"; fi\n'
    '  fi ;;\n'
    'esac\n'
    'printf "boot-%s\\t%s\\n" "$(cat "$boot")" "$last" >> "$CALL_LOG.timeline"\n'
    'case "$last" in *"systemctl reboot"*|*Restart-Computer*|*"${FAKE_SSH_REBOOT_ON:-@none@}"*)\n'
    '  echo "${FAKE_BOOT_FLIP_AFTER:-0}" > "$pending" ;;\n'
    'esac\n'
    'case "$last" in *boot_id*|*StartTime*|*LastBootUpTime*)\n'
    '  [ -z "${FAKE_BOOT_HANG:-}" ] || PATH=/usr/bin:/bin exec sleep 30\n'
    '  c="$CALL_LOG.boot-fails"; n=$(cat "$c" 2>/dev/null || echo 0)\n'
    '  if [ "$n" -lt "${FAKE_BOOT_FAIL_TIMES:-0}" ]; then\n'
    '    echo $((n + 1)) > "$c"; echo "the boot-ID read failed" >&2; exit 1\n'
    '  fi\n'
    '  case "$last" in *LastBootUpTime*)\n'
    '    if [ -n "${FAKE_LAST_BOOT_TIME_DRIFT:-}" ]; then\n'
    '      c="$CALL_LOG.last-boot-drift"; n=$(( $(cat "$c" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$c"\n'
    '      echo "boot-$(cat "$boot").$n"; exit 0\n'
    '    fi ;;\n'
    '  esac\n'
    '  echo "boot-$(cat "$boot")"; exit 0 ;;\n'
    'esac\n'
    'if [ "$last" = "exit 0" ] && [ -n "${FAKE_SSH_PROBES:-}" ]; then\n'
    '  c="$CALL_LOG.probes"; n=$(cat "$c" 2>/dev/null || echo 0); echo $((n + 1)) > "$c"\n'
    '  i=0; for code in $FAKE_SSH_PROBES; do rc=$code; [ "$i" -eq "$n" ] && break; i=$((i + 1)); done\n'
    '  exit "$rc"\n'
    'fi\n'
    'case "$*" in *"${FAKE_SSH_FAIL_ON:-@none@}"*)\n'
    '  c="$CALL_LOG.ssh-fails"; n=$(cat "$c" 2>/dev/null || echo 0); echo $((n + 1)) > "$c"\n'
    '  [ -n "${FAKE_SSH_FAIL_TIMES:-}" ] && [ "$n" -ge "$FAKE_SSH_FAIL_TIMES" ] || exit "${FAKE_SSH_FAIL_RC:-1}" ;;\n'
    'esac\n'
    # The real sleep, not the harness's fast one: the build must be signalled
    # while this command still runs.
    'case "$*" in *"${FAKE_SSH_SLEEP_ON:-@none@}"*) PATH=/usr/bin:/bin exec sleep 30 ;; esac\n'
    # A command that ignores TERM (the sleep inherits the ignore through exec)
    # and has a child of its own that ignores it too; it records both PIDs.
    'case "$*" in *"${FAKE_SSH_STUBBORN_ON:-@none@}"*)\n'
    '  trap "" TERM; PATH=/usr/bin:/bin sleep 60 & echo $! > "$CALL_LOG.stubborn-child"\n'
    '  echo $$ > "$CALL_LOG.stubborn"; PATH=/usr/bin:/bin exec sleep 60 ;;\n'
    'esac\n'
    'case "$last" in\n'
    '  *image-proof*) printf "%s\\n" "${FAKE_PROOF_RESULT-ok}" ;;\n'
    '  *ssh_host_*) run=$(cat "$CALL_LOG.vm-run"); [ -z "${FAKE_SAME_HOST_KEYS:-}" ] || run=same\n'
    '    printf "ssh-%s AAAA%s root@%s\\n" rsa "$run" "$run" ed25519 "$run" "$run" ;;\n'
    'esac\n'
    "exit 0\n"
)
# Copies the uploaded file (second-to-last argument) into $SCP_SINK.
# FAKE_SCP_FAIL_ON / _RC / _TIMES work as FAKE_SSH_FAIL_ON does.
FAKE_SCP = LOG_CALL + (
    'case "$*" in *"${FAKE_SCP_FAIL_ON:-@none@}"*)\n'
    '  c="$CALL_LOG.scp-fails"; n=$(cat "$c" 2>/dev/null || echo 0); echo $((n + 1)) > "$c"\n'
    '  [ -n "${FAKE_SCP_FAIL_TIMES:-}" ] && [ "$n" -ge "$FAKE_SCP_FAIL_TIMES" ] || exit "${FAKE_SCP_FAIL_RC:-1}" ;;\n'
    'esac\n'
    'n=0; for a in "$@"; do n=$((n + 1)); [ "$n" -eq $(($# - 1)) ] && src="$a"; done\n'
    'mkdir -p "$SCP_SINK" && cp "$src" "$SCP_SINK/"\n'
)
# The core's poll sleeps (SSH readiness, upload retries, reboot waits), cut
# short so a build does not take minutes. Not logged; _fast_sleep logs them.
FAKE_SLEEP = "PATH=/usr/bin:/bin exec sleep 0.01\n"
FAKE_KEYGEN = LOG_CALL + (
    'while [ $# -gt 0 ]; do [ "$1" = -f ] && f="$2"; shift; done\n'
    f"printf '{KEY_MATERIAL}\\n' > \"$f\"\n"
    "printf 'ssh-ed25519 AAAAC3FAKEPUBLIC image-build\\n' > \"$f.pub\"\n"
)
FAKE_GIT = LOG_CALL + (
    '[ "$1" = -C ] && shift 2\n'
    'case "$*" in\n'
    '  "rev-parse --show-toplevel") echo "$FAKE_GIT_TOPLEVEL" ;;\n'
    '  "rev-parse --show-prefix") echo "$FAKE_GIT_PREFIX" ;;\n'
    f'  "rev-parse HEAD") echo {FULL_SHA} ;;\n'
    '  "status --porcelain"*) [ -n "${FAKE_GIT_STATUS:-}" ] && printf "%s\\n" "$FAKE_GIT_STATUS"; exit 0 ;;\n'
    '  *) echo "fake git: unexpected: $*" >&2; exit 1 ;;\n'
    "esac\n"
)
FAKE_CLOUD = LOG_CALL + (
    'case "$1" in\n'
    "  resolve) echo base-1234 ;;\n"
    '  leftovers) for id in ${FAKE_LEFTOVERS:-}; do echo "$id"; done ;;\n'
    # The tag a reaper re-reads: anything in FAKE_UNTAGGED is not a build VM.
    '  tag) case " ${FAKE_UNTAGGED:-} " in *" $2 "*) echo "owner=someone-else" ;;\n'
    '       *) echo "image-build=ib-202601010000-abcd" ;; esac ;;\n'
    "  fail) exit 1 ;;\n"
    "esac\n"
)


def _build_env(tmp_path: Path, os_family: str = "linux", drop=(), **overrides):
    """A course repo holding one recipe and its payload, the fake backend, and
    logging fakes for every command that reaches a build VM or a cloud."""
    repo = tmp_path / "course"
    lab = repo / "labs" / "demo"
    payload = lab / "payload"
    (payload / "packer").mkdir(parents=True)
    (payload / "packer" / "template.pkr.hcl").write_text("packer")
    (payload / "disk.iso").write_text("iso")
    recipe = dict(BASE_RECIPE)
    if os_family == "windows":
        recipe.update(OS_FAMILY="windows", SETUP="setup.ps1", VERIFY="verify.ps1",
                      IMAGE_PREFIX="example-lab-windows")
    recipe.update(overrides)
    for key in drop:
        recipe.pop(key)
    # The payload holds the OS's default scripts; an overridden SETUP/VERIFY
    # names a file that does not exist.
    ext = "ps1" if os_family == "windows" else "sh"
    for name in (f"setup.{ext}", f"verify.{ext}"):
        (payload / name).write_text("echo step\n")
    recipe_path = lab / "recipe.env"
    recipe_path.write_text("".join(f"{k}={shlex.quote(v)}\n" for k, v in recipe.items()))

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("ssh", FAKE_SSH), ("scp", FAKE_SCP), ("ssh-keygen", FAKE_KEYGEN),
                       ("git", FAKE_GIT), ("fake-cloud", FAKE_CLOUD), ("sleep", FAKE_SLEEP)):
        _tool(bin_dir, name, body)
    config = tmp_path / "config.env"
    config.write_text("FAKE_REGION='test-1'\n")
    (tmp_path / "tmp").mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("IMAGE_BUILD_", "FAKE_"))}
    env.update(
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        CALL_LOG=str(tmp_path / "calls.log"),
        IMAGE_BUILD_CONFIG=str(config),
        IMAGE_BUILD_BACKENDS_DIR=str(FAKE_BACKENDS),
        FAKE_GIT_TOPLEVEL=str(repo),
        FAKE_GIT_PREFIX="labs/demo/",
        TMPDIR=str(tmp_path / "tmp"),
        SCP_SINK=str(tmp_path / "sink"),
    )
    return env, recipe_path


def _build(env: dict, *args):
    return subprocess.run(
        ["bash", str(BUILD), *[str(a) for a in args]],
        env=env, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL,
    )


def _build_log(tmp_path: Path) -> Path:
    return tmp_path / "course" / "coursework" / "deploy" / "image-build" / "BUILD-LOG.tsv"


# Use the existing fake cloud for the core lifecycle. Backend-specific
# identity tests use the actual Proxmox and Azure backend scripts.
def _catalog_build(tmp_path: Path):
    env, recipe = _build_env(tmp_path, IMAGE_PREFIX="example-lab")
    backend_dir = tmp_path / "backends"
    backend_dir.mkdir()
    backend = backend_dir / "aws.sh"
    shutil.copyfile(FAKE_BACKENDS / "fake.sh", backend)
    env["IMAGE_BUILD_BACKENDS_DIR"] = str(backend_dir)
    pending = tmp_path / "catalog pending" / "catalog-pending"
    pending.mkdir(parents=True)
    return env, recipe, pending, backend


@pytest.mark.parametrize("invalid", ["missing", "file", "live", "live-alias", "no-python",
                                     "foreign-entry"])
def test_catalog_dir_validated_before_vm_start(tmp_path, invalid):
    env, recipe, pending, _ = _catalog_build(tmp_path)
    directory = pending
    if invalid == "foreign-entry":
        (pending / "example-lab.json").write_text('{"not": "an images entry"}\n')
    elif invalid == "missing":
        directory = pending / "missing"
    elif invalid == "file":
        directory = pending / "not-a-directory"
        directory.touch()
    elif invalid in ("live", "live-alias"):
        directory = tmp_path / "catalog" / "images.d"
        directory.mkdir(parents=True)
        if invalid == "live-alias":
            alias = pending / "alias"
            alias.symlink_to(directory, target_is_directory=True)
            directory = alias
    else:
        path = tmp_path / "no-python"
        path.mkdir()
        for command in ("bash", "cat", "dirname", "pgrep"):
            (path / command).symlink_to(shutil.which(command))
        env["PATH"] = str(path)

    result = _build(env, "--catalog-dir", directory, recipe, "aws")

    assert result.returncode == 2, result.stderr
    expected = {
        "missing": "existing directory",
        "file": "existing directory",
        "live": "live images.d",
        "live-alias": "live images.d",
        "no-python": "requires python3",
        "foreign-entry": "is not a pending image entry",
    }
    assert expected[invalid] in result.stderr
    assert "backend_start" not in _calls(tmp_path)


def test_entry_written_after_build_log_before_destroy(tmp_path):
    env, recipe, pending, backend = _catalog_build(tmp_path)
    env.update(EXPECTED_BUILD_LOG=str(_build_log(tmp_path)),
               EXPECTED_ENTRY=str(pending / "example-lab.json"))
    # Observe both files at the actual destroy boundary. The writer still
    # calls real Python and operates on a real pending directory.
    _append(backend, """
backend_destroy() {
  [ -n "$BUILD_VM_ID" ] || return 0
  test -s "$EXPECTED_BUILD_LOG"
  test -s "$EXPECTED_ENTRY"
  mutate fake-cloud destroy "$BUILD_VM_ID"
}
""")
    # Also observe the log at the actual writer boundary, not just at destroy.
    python = shlex.quote(shutil.which("python3"))
    _tool(tmp_path / "bin", "python3", f'''
case "$1" in
  */images_entry.py) [ "$2" = --check ] || test -s "$EXPECTED_BUILD_LOG" || exit 42 ;;
esac
exec {python} "$@"
''')

    result = _build(env, "--catalog-dir", pending, recipe, "aws")

    assert result.returncode == 0, result.stderr
    assert "fake-cloud destroy" in _calls(tmp_path)
    image_id = _build_log(tmp_path).read_text().splitlines()[-1].split("\t")[2]
    assert json.loads((pending / "example-lab.json").read_text()) == {
        "images": {"example-lab": {"aws": {"image_id": image_id}}},
    }


def test_post_save_write_failure_names_image_id_and_rerun_command(tmp_path):
    env, recipe, pending, _ = _catalog_build(tmp_path)
    entry = pending / "example-lab.json"
    foreign = '{"deployment_groups": []}'
    # A foreign file present at the start is refused before any VM starts, so
    # it appears only after the save, just before the write (once).
    marker = tmp_path / "foreign-written"
    python = shlex.quote(shutil.which("python3"))
    _tool(tmp_path / "bin", "python3", f'''
case "$1" in
  */images_entry.py)
    if [ "$2" != --check ] && [ ! -e {shlex.quote(str(marker))} ]; then
      : > {shlex.quote(str(marker))}
      printf '%s' {shlex.quote(foreign)} > {shlex.quote(str(entry))}
    fi ;;
esac
exec {python} "$@"
''')

    result = _build(env, "--catalog-dir", pending, recipe, "aws")

    assert result.returncode == 1, result.stderr
    assert entry.read_text() == foreign
    image_id = _build_log(tmp_path).read_text().splitlines()[-1].split("\t")[2]
    assert image_id.startswith("img-example-lab-") and image_id in result.stderr
    assert result.stdout == f"fake: {{image: {image_id}, disk_gb: 20}}\n"
    assert _calls(tmp_path).count("fake-cloud destroy ") == 1
    command = re.search(r"^.*[Rr]erun: (.+)$", result.stderr, re.MULTILINE)
    assert command, result.stderr
    entry.unlink()  # The operator moves the foreign file aside before retrying.
    subprocess.run(shlex.split(command.group(1)), env=env, check=True, timeout=5)
    assert json.loads(entry.read_text()) == {
        "images": {"example-lab": {"aws": {"image_id": image_id}}},
    }
    assert _calls(tmp_path).count("backend_save ") == 1


def test_dry_run_and_failed_build_write_nothing(tmp_path):
    env, recipe, pending, _ = _catalog_build(tmp_path)
    result = _build(env, "--dry-run", "--catalog-dir", pending, recipe, "aws")

    assert result.returncode == 0, result.stderr
    assert list(pending.iterdir()) == []
    prefix = f"DRY-RUN: pending catalog entry {pending / 'example-lab.json'}: "
    preview = [line[len(prefix):] for line in result.stderr.splitlines() if line.startswith(prefix)]
    assert len(preview) == 1, result.stderr
    snippet = re.fullmatch(r"fake: \{image: ([^,]+), disk_gb: 20\}\n", result.stdout)
    assert snippet, result.stdout
    assert json.loads(preview[0]) == {
        "images": {"example-lab": {"aws": {"image_id": snippet.group(1)}}},
    }

    result = _build({**env, "FAKE_FAIL": "backend_save"}, "--catalog-dir", pending, recipe, "aws")
    assert result.returncode == 1, result.stderr
    assert "failed during save image" in result.stderr.lower()
    assert list(pending.iterdir()) == []


def _events(calls: str, setup: str, verify: str, seal: str) -> list:
    """Reduce CALL_LOG to the build's steps: backend calls, the payload upload,
    and the remote setup/verify/seal commands."""
    steps = []
    for line in calls.splitlines():
        word = line.split(" ", 1)[0]
        if word in ("backend_check_config", "backend_resolve_base", "backend_start",
                    "backend_save", "backend_destroy"):
            steps.append(word[len("backend_"):])
        elif word == "scp" and "payload.tgz" in line:
            steps.append("upload")
        elif word == "ssh" and seal in line:
            steps.append("seal")
        elif word == "ssh" and setup in line:
            steps.append("setup")
        elif word == "ssh" and verify in line:
            steps.append("verify")
    return steps


def _remote_commands(calls: str, tool: str = "ssh") -> list:
    return [line for line in calls.splitlines() if line.startswith(tool + " ")]


def test_dry_run_runs_no_mutation(tmp_path):
    env, recipe = _build_env(tmp_path)
    result = _build(env, "--dry-run", recipe, "fake")
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path)
    assert _remote_commands(calls, "ssh") == []
    assert _remote_commands(calls, "scp") == []
    assert _remote_commands(calls, "fake-cloud") == []
    for printed in ("DRY-RUN: ssh ", "DRY-RUN: scp ", "DRY-RUN: tar ",
                    "DRY-RUN: fake-cloud start", "DRY-RUN: fake-cloud save",
                    "DRY-RUN: fake-cloud destroy", "DRY-RUN: fake-cloud resolve"):
        assert printed in result.stderr, printed
    # The same steps as a real build, in the same order.
    assert _events(calls, "setup.sh", "verify.sh", "seal_linux.sh") == [
        "check_config", "resolve_base", "start", "save", "destroy"]
    assert "sudo bash /tmp/image-build/seal_linux.sh no" in result.stderr
    # The boot-ID read and the reboot a setup exit 100 would trigger are shown.
    assert "DRY-RUN: ssh " in result.stderr and "cat /proc/sys/kernel/random/boot_id" in result.stderr
    assert "nohup sudo systemctl reboot" in result.stderr
    assert not _build_log(tmp_path).exists()
    assert result.stdout.rstrip("\n").splitlines()[-1].startswith("fake: {image: ")


# --- --check --------------------------------------------------------------------

def _files(root: Path) -> dict:
    """Every file under root and what it holds."""
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


@pytest.mark.parametrize("fake_check", ["ok", ""], ids=["checks", "backend-without-checks"])
def test_check_starts_nothing(tmp_path, fake_check):
    env, recipe = _build_env(tmp_path, PROOF="verify")
    logs = tmp_path / "logs"
    logs.mkdir()
    env.update(FAKE_CHECK=fake_check, IMAGE_BUILD_LOG_DIR=str(logs))
    before = _files(tmp_path / "course")
    result = _build(env, "--check", recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    calls = _calls(tmp_path)
    # The reads ran for real; nothing else reached a cloud, and no key was made.
    assert _remote_commands(calls, "fake-cloud") == ["fake-cloud resolve fake-base-*"] + (
        ["fake-cloud check"] if fake_check else [])
    assert {line.split(" ", 1)[0] for line in calls.splitlines()} <= {
        "git", "backend_check_config", "backend_resolve_base", "backend_check_recipe", "fake-cloud"}
    assert "DRY-RUN" not in result.stderr
    assert "nothing was started" in result.stderr
    # Nothing is left behind, on the build host or in the recipe's repo.
    assert list((tmp_path / "tmp").iterdir()) == [] and list(logs.iterdir()) == []
    assert _files(tmp_path / "course") == before


def test_check_reports_what_the_backend_finds(tmp_path):
    env, recipe = _build_env(tmp_path)
    env["FAKE_CHECK"] = "bad"
    result = _build(env, "--check", recipe, "fake")
    assert result.returncode == 1, result.stderr
    assert "the network is missing" in result.stderr and "the disk is too small" in result.stderr
    assert result.stdout == ""
    assert "backend_check_recipe base-1234\n" in _calls(tmp_path)
    assert "backend_start" not in _calls(tmp_path) and "backend_destroy" not in _calls(tmp_path)
    assert list((tmp_path / "tmp").iterdir()) == []


def test_check_refuses_what_a_build_refuses(tmp_path):
    # Bad input is still exit 2, and a proof the backend cannot run is bad input.
    env, recipe = _build_env(tmp_path / "recipe", SETUP="missing.sh")
    result = _build(env, "--check", recipe, "fake")
    assert result.returncode == 2 and "missing.sh does not exist" in result.stderr, result.stderr

    env, recipe = _build_env(tmp_path / "proof", PROOF="boot")
    backends = tmp_path / "backends"
    shutil.copytree(FAKE_BACKENDS, backends)
    _append(backends / "fake.sh", "unset -f backend_prove_start\n")
    env["IMAGE_BUILD_BACKENDS_DIR"] = str(backends)
    result = _build(env, "--check", recipe, "fake")
    assert result.returncode == 2 and "cannot prove an image" in result.stderr, result.stderr


@pytest.mark.parametrize("fault", [{"FAKE_CHECK": "bad"}, {"FAKE_CHECK": "ok", "FAKE_MIDFAIL": "backend_check_recipe"}],
                         ids=["problems", "failure-inside-the-check"])
def test_build_runs_the_same_checks_first(tmp_path, fault):
    env, recipe = _build_env(tmp_path / "bad")
    env.update(fault)
    result = _build(env, recipe, "fake")
    assert result.returncode == 1, result.stderr
    assert "FAILED during check recipe (exit 1); no image was recorded" in result.stderr
    calls = _calls(tmp_path / "bad")
    # Nothing was started, so nothing is destroyed.
    assert "backend_start" not in calls and "backend_destroy" not in calls

    env, recipe = _build_env(tmp_path / "ok")
    env["FAKE_CHECK"] = "ok"
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path / "ok")
    assert calls.index("backend_resolve_base") < calls.index("backend_check_recipe base-1234") \
        < calls.index("backend_start")

    # A dry run shows the reads of the check, and makes none.
    env, recipe = _build_env(tmp_path / "dry")
    env["FAKE_CHECK"] = "ok"
    result = _build(env, "--dry-run", recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert "DRY-RUN: fake-cloud check" in result.stderr
    assert _remote_commands(_calls(tmp_path / "dry"), "fake-cloud") == []


def test_check_reads_a_dirty_repo(tmp_path):
    # Real git, to prove that not even git's own files in the repo change:
    # `git status` rewrites the index when a file's times have changed.
    env, recipe = _build_env(tmp_path)
    (tmp_path / "bin" / "git").unlink()
    repo = tmp_path / "course"
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "recipe")
    os.utime(recipe.parent / "payload" / "verify.sh", (1, 1))
    (recipe.parent / "payload" / "setup.sh").write_text("changed\n")
    before = _files(repo)
    result = _build(env, "--check", recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert re.search(r"WARNING: .*is dirty; a build refuses it", result.stderr), result.stderr
    assert _files(repo) == before
    # The build itself still refuses.
    assert _build(env, recipe, "fake").returncode == 2


def test_check_goes_with_no_other_mode(tmp_path):
    env, recipe = _build_env(tmp_path)
    for args in (("--check", "--dry-run", recipe, "fake"), ("--check", "--reap", "fake"),
                 ("--reap", "fake", "--check"), ("--check", recipe), ("--check",)):
        result = _build(env, *args)
        assert result.returncode == 2, (args, result.stderr)
        assert "Usage:" in result.stderr and "unknown option" not in result.stderr, (args, result.stderr)
        assert "backend_" not in _calls(tmp_path), args


def test_order_of_operations(tmp_path):
    env, recipe = _build_env(tmp_path, SETUP_PASSES="2")
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path)
    assert _events(calls, "setup.sh", "verify.sh", "seal_linux.sh") == [
        "check_config", "resolve_base", "start", "upload", "setup", "setup",
        "verify", "seal", "save", "destroy"]
    # Setup exited 0: no reboot.
    assert "reboot" not in "".join(_remote_lines(tmp_path))
    lines = _build_log(tmp_path).read_text().splitlines()
    assert lines[0] == "date\tbackend\timage_id\timage_name\tbase_id\trecipe\tcommit\tverify"
    assert len(lines) == 2
    date, backend, image_id, image_name, base_id, recipe_rel, commit, verify = lines[1].split("\t")
    assert backend == "fake"
    assert image_id == f"img-{image_name}"
    assert image_name.startswith("example-lab-linux-abc1234-")
    assert base_id == "base-1234"
    assert "backend_resolve_base fake-base-*" in calls
    assert "backend_start ib-" in calls and " base-1234 " in calls
    assert recipe_rel == "labs/demo/recipe.env"
    assert commit == "abc1234"
    assert verify == "pass"
    assert date.endswith("Z")
    # Stdout ends with the templates.yaml lines.
    assert result.stdout.rstrip("\n").splitlines()[-1] == f"fake: {{image: {image_id}, disk_gb: 20}}"
    # The per-run key's path may appear; its material never does.
    for text in (result.stdout, result.stderr, calls, _build_log(tmp_path).read_text()):
        assert KEY_MATERIAL not in text


def test_ssh_options_and_jump(tmp_path):
    env, recipe = _build_env(tmp_path)
    env["FAKE_JUMP"] = "root@203.0.113.5"
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path)
    for line in _remote_commands(calls, "ssh") + _remote_commands(calls, "scp"):
        for opt in ("-o StrictHostKeyChecking=no", "-o UserKnownHostsFile=/dev/null",
                    "-o ConnectTimeout=10", "-J root@203.0.113.5", "-i "):
            assert opt in line, (opt, line)
    env2, recipe2 = _build_env(tmp_path / "nojump")
    result = _build(env2, recipe2, "fake")
    assert result.returncode == 0, result.stderr
    assert all(" -J " not in line for line in _remote_commands(_calls(tmp_path / "nojump")))


def test_failed_verify_destroys_and_saves_nothing(tmp_path):
    env, recipe = _build_env(tmp_path)
    env["FAKE_SSH_FAIL_ON"] = "verify.sh"
    result = _build(env, recipe, "fake")
    assert result.returncode == 1
    steps = _events(_calls(tmp_path), "setup.sh", "verify.sh", "seal_linux.sh")
    assert "destroy" in steps
    assert "save" not in steps
    assert "seal" not in steps
    assert not _build_log(tmp_path).exists()


def test_failed_seal_saves_nothing(tmp_path):
    env, recipe = _build_env(tmp_path)
    env["FAKE_SSH_FAIL_ON"] = "seal_linux.sh"
    result = _build(env, recipe, "fake")
    assert result.returncode == 1
    steps = _events(_calls(tmp_path), "setup.sh", "verify.sh", "seal_linux.sh")
    assert steps[-1] == "destroy"
    assert "save" not in steps
    assert not _build_log(tmp_path).exists()


def test_failed_save_destroys(tmp_path):
    env, recipe = _build_env(tmp_path)
    env["FAKE_FAIL"] = "backend_save"
    result = _build(env, recipe, "fake")
    assert result.returncode == 1
    assert "backend_destroy vm-" in _calls(tmp_path)
    assert not _build_log(tmp_path).exists()


def _fast_sleep(tmp_path: Path) -> None:
    """The core's 10 s poll sleep, shortened for the reboot-wait tests."""
    _tool(tmp_path / "bin", "sleep", LOG_CALL + "PATH=/usr/bin:/bin exec sleep 0.1\n")


def _timeline(tmp_path: Path) -> list:
    """(boot, remote command line) for every SSH command, in order."""
    log = tmp_path / "calls.log.timeline"
    return [tuple(l.split("\t", 1)) for l in log.read_text().splitlines()] if log.exists() else []


def _is_boot_read(command: str) -> bool:
    return any(s in command for s in ("boot_id", "StartTime", "LastBootUpTime"))


def test_setup_exit_100_core_reboots_and_waits_for_new_boot(tmp_path):
    for os_family, setup, verify, reboot in (
            ("linux", "setup.sh", "verify.sh", "nohup sudo systemctl reboot"),
            ("windows", "setup.ps1", "verify.ps1", "Restart-Computer -Force")):
        sub = tmp_path / os_family
        env, recipe = _build_env(sub, os_family)
        _fast_sleep(sub)
        # The VM keeps answering with its old boot ID for three polls.
        env.update(FAKE_SSH_FAIL_ON=setup, FAKE_SSH_FAIL_RC="100", FAKE_BOOT_FLIP_AFTER="3")
        result = _build(env, recipe, "fake")
        assert result.returncode == 0, result.stderr
        timeline = _timeline(sub)
        commands = [c for _b, c in timeline]
        i_setup = next(i for i, c in enumerate(commands) if setup in c)
        i_reboot = next(i for i, c in enumerate(commands) if reboot in c)
        i_verify = next(i for i, c in enumerate(commands) if verify in c)
        assert i_setup < i_reboot < i_verify, commands
        # The setup did not reboot; the core did, once.
        assert sum(reboot in c for c in commands) == 1, commands
        # Verify ran only in the new boot, after the polls that still saw the old one.
        assert timeline[i_verify][0] == "boot-2", timeline
        polls = [b for b, c in timeline[i_reboot + 1:i_verify] if _is_boot_read(c)]
        assert polls[:3] == ["boot-1"] * 3 and "boot-2" in polls, timeline
        assert all(b == "boot-1" for b, _c in timeline[:i_reboot + 1]), timeline


def test_setup_session_drop_requires_a_new_boot(tmp_path):
    # Exit 255 (session dropped) and the VM rebooted: the build goes on.
    env, recipe = _build_env(tmp_path / "rebooted")
    _fast_sleep(tmp_path / "rebooted")
    env.update(FAKE_SSH_FAIL_ON="setup.sh", FAKE_SSH_FAIL_RC="255", FAKE_SSH_REBOOT_ON="setup.sh",
               FAKE_BOOT_FLIP_AFTER="2")
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    timeline = _timeline(tmp_path / "rebooted")
    verify = [b for b, c in timeline if "verify.sh" in c]
    assert verify == ["boot-2"], timeline
    assert not any("systemctl reboot" in c for _b, c in timeline)

    # Exit 255 but the boot ID never changes: the session dropped without a
    # reboot, so the build stops when the wait runs out.
    env, recipe = _build_env(tmp_path / "same")
    _fast_sleep(tmp_path / "same")
    env.update(FAKE_SSH_FAIL_ON="setup.sh", FAKE_SSH_FAIL_RC="255", IMAGE_BUILD_SSH_WAIT_SECONDS="2")
    result = _build(env, recipe, "fake")
    assert result.returncode == 1, result.stderr
    assert "SSH dropped during setup but the VM did not reboot" in result.stderr
    steps = _events(_calls(tmp_path / "same"), "setup.sh", "verify.sh", "seal_linux.sh")
    assert "verify" not in steps and "save" not in steps
    assert steps[-1] == "destroy"

    # Any other exit code fails the build at once.
    env2, recipe2 = _build_env(tmp_path / "fail")
    env2.update(FAKE_SSH_FAIL_ON="setup.sh", FAKE_SSH_FAIL_RC="3")
    result = _build(env2, recipe2, "fake")
    assert result.returncode == 1
    steps = _events(_calls(tmp_path / "fail"), "setup.sh", "verify.sh", "seal_linux.sh")
    assert "verify" not in steps and "save" not in steps
    assert steps[-1] == "destroy"


def test_windows_boot_id_holds_when_last_boot_time_moves(tmp_path):
    # The VM's LastBootUpTime moves on every read within one boot, as it did on
    # a domain controller build, where a change read just after the reboot
    # command was taken for a reboot. The boot ID the builder reads must stay
    # the same until the VM really reboots.
    env, recipe = _build_env(tmp_path / "reboot", "windows")
    _fast_sleep(tmp_path / "reboot")
    env.update(FAKE_SSH_FAIL_ON="setup.ps1", FAKE_SSH_FAIL_RC="100", FAKE_BOOT_FLIP_AFTER="3",
               FAKE_LAST_BOOT_TIME_DRIFT="1")
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    timeline = _timeline(tmp_path / "reboot")
    commands = [c for _b, c in timeline]
    i_reboot = next(i for i, c in enumerate(commands) if "Restart-Computer -Force" in c)
    i_verify = next(i for i, c in enumerate(commands) if "verify.ps1" in c)
    assert timeline[i_verify][0] == "boot-2", timeline
    polls = [b for b, c in timeline[i_reboot + 1:i_verify] if _is_boot_read(c)]
    assert polls[:3] == ["boot-1"] * 3, timeline
    assert "the VM rebooted (boot ID boot-1 -> boot-2)" in result.stderr

    # The session drops without a reboot: an unchanged boot ID is no reboot,
    # so the build stops when the wait runs out.
    env, recipe = _build_env(tmp_path / "same", "windows")
    _fast_sleep(tmp_path / "same")
    env.update(FAKE_SSH_FAIL_ON="setup.ps1", FAKE_SSH_FAIL_RC="255", FAKE_LAST_BOOT_TIME_DRIFT="1",
               IMAGE_BUILD_SSH_WAIT_SECONDS="2")
    result = _build(env, recipe, "fake")
    assert result.returncode == 1, result.stderr
    assert "SSH dropped during setup but the VM did not reboot" in result.stderr
    steps = _events(_calls(tmp_path / "same"), "setup.ps1", "verify.ps1", "seal_windows.ps1")
    assert "verify" not in steps and "save" not in steps
    assert steps[-1] == "destroy"


def test_boot_id_read_before_setup_retries_until_it_answers(tmp_path):
    # SSH is up, but the first two boot-ID reads fail: the build waits and goes on.
    env, recipe = _build_env(tmp_path, "windows")
    _fast_sleep(tmp_path)
    env.update(FAKE_BOOT_FAIL_TIMES="2")
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert "(attempt 1); retrying in 10s" in result.stderr
    assert "(attempt 2); retrying in 10s" in result.stderr
    assert "(attempt 3)" not in result.stderr
    timeline = _timeline(tmp_path)
    commands = [c for _b, c in timeline]
    i_setup = next(i for i, c in enumerate(commands) if "setup.ps1" in c)
    # Setup ran only after a boot-ID read succeeded (the third read).
    assert sum(_is_boot_read(c) for c in commands[:i_setup]) == 3, commands


def test_boot_id_read_before_setup_gives_up_when_the_wait_runs_out(tmp_path):
    env, recipe = _build_env(tmp_path, "windows")
    _fast_sleep(tmp_path)
    env.update(FAKE_BOOT_FAIL_TIMES="100000", IMAGE_BUILD_SSH_WAIT_SECONDS="2")
    result = _build(env, recipe, "fake")
    assert result.returncode == 1, result.stderr
    assert "cannot read the boot ID of" in result.stderr and "attempts over 2s" in result.stderr
    steps = _events(_calls(tmp_path), "setup.ps1", "verify.ps1", "seal_windows.ps1")
    assert "setup" not in steps and "save" not in steps
    assert steps[-1] == "destroy"


def test_ssh_wait_seconds_checked(tmp_path):
    for i, bad in enumerate(("0", "abc", "-5", "08")):
        env, recipe = _build_env(tmp_path / str(i))
        env["IMAGE_BUILD_SSH_WAIT_SECONDS"] = bad
        result = _build(env, "--dry-run", recipe, "fake")
        assert result.returncode == 2, bad
        assert "IMAGE_BUILD_SSH_WAIT_SECONDS" in result.stderr


def test_exit_2_only_before_any_vm_started(tmp_path):
    # A backend step that exits 2 once the build is under way is a build
    # failure (1), not a rejected input.
    for fn in ("backend_resolve_base", "backend_start", "backend_save"):
        env, recipe = _build_env(tmp_path / fn)
        env.update(FAKE_FAIL=fn, FAKE_FAIL_RC="2")
        result = _build(env, recipe, "fake")
        assert result.returncode == 1, (fn, result.stderr)
    # A config the backend rejects is still 2.
    env, recipe = _build_env(tmp_path / "check")
    env.update(FAKE_FAIL="backend_check_config", FAKE_FAIL_RC="2")
    assert _build(env, recipe, "fake").returncode == 2


def _append(path: Path, text: str) -> None:
    path.write_text(path.read_text() + text)


def test_recipe_cannot_touch_core_state(tmp_path):
    # DRY_RUN=0 in a recipe does not turn a dry run live.
    env, recipe = _build_env(tmp_path / "dry")
    _append(recipe, "DRY_RUN=0\nQUERY_LIVE=1\n")
    result = _build(env, "--dry-run", recipe, "fake")
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path / "dry")
    assert _remote_commands(calls, "fake-cloud") == []
    assert _remote_commands(calls, "ssh") == [] and _remote_commands(calls, "scp") == []
    assert "DRY-RUN: fake-cloud start" in result.stderr

    # STARTED/BUILD_VM_ID from a recipe do not make the trap destroy anything.
    env, recipe = _build_env(tmp_path / "started")
    _append(recipe, "STARTED=1\nBUILD_VM_ID=vm-victim\n")
    Path(env["IMAGE_BUILD_CONFIG"]).write_text("# nothing configured\n")
    result = _build(env, recipe, "fake")
    assert result.returncode == 2, result.stderr
    calls = _calls(tmp_path / "started")
    assert "backend_destroy" not in calls and "vm-victim" not in calls

    # A recipe cannot replace the core's helpers.
    env, recipe = _build_env(tmp_path / "func")
    _append(recipe, "log() { echo HIJACKED >&2; }\nmutate() { echo HIJACKED >&2; }\n")
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert "HIJACKED" not in result.stderr
    assert "[image-build] run ib-" in result.stderr
    assert "fake-cloud start" in _calls(tmp_path / "func")


def test_recipe_values_round_trip(tmp_path):
    # Spaces, quotes, $ and a glob survive exactly; nothing is split or expanded.
    value = """fake base-* 'q' "dq" $HOME \\ *"""
    env, recipe = _build_env(tmp_path, BASE_FAKE=value, PAYLOAD_EXCLUDE="packer *.iso")
    result = _build(env, "--dry-run", recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert f"backend_resolve_base {value}\n" in _calls(tmp_path)
    assert f"DRY-RUN: fake-cloud resolve {value}\n" in result.stderr
    tar_line = [l for l in result.stderr.splitlines() if l.startswith("DRY-RUN: tar ")][0]
    assert "--exclude=packer" in tar_line.split() and "--exclude=*.iso" in tar_line.split()


def test_config_cannot_touch_core_state_or_recipe_keys(tmp_path):
    config_ok = "FAKE_REGION='test-1'\n"
    # DRY_RUN=0 in the config does not turn a dry run live.
    env, recipe = _build_env(tmp_path / "dry")
    Path(env["IMAGE_BUILD_CONFIG"]).write_text(config_ok + "DRY_RUN=0\nQUERY_LIVE=1\n")
    result = _build(env, "--dry-run", recipe, "fake")
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path / "dry")
    assert _remote_commands(calls, "fake-cloud") == []
    assert _remote_commands(calls, "ssh") == [] and _remote_commands(calls, "scp") == []

    # STARTED/BUILD_VM_ID from the config do not make the trap destroy anything.
    env, recipe = _build_env(tmp_path / "started")
    Path(env["IMAGE_BUILD_CONFIG"]).write_text("STARTED=1\nBUILD_VM_ID=vm-victim\n")
    result = _build(env, recipe, "fake")
    assert result.returncode == 2, result.stderr
    calls = _calls(tmp_path / "started")
    assert "backend_destroy" not in calls and "vm-victim" not in calls

    # Only the recipe sets recipe keys: a config that sets one is refused.
    for key, value in (("DISK_GB", "999"), ("KEEP_SSH", "yes"), ("BASE_FAKE", "other-*"),
                       ("AWS_INSTANCE_TYPE", "t3.large")):
        env, recipe = _build_env(tmp_path / key)
        Path(env["IMAGE_BUILD_CONFIG"]).write_text(config_ok + f"{key}={value}\n")
        result = _build(env, "--dry-run", recipe, "fake")
        assert result.returncode == 2, (key, result.stderr)
        assert key in result.stderr, (key, result.stderr)
        assert "backend_start" not in _calls(tmp_path / key)

    # The backend's own keys still arrive, exactly.
    env, recipe = _build_env(tmp_path / "value")
    Path(env["IMAGE_BUILD_CONFIG"]).write_text("FAKE_REGION='a b * \"c\"'\n")
    result = _build(env, "--dry-run", recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert 'backend_check_config region=a b * "c"' in _calls(tmp_path / "value")


# A destroy that, like an SSH session relaying the backend's output, fails if
# it cannot write to its stderr. FAKE_DESTROY_SLEEP makes it take that long,
# after marking $CALL_LOG.destroying; $CALL_LOG.destroyed gets one line per
# destroy that ran to the end. FAKE_DESTROY_HANG makes it hang (with TERM
# ignored, as the trap leaves it) after recording its PID and what was left in
# TMPDIR when it started.
FAKE_CLOUD_DESTROY = (
    'if [ "$1" = destroy ]; then\n'
    '  echo "fake-cloud: destroying $2" >&2 || exit 1\n'
    '  if [ -n "${FAKE_DESTROY_HANG:-}" ]; then\n'
    '    ls -A "$TMPDIR" > "$CALL_LOG.tmp-at-destroy"\n'
    '    PATH=/usr/bin:/bin sleep 60 & echo $! > "$CALL_LOG.hung-child"\n'
    '    echo $$ > "$CALL_LOG.hung"; PATH=/usr/bin:/bin exec sleep 60\n'
    '  fi\n'
    '  if [ -n "${FAKE_DESTROY_SLEEP:-}" ]; then\n'
    '    : > "$CALL_LOG.destroying"; PATH=/usr/bin:/bin sleep "$FAKE_DESTROY_SLEEP"\n'
    '  fi\n'
    '  echo "$2" >> "$CALL_LOG.destroyed"\n'
    'fi\n'
)
SIGNAL_RC = {signal.SIGTERM: 143, signal.SIGINT: 130, signal.SIGHUP: 129}


def _wait_for(predicate, proc, what: str, timeout: float = 30) -> None:
    deadline = time.time() + timeout
    while not predicate():
        assert proc.poll() is None, f"the build exited (rc {proc.returncode}) before {what}"
        assert time.time() < deadline, f"timed out waiting for {what}"
        time.sleep(0.05)


def _signalled_build(tmp_path: Path, sigs, *, log_reader_dead: bool, group: bool,
                     during_destroy=(), env_extra=None, ready=None, started="setup.sh", options=()):
    """Start a build in its own process group, as a launcher running it in the
    background would, and send `sigs` once setup is running on the build VM.
    log_reader_dead: stderr is a pipe whose only reader is gone before the
    signal (a killed `tee`). group: each signal goes to the whole process group,
    so it also reaches the in-flight setup `ssh`. during_destroy: signals sent
    to the group while the trap's destroy is running. env_extra: more
    environment. ready: a file (next to CALL_LOG) to wait for as well.
    started: the remote command that must be in flight before the signal.
    options: the builder's.
    Returns (exit code, CALL_LOG text, stderr text or None, seconds from the
    first signal to the exit)."""
    env, recipe = _build_env(tmp_path)
    env["FAKE_SSH_SLEEP_ON"] = "setup.sh"
    if during_destroy:
        env["FAKE_DESTROY_SLEEP"] = "2"
    env.update(env_extra or {})
    cloud = tmp_path / "bin" / "fake-cloud"
    cloud.write_text(cloud.read_text() + FAKE_CLOUD_DESTROY)
    err_path = tmp_path / "stderr.txt"
    err_file = None if log_reader_dead else err_path.open("w")
    proc = subprocess.Popen(["bash", str(BUILD), *options, str(recipe), "fake"], env=env,
                            stdout=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                            stderr=subprocess.PIPE if log_reader_dead else err_file,
                            start_new_session=True)
    try:
        _wait_for(lambda: started in "".join(_remote_commands(_calls(tmp_path))),
                  proc, f"{started} started")
        if ready:
            _wait_for(Path(env["CALL_LOG"] + ready).exists, proc, ready)
        if log_reader_dead:
            proc.stderr.close()
        signalled = time.time()
        for sig in sigs:
            if group:
                os.killpg(proc.pid, sig)
            else:
                proc.send_signal(sig)
        if during_destroy:
            destroying = Path(env["CALL_LOG"] + ".destroying")
            _wait_for(destroying.exists, proc, "the trap's destroy started")
            for sig in during_destroy:
                os.killpg(proc.pid, sig)
        rc = proc.wait(timeout=30)
        elapsed = time.time() - signalled
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
        if err_file:
            err_file.close()
    return rc, _calls(tmp_path), None if log_reader_dead else err_path.read_text(), elapsed


def _alive(pid_file: Path) -> bool:
    """Whether the process whose PID the file holds is still running (a zombie
    is not)."""
    pid = int(pid_file.read_text())
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        except FileNotFoundError:
            return False
        if state == "Z":
            return False
        time.sleep(0.05)
    return True


def _assert_destroyed_once(tmp_path: Path, calls: str) -> None:
    steps = _events(calls, "setup.sh", "verify.sh", "seal_linux.sh")
    assert steps[-1] == "destroy", steps
    assert "save" not in steps and "verify" not in steps, steps
    assert steps.count("destroy") == 1, steps
    assert len(_remote_commands(calls, "fake-cloud destroy")) == 1, calls
    destroyed = tmp_path / "calls.log.destroyed"
    assert destroyed.exists(), "the build VM's destroy did not run to the end"
    assert len(destroyed.read_text().splitlines()) == 1
    # The run's key and payload archive are gone.
    assert list((tmp_path / "tmp").iterdir()) == []


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP],
                         ids=["TERM", "INT", "HUP"])
def test_signal_during_setup_destroys_once(tmp_path, sig):
    rc, calls, stderr, _ = _signalled_build(tmp_path, [sig], log_reader_dead=False, group=False)
    assert rc == SIGNAL_RC[sig], stderr
    _assert_destroyed_once(tmp_path, calls)
    assert "destroying build VM vm-ib-" in stderr
    assert "FAILED during setup pass 1/1" in stderr


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP],
                         ids=["TERM", "INT", "HUP"])
def test_signal_with_log_reader_dead_destroys_once(tmp_path, sig):
    # The signal reached the whole process group: the in-flight setup ssh, and
    # the reader of the builder's stderr (gone before the trap writes a line).
    rc, calls, _, elapsed = _signalled_build(tmp_path, [sig], log_reader_dead=True, group=True)
    assert rc == SIGNAL_RC[sig]
    # The ssh is gone already: the trap does not sit out the 20 s it would
    # give one that ignored the signal.
    assert elapsed < 10, elapsed
    _assert_destroyed_once(tmp_path, calls)


def test_signals_during_the_trap_do_not_stop_the_destroy(tmp_path):
    # A second TERM (and an INT and a HUP) while the trap's destroy runs: the
    # destroy still finishes, it runs once, and the exit is the first signal's.
    rc, calls, _, _ = _signalled_build(
        tmp_path, [signal.SIGTERM], log_reader_dead=True, group=True,
        during_destroy=[signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
    assert rc == 143
    _assert_destroyed_once(tmp_path, calls)


def test_failed_setup_destroys_once(tmp_path):
    # The ordinary failure path: no signal, exit 1, one destroy.
    env, recipe = _build_env(tmp_path)
    _fail(env, "ssh", "setup.sh", 1)
    cloud = tmp_path / "bin" / "fake-cloud"
    cloud.write_text(cloud.read_text() + FAKE_CLOUD_DESTROY)
    result = _build(env, recipe, "fake")
    assert result.returncode == 1, result.stderr
    _assert_destroyed_once(tmp_path, _calls(tmp_path))
    assert "destroying build VM vm-ib-" in result.stderr
    assert "FAILED during setup pass 1/1 (exit 1); no image was recorded" in result.stderr


def test_term_ignoring_command_is_killed_within_the_bound(tmp_path):
    # The in-flight setup ssh ignores TERM (the signal reached the whole group,
    # and the trap sends its own): after IMAGE_BUILD_CHILD_STOP_SECONDS it is
    # KILLed, and the destroy and the cleanup still run.
    rc, calls, stderr, elapsed = _signalled_build(
        tmp_path, [signal.SIGTERM], log_reader_dead=False, group=True, ready=".stubborn",
        env_extra={"FAKE_SSH_SLEEP_ON": "@none@", "FAKE_SSH_STUBBORN_ON": "setup.sh",
                   "IMAGE_BUILD_CHILD_STOP_SECONDS": "2"})
    assert rc == 143, stderr
    assert 1 <= elapsed < 15, elapsed
    # Neither the command nor the child it started outlives the build.
    assert not _alive(tmp_path / "calls.log.stubborn")
    assert not _alive(tmp_path / "calls.log.stubborn-child")
    assert "the running command ignored TERM for 2s; killed it" in stderr
    _assert_destroyed_once(tmp_path, calls)


def test_signal_during_a_hung_boot_id_read_destroys_within_the_bound(tmp_path):
    # The boot-ID read before setup hangs (WMI never answers), and TERM reaches
    # only the builder, not the ssh. The read runs through run_bg, so the trap
    # runs at once instead of after the 30 s hang.
    rc, calls, stderr, elapsed = _signalled_build(
        tmp_path, [signal.SIGTERM], log_reader_dead=False, group=False, started="boot_id",
        env_extra={"FAKE_BOOT_HANG": "1"})
    assert rc == 143, stderr
    assert elapsed < 15, elapsed
    assert "FAILED during setup pass 1/1 (exit 143)" in stderr
    _assert_destroyed_once(tmp_path, calls)


def test_hung_destroy_is_killed_and_named(tmp_path):
    # A destroy that hangs is killed after IMAGE_BUILD_DESTROY_TIMEOUT_SECONDS.
    # The trap names the backend and the VM to destroy by hand, the run's key
    # and payload were already gone when the destroy started, and the exit is
    # still the signal's.
    rc, calls, stderr, elapsed = _signalled_build(
        tmp_path, [signal.SIGTERM], log_reader_dead=False, group=False,
        env_extra={"FAKE_DESTROY_HANG": "1", "IMAGE_BUILD_DESTROY_TIMEOUT_SECONDS": "2"})
    assert rc == 143, stderr
    assert 1 <= elapsed < 15, elapsed
    assert not _alive(tmp_path / "calls.log.hung")
    assert not _alive(tmp_path / "calls.log.hung-child")
    run_id = re.search(r"run (ib-\d{12}-[0-9a-f]{16})", stderr).group(1)
    assert ("ERROR: the destroy did not finish within 2s and was killed. "
            f"Destroy it by hand: fake build VM vm-{run_id}") in stderr
    assert "FAILED during setup pass 1/1 (exit 143)" in stderr
    assert not (tmp_path / "calls.log.destroyed").exists()
    assert (tmp_path / "calls.log.tmp-at-destroy").read_text() == ""
    assert list((tmp_path / "tmp").iterdir()) == []


def _still_running(tmp_path: Path) -> str:
    """Processes of a build in tmp_path that outlived it (each names the recipe
    or a fake on its command line)."""
    time.sleep(1.5)  # A killed watchdog's own `sleep 1` may still end by itself.
    return subprocess.run(["pgrep", "-af", str(tmp_path)], capture_output=True, text=True).stdout


def test_hung_destroy_at_the_end_of_a_build_is_killed_and_named(tmp_path):
    # No signal and no failure: the build's own last step hangs. It is held
    # to the trap's bound, tried once more by the trap, and then reported.
    env, recipe = _build_env(tmp_path)
    env.update(FAKE_DESTROY_HANG="1", IMAGE_BUILD_DESTROY_TIMEOUT_SECONDS="2")
    cloud = tmp_path / "bin" / "fake-cloud"
    cloud.write_text(cloud.read_text() + FAKE_CLOUD_DESTROY)
    started = time.time()
    result = _build(env, recipe, "fake")
    assert time.time() - started < 30
    assert result.returncode == 1, result.stderr
    run_id = re.search(r"run (ib-\d{12}-[0-9a-f]{16})", result.stderr).group(1)
    assert f"Destroy it by hand: fake build VM vm-{run_id}" in result.stderr, result.stderr
    assert re.search(r"FAILED during destroy build VM \(exit 1\), after image img-\S+ was saved and logged",
                     result.stderr), result.stderr
    assert _still_running(tmp_path) == ""


def test_signal_during_the_last_destroy_still_destroys(tmp_path):
    # The signal arrives while the build's own last step runs, under its
    # watchdog: the trap finishes the destroy, and no watchdog outlives the
    # build to kill whatever has its target's PID by then.
    env, recipe = _build_env(tmp_path)
    env["FAKE_DESTROY_SLEEP"] = "2"
    cloud = tmp_path / "bin" / "fake-cloud"
    cloud.write_text(cloud.read_text() + FAKE_CLOUD_DESTROY)
    proc = subprocess.Popen(["bash", str(BUILD), str(recipe), "fake"], env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        _wait_for(Path(env["CALL_LOG"] + ".destroying").exists, proc, "the destroy started")
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=30) == 143
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
    assert (tmp_path / "calls.log.destroyed").exists(), "no destroy ran to the end"
    assert _still_running(tmp_path) == ""


# Sourced by the first of two builds (BASH_ENV): it stops between finding the
# build log missing and writing its header, until $LOG_GO exists.
PAUSE_AT_NEW_LOG = r'''
[() {
  builtin [ "$@" || return $?
  if builtin [ "$1 $2" = "! -s" ]; then
    : > "$LOG_PAUSED"
    until builtin [ -e "$LOG_GO" ]; do PATH=/usr/bin:/bin command sleep 0.05; done
  fi
}
'''


def test_concurrent_first_builds_both_get_a_log_row(tmp_path):
    env, recipe = _build_env(tmp_path)
    paused, go = tmp_path / "paused", tmp_path / "go"
    hook = tmp_path / "pause.sh"
    hook.write_text(PAUSE_AT_NEW_LOG)
    command = ["bash", str(BUILD), str(recipe), "fake"]
    quiet = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    first = subprocess.Popen(command, env=dict(env, BASH_ENV=str(hook), LOG_PAUSED=str(paused), LOG_GO=str(go)),
                             start_new_session=True, **quiet)
    second = None
    try:
        _wait_for(paused.exists, first, "the first build found no log")
        second = subprocess.Popen(command, env=env, start_new_session=True, **quiet)
        try:
            second.wait(timeout=4)  # Or it waits for the first build's row.
        except subprocess.TimeoutExpired:
            pass
        go.touch()
        assert (first.wait(timeout=30), second.wait(timeout=30)) == (0, 0)
    finally:
        for proc in (first, second):
            if proc and proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
    lines = _build_log(tmp_path).read_text().splitlines()
    assert [line.split("\t")[0] == "date" for line in lines] == [True, False, False], lines
    # Nothing else is left in the recipe's repo, which must stay clean.
    assert [p.name for p in _build_log(tmp_path).parent.iterdir()] == ["BUILD-LOG.tsv"]


# Sourced by the builder (BASH_ENV): a pause after each KILL. The watchdog
# kills the hung tool first, so its target ends, and the builder goes on,
# before the watchdog has finished.
SLOW_KILL = r'''
kill() {
  local rc=0
  builtin kill "$@" || rc=$?
  [ "$1" != -KILL ] || PATH=/usr/bin:/bin command sleep 0.5
  return "$rc"
}
'''


def test_hung_destroy_is_named_when_its_target_ends_before_the_watchdog(tmp_path):
    hook = tmp_path / "slow-kill.sh"
    hook.write_text(SLOW_KILL)
    rc, _calls_text, stderr, _ = _signalled_build(
        tmp_path, [signal.SIGTERM], log_reader_dead=False, group=False,
        env_extra={"FAKE_DESTROY_HANG": "1", "IMAGE_BUILD_DESTROY_TIMEOUT_SECONDS": "2",
                   "BASH_ENV": str(hook)})
    assert rc == 143, stderr
    assert "ERROR: the destroy did not finish within 2s and was killed. Destroy it by hand" in stderr, stderr


# --- timings, the saved log, --keep-on-failure -----------------------------------

def _timings(stderr: str) -> list:
    """(seconds, step) of each row of the table a build ends with."""
    rows = re.findall(r"^\[image-build\]   (\d+):(\d\d):(\d\d)  (.+)$", stderr, re.M)
    return [(int(h) * 3600 + int(m) * 60 + int(s), step) for h, m, s, step in rows]


def test_timings_name_the_failed_step(tmp_path):
    env, recipe = _build_env(tmp_path)
    env["FAKE_SSH_FAIL_ON"] = "verify.sh"
    # Setup takes a second and a half; everything else, next to nothing.
    ssh = tmp_path / "bin" / "ssh"
    ssh.write_text(ssh.read_text().replace(
        "#!/bin/sh\n", '#!/bin/sh\ncase "$*" in *setup.sh*) PATH=/usr/bin:/bin sleep 1.5 ;; esac\n'))
    result = _build(env, recipe, "fake")
    assert result.returncode == 1, result.stderr
    timings = _timings(result.stderr)
    assert [step for _, step in timings][:5] == [
        "resolve base", "start build VM", "upload payload", "setup pass 1/1", "verify (failed)"], result.stderr
    seconds = {step: s for s, step in timings}
    assert 1 <= seconds["setup pass 1/1"] <= seconds["total"], timings
    assert seconds["upload payload"] < 2 and seconds["verify (failed)"] < 2, timings
    assert timings[-1][1] == "total"
    # The error stays the last line.
    assert result.stderr.splitlines()[-1] == "[image-build] FAILED during verify (exit 1); no image was recorded"


def test_timings_of_a_build_that_passes(tmp_path):
    env, recipe = _build_env(tmp_path, PROOF="boot")
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    steps = [step for _, step in _timings(result.stderr)]
    for step in ("seal", "save image", "accept image", "write build log", "templates.yaml", "total"):
        assert step in steps, steps
    assert any(re.fullmatch(r"proof of img-\S+: wait for SSH", step) for step in steps), steps
    assert "(failed)" not in result.stderr
    # Input that is refused was never a step.
    assert _timings(_build(env, "--dry-run", tmp_path / "none.env", "fake").stderr) == []


def _log_dir(tmp_path: Path, env: dict) -> Path:
    logs = tmp_path / "logs"
    logs.mkdir()
    env["IMAGE_BUILD_LOG_DIR"] = str(logs)
    return logs


@pytest.mark.parametrize("fail_on", ["", "verify.sh"], ids=["pass", "fail"])
def test_log_file_holds_stderr_and_is_private(tmp_path, fail_on):
    env, recipe = _build_env(tmp_path, PROOF="boot")
    if fail_on:
        env["FAKE_SSH_FAIL_ON"] = fail_on
    # What the remote commands print is in it too.
    ssh = tmp_path / "bin" / "ssh"
    ssh.write_text(ssh.read_text().replace(
        "#!/bin/sh\n", '#!/bin/sh\ncase "$*" in *setup.sh*) echo "from the setup"; echo "its error" >&2 ;; esac\n'))
    logs = _log_dir(tmp_path, env)
    result = _build(env, recipe, "fake")
    assert result.returncode == (1 if fail_on else 0), result.stderr
    (log,) = logs.iterdir()
    # Named after the build's run, not a proof's.
    assert log.name == re.search(r"\] run (ib-\S+):", result.stderr).group(1) + ".log"
    assert log.stat().st_mode & 0o777 == 0o600
    # Whole by the time the build has ended, and nothing goes missing from
    # stderr, where the cleanup does not wait for what the build wrote before.
    assert sorted(log.read_text().splitlines()) == sorted(result.stderr.splitlines())
    assert log.read_text().splitlines()[-1] == result.stderr.splitlines()[-1]
    assert "from the setup\n" in result.stderr and "its error\n" in result.stderr
    assert "] time per step" in result.stderr
    assert KEY_MATERIAL not in result.stderr
    # Stdout is what it is without a log, and is not in it.
    assert result.stdout.startswith("fake: {image: ") != bool(fail_on)
    assert "fake: {image: " not in log.read_text()
    assert list((tmp_path / "tmp").iterdir()) == []


def test_log_is_whole_when_the_build_ends(tmp_path):
    # The log's writer is slow. Stderr goes to a file: waiting for the end of a
    # pipe would be waiting for that writer, which the build has to do itself.
    env, recipe = _build_env(tmp_path)
    logs = _log_dir(tmp_path, env)
    _tool(tmp_path / "bin", "tee", 'PATH=/usr/bin:/bin; sleep 1.5; exec tee "$@"\n')
    with (tmp_path / "stderr.txt").open("w") as err:
        rc = subprocess.run(["bash", str(BUILD), str(recipe), "fake"], env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=err, timeout=60).returncode
    (log,) = logs.iterdir()
    assert rc == 0 and re.search(r"  total\n\Z", log.read_text()), log.read_text()


def _fixed_run_ids(tmp_path: Path) -> list:
    """Give every run the same random digits. Returns the IDs that a build
    started now can have."""
    _tool(tmp_path / "bin", "od", 'echo " 00 11 22 33 44 55 66 77"\n')
    now = datetime.now(timezone.utc)
    return [f"ib-{now + timedelta(minutes=m):%Y%m%d%H%M}-0011223344556677" for m in range(3)]


def test_existing_log_is_not_written_to(tmp_path):
    env, recipe = _build_env(tmp_path)
    logs = _log_dir(tmp_path, env)
    for run in _fixed_run_ids(tmp_path):
        (logs / f"{run}.log").write_text("another build's\n")
    result = _build(env, recipe, "fake")
    assert result.returncode == 2 and "IMAGE_BUILD_LOG_DIR" in result.stderr, result.stderr
    assert {log.read_text() for log in logs.iterdir()} == {"another build's\n"}
    assert "backend_start" not in _calls(tmp_path)


def test_log_is_private_in_a_directory_that_shares_its_files(tmp_path):
    # With a default ACL on the directory, a new file's mode ignores the umask.
    env, recipe = _build_env(tmp_path)
    logs = _log_dir(tmp_path, env)
    acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", tag, 7, 0xffffffff) for tag in (0x01, 0x04, 0x20))
    try:
        os.setxattr(logs, "system.posix_acl_default", acl)
    except OSError:
        pytest.skip("no ACLs here")
    assert _build(env, recipe, "fake").returncode == 0
    (log,) = logs.iterdir()
    assert log.stat().st_mode & 0o777 == 0o600


def test_no_log_without_a_build(tmp_path):
    env, recipe = _build_env(tmp_path)
    logs = _log_dir(tmp_path, env)
    assert _build(env, "--dry-run", recipe, "fake").returncode == 0
    assert _build(env, "--reap", "fake").returncode == 0
    assert list(logs.iterdir()) == []


@pytest.mark.parametrize("bad", ["missing", "file", "read-only"])
def test_unusable_log_dir_refused(tmp_path, bad):
    env, recipe = _build_env(tmp_path)
    logs = _log_dir(tmp_path, env)
    if bad == "read-only":
        logs.chmod(0o500)
        if os.access(logs, os.W_OK):
            pytest.skip("root writes anywhere")
    else:
        logs.rmdir()
        if bad == "file":
            logs.touch()
    result = _build(env, recipe, "fake")
    assert result.returncode == 2, result.stderr
    assert "IMAGE_BUILD_LOG_DIR" in result.stderr
    assert "backend_" not in _calls(tmp_path)


@pytest.mark.parametrize("log_reader_dead, group", [(False, False), (True, True)], ids=["builder", "group-and-reader"])
@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP], ids=["TERM", "INT", "HUP"])
def test_log_survives_term(tmp_path, sig, log_reader_dead, group):
    # The log's writer is in the builder's process group. It must outlive the
    # signal, and the reader of stderr, or the end of the build is lost.
    logs = tmp_path / "logs"
    logs.mkdir()
    rc, calls, stderr, elapsed = _signalled_build(tmp_path, [sig], log_reader_dead=log_reader_dead, group=group,
                                                  env_extra={"IMAGE_BUILD_LOG_DIR": str(logs)})
    assert rc == SIGNAL_RC[sig], stderr
    assert elapsed < 10, elapsed
    _assert_destroyed_once(tmp_path, calls)
    (log,) = logs.iterdir()
    lines = log.read_text().splitlines()
    assert lines[-1] == f"[image-build] FAILED during setup pass 1/1 (exit {rc}); no image was recorded", lines
    assert any("destroying build VM vm-ib-" in line for line in lines), lines
    assert _still_running(tmp_path) == ""


def _keep_env(tmp_path: Path, **recipe):
    """A build environment with a home directory of its own, and the directory
    in it where the keys of kept VMs go."""
    env, recipe_path = _build_env(tmp_path, **recipe)
    home = tmp_path / "home"
    home.mkdir()
    env["HOME"] = str(home)
    return env, recipe_path, home / ".image-build" / "kept"


def _printed_command(stderr: str, start: str) -> str:
    """The one command printed on a line of its own that has `start` in it."""
    (command,) = [line[len("[image-build]   "):] for line in stderr.splitlines()
                  if line.startswith("[image-build]   ") and start in line and not _timings(line)]
    return command


@pytest.mark.parametrize("fails_in", ["setup", "proof"])
def test_keep_on_failure_keeps_vm_and_key(tmp_path, fails_in):
    env, recipe, kept = _keep_env(tmp_path, PROOF="verify", PROOF_SCRIPT="setup.sh")
    env.update(FAKE_JUMP="root@203.0.113.5", FAKE_SSH_FAIL_ON="setup.sh",
               IMAGE_BUILD_CONFIG=os.path.relpath(env["IMAGE_BUILD_CONFIG"]))
    if fails_in == "proof":
        # Setup passes in the build VM, and fails as the proof's script.
        ssh = tmp_path / "bin" / "ssh"
        ssh.write_text(ssh.read_text().replace(
            "#!/bin/sh\n", '#!/bin/sh\ngrep -q "^backend_prove_start" "$CALL_LOG" || unset FAKE_SSH_FAIL_ON\n'))
    result = _build(env, "--keep-on-failure", recipe, "fake")
    assert result.returncode == 1 and result.stdout == "", result.stderr
    calls = _calls(tmp_path)
    started = re.findall(r"^fake-cloud (?:start|prove) (\S+) \S+ image-build=\1 image-build-expires=(\d{12})$", calls, re.M)
    run, expires = started[-1]
    # Of all VMs, the last one is left.
    assert re.findall(r"^fake-cloud destroy vm-(\S+)$", calls, re.M) == [r for r, _ in started[:-1]]
    assert len(started) == (1 if fails_in == "setup" else 2)

    # Its key, and nothing else of the run.
    assert [p.name for p in kept.iterdir()] == [run]
    assert [p.name for p in (kept / run).iterdir()] == ["key"]
    assert (kept / run / "key").read_text() == KEY_MATERIAL + "\n"
    assert (kept / run).stat().st_mode & 0o777 == 0o700
    assert (kept / run / "key").stat().st_mode & 0o777 == 0o600
    assert list((tmp_path / "tmp").iterdir()) == []

    # The commands work as printed. SSH goes the way the build's went.
    used = [c for c in _remote_commands(calls) if "exit 0" in c][-1]
    subprocess.run(["bash", "-c", _printed_command(result.stderr, "ssh -i")], env=env, check=True, timeout=30,
                   stdin=subprocess.DEVNULL)
    login = _calls(tmp_path).splitlines()[-1]
    assert f"-i {kept}/{run}/key " in login and login.endswith(" -J root@203.0.113.5 builder@192.0.2.10"), login
    assert re.sub(r"-i \S+", "", login) == re.sub(r"-n |-i \S+| -o ConnectTimeout=10| exit 0", "", used)
    bare = {k: v for k, v in env.items() if not k.startswith("IMAGE_BUILD_")}
    command = _printed_command(result.stderr, "--reap")
    assert command.startswith(f"IMAGE_BUILD_CONFIG={os.getcwd()}/"), command  # Given as a relative path.
    reap = subprocess.run(["bash", "-c", command], env=bare, capture_output=True, text=True, timeout=30,
                          stdin=subprocess.DEVNULL, cwd="/")
    assert reap.returncode == 0 and "nothing to reap on fake" in reap.stderr, reap.stderr
    when = datetime.strptime(expires, "%Y%m%d%H%M").strftime("%Y-%m-%d %H:%M UTC")
    assert f"expires at {when}" in result.stderr, result.stderr
    assert f"VM vm-{run} " in result.stderr
    assert re.search(r"^\[image-build\] FAILED during .* \(exit 1\); no image was recorded$",
                     result.stderr.splitlines()[-1]), result.stderr
    assert "does not answer" not in result.stderr

    rejects = re.findall(r"^backend_reject (\S+) ", calls, re.M)
    if fails_in == "setup":
        assert rejects == []
    else:
        # The image is rejected as ever, and named with the VM.
        (image,) = rejects
        assert re.search(rf"copy of image {image}, which is kept too", result.stderr), result.stderr
    assert not _build_log(tmp_path).exists()


KEEP_NOTHING = {
    "seal": ({}, {"FAKE_SSH_FAIL_ON": "seal_linux.sh"}, 1),
    "save": ({}, {"FAKE_FAIL": "backend_save"}, 1),
    "start": ({}, {"FAKE_MIDFAIL": "backend_start"}, 1),
    "no-ssh": ({}, {"FAKE_SSH_PROBES": "255", "IMAGE_BUILD_SSH_WAIT_SECONDS": "1"}, 1),
    "proof-start": ({"PROOF": "boot"}, {"FAKE_MIDFAIL": "backend_prove_start"}, 1),
    "proof-no-ssh": ({"PROOF": "boot"}, {"FAKE_SSH_PROBES": "0 0 0 0 0 0 255", "IMAGE_BUILD_SSH_WAIT_SECONDS": "4"}, 1),
    "after-the-proof": ({"PROOF": "boot"}, {"FAKE_FAIL": "backend_accept"}, 1),
    "pass": ({"PROOF": "verify"}, {}, 0),
}


@pytest.mark.parametrize("name", KEEP_NOTHING)
def test_keep_on_failure_still_destroys(tmp_path, name):
    # Only a VM that answered over SSH and was not being sealed is worth keeping.
    keys, extra, rc = KEEP_NOTHING[name]
    env, recipe, kept = _keep_env(tmp_path, **keys)
    env.update(extra)
    result = _build(env, "--keep-on-failure", recipe, "fake")
    assert result.returncode == rc, result.stderr
    calls = _calls(tmp_path)
    started = re.findall(r"^fake-cloud (?:start|prove) (\S+) ", calls, re.M)
    assert started and re.findall(r"^fake-cloud destroy vm-(\S+)$", calls, re.M) == started, calls
    assert not kept.exists()
    assert list((tmp_path / "tmp").iterdir()) == []


@pytest.mark.parametrize("probe", ["fails", "hangs"])
def test_kept_vm_that_does_not_answer(tmp_path, probe):
    # It answered once, so there is something to look at, but not over SSH.
    env, recipe, kept = _keep_env(tmp_path)
    if probe == "fails":
        env.update(FAKE_SSH_PROBES="0 0 0 255", IMAGE_BUILD_SSH_WAIT_SECONDS="1")
    else:
        env["FAKE_SSH_FAIL_ON"] = "verify.sh"
        ssh = tmp_path / "bin" / "ssh"
        ssh.write_text(ssh.read_text().replace("#!/bin/sh\n", (
            '#!/bin/sh\ncase "$*" in *"exit 0") ! grep -q "ssh .*verify.sh" "$CALL_LOG" || '
            'PATH=/usr/bin:/bin exec sleep 60 ;; esac\n')))
    started = time.time()
    result = _build(env, "--keep-on-failure", recipe, "fake")
    assert time.time() - started < 40
    assert result.returncode == 1, result.stderr
    assert "fake-cloud destroy" not in _calls(tmp_path)
    assert len(list(kept.glob("ib-*/key"))) == 1
    assert "SSH to it does not answer" in result.stderr and "console" in result.stderr, result.stderr
    assert "To log in:" not in result.stderr
    assert "expires at" in result.stderr and _printed_command(result.stderr, "--reap")


def test_run_directory_that_exists_is_left_alone(tmp_path):
    env, recipe, kept = _keep_env(tmp_path)
    env["FAKE_SSH_FAIL_ON"] = "verify.sh"
    for run in _fixed_run_ids(tmp_path):
        (kept / run / "key").mkdir(parents=True)
    before = sorted(kept.rglob("*"))
    result = _build(env, "--keep-on-failure", recipe, "fake")
    assert result.returncode == 1 and "WARNING: could not keep" in result.stderr, result.stderr
    assert sorted(kept.rglob("*")) == before
    assert "fake-cloud destroy vm-" in _calls(tmp_path)


def test_keep_without_a_home_destroys(tmp_path):
    env, recipe, _ = _keep_env(tmp_path)
    env["FAKE_SSH_FAIL_ON"] = "verify.sh"
    del env["HOME"]
    result = _build(env, "--keep-on-failure", recipe, "fake")
    assert result.returncode == 1 and "WARNING: could not keep" in result.stderr, result.stderr
    assert "fake-cloud destroy vm-" in _calls(tmp_path)


@pytest.mark.parametrize("log", [False, True], ids=["no-log", "log"])
def test_vm_whose_notice_nobody_read_is_destroyed(tmp_path, log):
    # The reader of stderr goes away between the first line of the cleanup and
    # the one that says how to log in: during the probe.
    env, recipe, kept = _keep_env(tmp_path)
    logs = _log_dir(tmp_path, env) if log else None
    env["FAKE_SSH_FAIL_ON"] = "verify.sh"
    paused, go = tmp_path / "paused", tmp_path / "go"
    ssh = tmp_path / "bin" / "ssh"
    ssh.write_text(ssh.read_text().replace("#!/bin/sh\n", f'''#!/bin/sh
case "$*" in *"exit 0")
  if grep -q "ssh .*verify.sh" "$CALL_LOG"; then
    : > "{paused}"
    until [ -e "{go}" ]; do PATH=/usr/bin:/bin sleep 0.05; done
  fi ;;
esac
'''))
    proc = subprocess.Popen(["bash", str(BUILD), "--keep-on-failure", str(recipe), "fake"], env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            start_new_session=True)
    try:
        _wait_for(paused.exists, proc, "the probe")
        proc.stderr.close()
        go.touch()
        assert proc.wait(timeout=30) == 1
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
    assert "fake-cloud destroy vm-" in _calls(tmp_path)
    assert list(kept.iterdir()) == [] and list((tmp_path / "tmp").iterdir()) == []
    if log:
        (text,) = [p.read_text() for p in logs.iterdir()]
        assert "is not kept" in text and "To log in" not in text, text
        assert text.splitlines()[-1].startswith("[image-build] FAILED during verify"), text


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP], ids=["TERM", "INT", "HUP"])
def test_keep_on_failure_still_destroys_on_ctrl_c(tmp_path, sig):
    # The signal also ends the command in flight, which alone would be a failure.
    rc, calls, stderr, _ = _signalled_build(tmp_path, [sig], log_reader_dead=False, group=True,
                                            env_extra={"HOME": str(tmp_path)}, options=["--keep-on-failure"])
    assert rc == SIGNAL_RC[sig], stderr
    _assert_destroyed_once(tmp_path, calls)
    assert not (tmp_path / ".image-build").exists()


def test_vm_whose_key_cannot_be_kept_is_destroyed(tmp_path):
    # Nobody could log in to it.
    env, recipe, kept = _keep_env(tmp_path)
    env["FAKE_SSH_FAIL_ON"] = "verify.sh"
    (tmp_path / "home" / ".image-build").write_text("in the way")
    result = _build(env, "--keep-on-failure", recipe, "fake")
    assert result.returncode == 1, result.stderr
    assert "WARNING: could not keep" in result.stderr, result.stderr
    assert "fake-cloud destroy vm-" in _calls(tmp_path)
    assert "To log in" not in result.stderr
    assert list((tmp_path / "tmp").iterdir()) == []


def test_vm_nobody_would_hear_of_is_not_kept(tmp_path):
    # The reader of stderr is gone, so the way in cannot be printed. A failing
    # tar says nothing itself, and is the first to write to the dead pipe.
    env, recipe, kept = _keep_env(tmp_path)
    paused, go = tmp_path / "paused", tmp_path / "go"
    _tool(tmp_path / "bin", "tar", f': > "{paused}"\nuntil [ -e "{go}" ]; do PATH=/usr/bin:/bin sleep 0.05; done\nexit 1\n')
    proc = subprocess.Popen(["bash", str(BUILD), "--keep-on-failure", str(recipe), "fake"], env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                            start_new_session=True)
    try:
        _wait_for(paused.exists, proc, "the upload")
        proc.stderr.close()
        go.touch()
        assert proc.wait(timeout=30) == 1
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
    assert "fake-cloud destroy vm-" in _calls(tmp_path)
    assert not list(kept.glob("*"))


def test_keep_on_failure_goes_only_with_a_build(tmp_path):
    env, recipe, kept = _keep_env(tmp_path)
    for args in (("--check", "--keep-on-failure", recipe, "fake"), ("--reap", "fake", "--keep-on-failure")):
        result = _build(env, *args)
        assert result.returncode == 2, (args, result.stderr)
        assert "Usage:" in result.stderr and "unknown option" not in result.stderr, (args, result.stderr)
    assert "backend_" not in _calls(tmp_path)
    # Added to the command of a build, --dry-run still shows what it would run.
    result = _build(env, "--dry-run", "--keep-on-failure", recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert not kept.exists()


def test_pgrep_required_before_anything_starts(tmp_path):
    # Without pgrep the trap could not find a stopped command's descendants,
    # so a build or a reap is refused before it creates or destroys anything.
    # A dry run needs no pgrep.
    env, recipe = _build_env(tmp_path)
    no_pgrep = tmp_path / "no-pgrep"
    no_pgrep.mkdir()
    for system_dir in ("/usr/bin", "/bin"):
        for name in os.listdir(system_dir):
            target = Path(system_dir) / name
            if name != "pgrep" and not (no_pgrep / name).exists() and os.access(target, os.X_OK):
                (no_pgrep / name).symlink_to(target)
    fakes = env["PATH"].split(":", 1)[0]
    env["PATH"] = f"{fakes}:{no_pgrep}"
    for args in ((recipe, "fake"), ("--reap", "fake")):
        result = _build(env, *args)
        assert result.returncode == 2, (args, result.stderr)
        assert "pgrep is required" in result.stderr, args
        assert "backend_" not in _calls(tmp_path), args
    result = _build(env, "--dry-run", recipe, "fake")
    assert result.returncode == 0, result.stderr


def test_cleanup_bounds_must_be_positive_integers(tmp_path):
    for key in ("IMAGE_BUILD_CHILD_STOP_SECONDS", "IMAGE_BUILD_DESTROY_TIMEOUT_SECONDS"):
        for value in ("0", "x", "-5", "08"):
            env, recipe = _build_env(tmp_path / f"{key}{value}")
            env[key] = value
            result = _build(env, "--dry-run", recipe, "fake")
            assert result.returncode == 2, (key, value, result.stderr)
            assert key in result.stderr, (key, value)
            assert "backend_" not in _calls(tmp_path / f"{key}{value}")


def test_dirty_tree_refused(tmp_path):
    env, recipe = _build_env(tmp_path)
    env["FAKE_GIT_STATUS"] = " M labs/demo/payload/setup.sh"
    result = _build(env, recipe, "fake")
    assert result.returncode == 2
    assert "dirty" in result.stderr
    assert "backend_" not in _calls(tmp_path)
    result = _build(env, "--dry-run", recipe, "fake")
    assert result.returncode == 2
    result = _build(env, "--allow-dirty", recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert _build_log(tmp_path).read_text().splitlines()[1].split("\t")[6] == "abc1234-dirty"


def _git(repo: Path, *args) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
        check=True, capture_output=True, text=True).stdout


def test_build_log_alone_does_not_dirty_the_repo(tmp_path):
    # One recipe is built on several backends before the log is committed: the
    # log a build appends must not make the next build's repo "dirty". Real
    # git, so the pathspec is proven against git itself (and from a recipe in
    # a subdirectory, where a cwd-relative pathspec would miss).
    env, recipe = _build_env(tmp_path)
    (tmp_path / "bin" / "git").unlink()
    repo = tmp_path / "course"
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "recipe")
    sha7 = _git(repo, "rev-parse", "HEAD")[:7]
    log = _build_log(tmp_path)

    def build_ok():
        result = _build(env, recipe, "fake")
        assert result.returncode == 0, result.stderr
        assert log.read_text().splitlines()[-1].split("\t")[6] == sha7

    build_ok()                       # creates the log (untracked)
    build_ok()                       # an untracked log alone is clean
    _git(repo, "add", "coursework")
    _git(repo, "commit", "-q", "-m", "log")
    sha7 = _git(repo, "rev-parse", "HEAD")[:7]
    build_ok()                       # appends: the log is now modified
    build_ok()                       # a modified log alone is clean

    # Anything else still refuses, even next to the log.
    for other in ("labs/demo/payload/setup.sh", "coursework/deploy/image-build/notes.txt"):
        path = repo / other
        before = path.read_text() if path.exists() else None
        path.write_text("changed\n")
        result = _build(env, recipe, "fake")
        assert result.returncode == 2, (other, result.stderr)
        assert "dirty" in result.stderr
        if before is None:
            path.unlink()
        else:
            path.write_text(before)


def test_recipe_missing_key_refused(tmp_path):
    env, recipe = _build_env(tmp_path, drop=("VERIFY",))
    env["VERIFY"] = "verify.sh"  # an inherited value must not stand in for the recipe's
    result = _build(env, "--dry-run", recipe, "fake")
    assert result.returncode == 2
    assert "VERIFY" in result.stderr
    assert "backend_" not in _calls(tmp_path)


def test_recipe_bad_values_refused(tmp_path):
    for i, (key, value) in enumerate((("OS_FAMILY", "bsd"), ("KEEP_SSH", "maybe"),
                                      ("SETUP_PASSES", "0"), ("DISK_GB", "big"),
                                      ("SETUP", "missing.sh"), ("PAYLOAD_DIR", "nowhere"),
                                      ("PAYLOAD_DIR", "/etc"), ("SETUP", "../setup.sh"),
                                      ("SETUP", "it's.sh"), ("VERIFY", "/tmp/verify.sh"),
                                      ("LAB_VALUES", "maybe"), ("LAB_VALUES", "YES"))):
        env, recipe = _build_env(tmp_path / str(i), **{key: value})
        result = _build(env, "--dry-run", recipe, "fake")
        assert result.returncode == 2, (key, result.stderr)
        assert key in result.stderr, (key, result.stderr)


def test_usage_errors(tmp_path):
    env, recipe = _build_env(tmp_path)
    assert _build(env).returncode == 2
    assert _build(env, recipe).returncode == 2
    assert _build(env, "--bogus", recipe, "fake").returncode == 2
    result = _build(env, "--dry-run", recipe, "nosuch")
    assert result.returncode == 2
    assert "nosuch" in result.stderr
    assert _build(env, "--dry-run", recipe, "../fake").returncode == 2


def test_backend_config_missing_refused(tmp_path):
    env, recipe = _build_env(tmp_path)
    Path(env["IMAGE_BUILD_CONFIG"]).write_text("# nothing configured\n")
    result = _build(env, "--dry-run", recipe, "fake")
    assert result.returncode == 2
    assert "FAKE_REGION" in result.stderr
    assert "backend_start" not in _calls(tmp_path)
    env["IMAGE_BUILD_CONFIG"] = str(tmp_path / "absent.env")
    assert _build(env, "--dry-run", recipe, "fake").returncode == 2


def test_image_name_shape(tmp_path):
    env, recipe = _build_env(tmp_path)
    result = _build(env, "--dry-run", recipe, "fake")
    assert result.returncode == 0, result.stderr
    save = [l for l in _calls(tmp_path).splitlines() if l.startswith("backend_save ")]
    name = save[0].split(" ", 1)[1]
    assert re.fullmatch(r"example-lab-linux-[0-9a-f]{7}-[0-9]{12}", name), name
    assert len(name) <= 63
    for i, prefix in enumerate(("a" * 43, "Example-upper", "example_underscore")):
        env, recipe = _build_env(tmp_path / str(i), IMAGE_PREFIX=prefix)
        result = _build(env, "--dry-run", recipe, "fake")
        assert result.returncode == 2, prefix
        assert "backend_start" not in _calls(tmp_path / str(i))
    env, recipe = _build_env(tmp_path / "max", IMAGE_PREFIX="a" * 42)
    assert _build(env, "--dry-run", recipe, "fake").returncode == 0


def test_ttl_changes_expiry(tmp_path):
    def run_and_minutes(sub, ttl):
        env, recipe = _build_env(tmp_path / sub)
        if ttl is not None:
            env["IMAGE_BUILD_TTL_MINUTES"] = ttl
        result = _build(env, "--dry-run", recipe, "fake")
        assert result.returncode == 0, result.stderr
        start = [l for l in _calls(tmp_path / sub).splitlines() if l.startswith("backend_start ")][0]
        run_id, _base, _pub, expires = start.split(" ")[1:5]
        m = re.fullmatch(r"ib-([0-9]{12})-[0-9a-f]{16}", run_id)
        assert m, run_id
        began = datetime.strptime(m.group(1), "%Y%m%d%H%M")
        ends = datetime.strptime(expires.removeprefix("expires="), "%Y%m%d%H%M")
        return (ends - began).total_seconds() / 60
    assert run_and_minutes("default", None) == 240
    assert run_and_minutes("short", "60") == 60
    for i, bad in enumerate(("0", "abc", "-5", "08", "0060")):
        env, recipe = _build_env(tmp_path / f"bad{i}")
        env["IMAGE_BUILD_TTL_MINUTES"] = bad
        assert _build(env, "--dry-run", recipe, "fake").returncode == 2, bad


def test_windows_remote_commands(tmp_path):
    env, recipe = _build_env(tmp_path, "windows")
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path)
    ssh = _remote_commands(calls, "ssh")
    assert any(l.endswith(' powershell -NoProfile -ExecutionPolicy Bypass -File "C:\\image-build\\setup.ps1"')
               for l in ssh), ssh
    assert any(l.endswith(' powershell -NoProfile -ExecutionPolicy Bypass -File "C:\\image-build\\verify.ps1"')
               for l in ssh), ssh
    assert any(l.endswith(" powershell -NoProfile -ExecutionPolicy Bypass -File C:\\image-build\\seal_windows.ps1")
               for l in ssh), ssh
    scp = _remote_commands(calls, "scp")
    assert any(l.endswith(" Administrator@192.0.2.10:C:/image-build/payload.tgz") for l in scp), scp
    assert any(l.endswith(" Administrator@192.0.2.10:C:/image-build/expand_payload.ps1") for l in scp), scp
    assert any(l.endswith(" Administrator@192.0.2.10:C:/image-build/seal_windows.ps1") for l in scp), scp
    # tar.exe where Windows has it (Server 2019 and later), expand_payload.ps1 where it does not.
    extract = [l for l in ssh if "payload.tgz" in l and "-xzf" in l]
    assert len(extract) == 1, ssh
    assert ("if (Get-Command tar.exe -ErrorAction SilentlyContinue) "
            "{ tar.exe -xzf C:\\image-build\\payload.tgz -C C:\\image-build } "
            "else { & C:\\image-build\\expand_payload.ps1 -Archive C:\\image-build\\payload.tgz "
            "-Destination C:\\image-build }; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }") in extract[0], extract
    remove = [l for l in ssh if "Remove-Item" in l and "payload.tgz" in l]
    assert len(remove) == 1 and "Remove-Item -Force C:\\image-build\\expand_payload.ps1" in remove[0], ssh
    assert _events(calls, "setup.ps1", "verify.ps1", "seal_windows.ps1") == [
        "check_config", "resolve_base", "start", "upload", "setup", "verify", "seal", "save", "destroy"]
    assert "sudo" not in "".join(ssh)

    env, recipe = _build_env(tmp_path / "keep", "windows", KEEP_SSH="yes")
    assert _build(env, recipe, "fake").returncode == 0
    ssh = _remote_commands(_calls(tmp_path / "keep"))
    assert any(l.endswith(" -File C:\\image-build\\seal_windows.ps1 -KeepSsh") for l in ssh), ssh


def test_linux_remote_commands(tmp_path):
    env, recipe = _build_env(tmp_path)
    assert _build(env, recipe, "fake").returncode == 0
    calls = _calls(tmp_path)
    ssh = _remote_commands(calls)
    assert any(l.endswith(" builder@192.0.2.10 sudo bash -c 'cd /tmp/image-build && bash '\\''./setup.sh'\\'''")
               for l in ssh), ssh
    assert any(l.endswith(" builder@192.0.2.10 sudo bash /tmp/image-build/seal_linux.sh no") for l in ssh), ssh
    scp = _remote_commands(calls, "scp")
    assert any(l.endswith(" builder@192.0.2.10:/tmp/image-build/payload.tgz") for l in scp), scp
    assert any(f"{IMAGE_BUILD / 'seal_linux.sh'} builder@192.0.2.10:/tmp/image-build/seal_linux.sh" in l
               for l in scp), scp
    env, recipe = _build_env(tmp_path / "keep", KEEP_SSH="yes")
    assert _build(env, recipe, "fake").returncode == 0
    assert any(l.endswith(" sudo bash /tmp/image-build/seal_linux.sh yes")
               for l in _remote_commands(_calls(tmp_path / "keep")))


def test_payload_exclude(tmp_path):
    env, recipe = _build_env(tmp_path, PAYLOAD_EXCLUDE="packer *.iso")
    result = _build(env, "--dry-run", recipe, "fake")
    assert result.returncode == 0, result.stderr
    tar_line = [l for l in result.stderr.splitlines() if l.startswith("DRY-RUN: tar ")][0]
    assert "--exclude=packer" in tar_line.split()
    assert "--exclude=*.iso" in tar_line.split()
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    with tarfile.open(tmp_path / "sink" / "payload.tgz") as tar:
        names = {n.removeprefix("./") for n in tar.getnames()}
    assert "setup.sh" in names and "verify.sh" in names
    assert not any(n.startswith("packer") or n.endswith(".iso") for n in names), names


def test_per_run_key_removed(tmp_path):
    for sub, fail_on in (("pass", None), ("fail", "verify.sh")):
        env, recipe = _build_env(tmp_path / sub)
        if fail_on:
            env["FAKE_SSH_FAIL_ON"] = fail_on
        result = _build(env, recipe, "fake")
        assert result.returncode == (1 if fail_on else 0), result.stderr
        keygen = [l for l in _calls(tmp_path / sub).splitlines() if l.startswith("ssh-keygen ")]
        assert len(keygen) == 1 and "-t ed25519" in keygen[0] and "-N " in keygen[0]
        key = Path(keygen[0].split(" -f ")[1].split()[0])
        assert key.is_relative_to(tmp_path / sub / "tmp")
        assert not key.parent.exists()
        assert list((tmp_path / sub / "tmp").iterdir()) == []


def test_reap_destroys_each_leftover(tmp_path):
    env, _recipe = _build_env(tmp_path)
    env["FAKE_LEFTOVERS"] = "vm-old-1 vm-old-2"
    result = _build(env, "--reap", "fake")
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path)
    assert "backend_destroy_id vm-old-1" in calls
    assert "backend_destroy_id vm-old-2" in calls
    assert "fake-cloud destroy vm-old-1" in calls
    assert "fake-cloud destroy vm-old-2" in calls
    assert "backend_start" not in calls


def test_reap_of_an_incomplete_list(tmp_path):
    # The backend listed two leftovers, then failed (a node did not answer):
    # those two are reaped, and the exit code says the list was not complete.
    env, _ = _build_env(tmp_path)
    env["FAKE_LEFTOVERS"] = "vm-a vm-b"
    cloud = tmp_path / "bin" / "fake-cloud"
    cloud.write_text(cloud.read_text() + '[ "$1" != leftovers ] || exit 1\n')
    result = _build(env, "--reap", "fake")
    assert result.returncode == 1, result.stderr
    assert result.stdout.splitlines() == ["destroyed vm-a", "destroyed vm-b"]
    assert "the list of leftovers is not complete" in result.stderr

    # Nothing listed: nothing to go on.
    env.pop("FAKE_LEFTOVERS")
    result = _build(env, "--reap", "fake")
    assert result.returncode == 1 and result.stdout == ""
    assert "nothing was reaped" in result.stderr


def test_reap_dry_run_destroys_nothing(tmp_path):
    env, _recipe = _build_env(tmp_path)
    env["FAKE_LEFTOVERS"] = "vm-old-1 vm-old-2"
    result = _build(env, "--reap", "fake", "--dry-run")
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path)
    # The leftover listing is read live; nothing is destroyed.
    assert "fake-cloud leftovers" in calls
    assert "fake-cloud destroy" not in calls
    assert "vm-old-1" in result.stdout and "vm-old-2" in result.stdout
    assert "DRY-RUN: fake-cloud destroy vm-old-1" in result.stderr
    env["FAKE_LEFTOVERS"] = ""
    result = _build(env, "--dry-run", "--reap", "fake")
    assert result.returncode == 0, result.stderr
    assert "nothing to reap" in result.stderr


def test_payload_uploaded_again_when_reboot_cleared_tmp(tmp_path):
    # Ubuntu empties /tmp at boot: a setup that rebooted took the payload with it.
    env, recipe = _build_env(tmp_path, SETUP_PASSES="2")
    env.update(FAKE_SSH_FAIL_ON="test -d /tmp/image-build", FAKE_SSH_FAIL_RC="1")
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert _events(_calls(tmp_path), "setup.sh", "verify.sh", "seal_linux.sh") == [
        "check_config", "resolve_base", "start", "upload", "setup", "upload", "setup",
        "upload", "verify", "seal", "save", "destroy"]
    # A probe that cannot connect is a failure, not a missing payload.
    env2, recipe2 = _build_env(tmp_path / "down", SETUP_PASSES="2")
    env2.update(FAKE_SSH_FAIL_ON="test -d /tmp/image-build", FAKE_SSH_FAIL_RC="255")
    result = _build(env2, recipe2, "fake")
    assert result.returncode == 1
    assert "save" not in _events(_calls(tmp_path / "down"), "setup.sh", "verify.sh", "seal_linux.sh")


def _remote_lines(tmp_path: Path) -> list:
    """Each remote command line exactly as ssh received it."""
    log = tmp_path / "calls.log.remote"
    return log.read_text().split("\0")[:-1] if log.exists() else []


def test_script_paths_with_spaces_linux(tmp_path):
    env, recipe = _build_env(tmp_path, SETUP="my steps/set up.sh", VERIFY="check it.sh")
    payload = recipe.parent / "payload"
    (payload / "my steps").mkdir()
    (payload / "my steps" / "set up.sh").write_text('echo setup > "$MARKER_DIR/setup ran"\n')
    (payload / "check it.sh").write_text('echo verify > "$MARKER_DIR/verify ran"\n')
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    remote = _remote_lines(tmp_path)
    commands = [c for c in remote if "set up.sh" in c] + [c for c in remote if "check it.sh" in c]
    assert len(commands) == 2, remote
    # Run each line as the VM's login shell would, against the local payload.
    markers = tmp_path / "markers"
    markers.mkdir()
    for command in commands:
        assert command.startswith("sudo bash -c "), command
        local = command.removeprefix("sudo ").replace("/tmp/image-build", str(payload))
        ran = subprocess.run(["sh", "-c", local], env={**os.environ, "MARKER_DIR": str(markers)},
                             capture_output=True, text=True, timeout=30)
        assert ran.returncode == 0, (command, ran.stderr)
    assert (markers / "setup ran").read_text() == "setup\n"
    assert (markers / "verify ran").read_text() == "verify\n"


def test_script_paths_with_spaces_windows(tmp_path):
    env, recipe = _build_env(tmp_path, "windows", SETUP="my steps/set up.ps1", VERIFY="check it.ps1")
    payload = recipe.parent / "payload"
    (payload / "my steps").mkdir()
    (payload / "my steps" / "set up.ps1").write_text("Write-Output setup\n")
    (payload / "check it.ps1").write_text("Write-Output verify\n")
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    remote = _remote_lines(tmp_path)
    assert ('powershell -NoProfile -ExecutionPolicy Bypass -File "C:\\image-build\\my steps\\set up.ps1"'
            in remote), remote
    assert ('powershell -NoProfile -ExecutionPolicy Bypass -File "C:\\image-build\\check it.ps1"'
            in remote), remote


def test_reap_refuses_mismatched_tag(tmp_path):
    env, _recipe = _build_env(tmp_path)
    env.update(FAKE_LEFTOVERS="vm-old-1 vm-stranger", FAKE_UNTAGGED="vm-stranger")
    result = _build(env, "--reap", "fake")
    assert result.returncode == 1
    calls = _calls(tmp_path)
    assert "fake-cloud tag vm-stranger" in calls
    assert "fake-cloud destroy vm-stranger" not in calls
    assert "fake-cloud destroy vm-old-1" in calls
    assert "vm-stranger" in result.stderr
    result = _build(env, "--reap", "fake", "--dry-run")
    assert result.returncode == 1
    assert "DRY-RUN: fake-cloud destroy vm-old-1" in result.stderr
    assert "DRY-RUN: fake-cloud destroy vm-stranger" not in result.stderr


def test_backend_midway_failure_not_masked(tmp_path):
    # A backend step that fails, followed by steps that succeed, must still fail
    # the call: the core never runs a backend function where set -e is ignored.
    def run(sub, fn, *args):
        env, recipe = _build_env(tmp_path / sub)
        env.update(FAKE_MIDFAIL=fn, FAKE_LEFTOVERS="vm-old-1")
        result = _build(env, *[recipe if a == "RECIPE" else a for a in args])
        return result, _calls(tmp_path / sub)

    result, calls = run("check", "backend_check_config", "--dry-run", "RECIPE", "fake")
    assert result.returncode == 2
    assert "backend_resolve_base" not in calls

    result, calls = run("resolve", "backend_resolve_base", "RECIPE", "fake")
    assert result.returncode == 1
    assert "backend_start" not in calls

    result, calls = run("start", "backend_start", "RECIPE", "fake")
    assert result.returncode == 1
    steps = _events(calls, "setup.sh", "verify.sh", "seal_linux.sh")
    assert "upload" not in steps and "save" not in steps
    assert steps[-1] == "destroy"

    result, calls = run("save", "backend_save", "RECIPE", "fake")
    assert result.returncode == 1
    assert "fake-cloud save" not in calls
    assert _events(calls, "setup.sh", "verify.sh", "seal_linux.sh")[-1] == "destroy"
    assert not _build_log(tmp_path / "save").exists()
    assert result.stdout == ""

    result, calls = run("leftovers", "backend_leftovers", "--reap", "fake")
    assert result.returncode == 1
    assert "backend_destroy_id" not in calls

    result, calls = run("destroy_id", "backend_destroy_id", "--reap", "fake")
    assert result.returncode == 1
    assert "fake-cloud destroy" not in calls


# --- first-boot SSH race -----------------------------------------------------
# A Windows clone's sshd can answer once in its first seconds after boot and
# then fail the next connection with exit 255 (measured on Proxmox clones of
# base-ws2022). The core waits until SSH answers several times in a row, and
# retries only the idempotent payload-upload steps, only on exit 255.

UPLOAD_STEPS = {
    "linux": (("ssh", "mkdir -p /tmp/image-build"),
              ("scp", ":/tmp/image-build/payload.tgz"),
              ("ssh", "tar -xzf /tmp/image-build/payload.tgz"),
              ("ssh", "rm -f /tmp/image-build/payload.tgz")),
    "windows": (("ssh", "New-Item -ItemType Directory -Force -Path C:\\image-build"),
                ("scp", ":C:/image-build/payload.tgz"),
                ("scp", ":C:/image-build/expand_payload.ps1"),
                ("ssh", "tar.exe -xzf C:\\image-build\\payload.tgz"),
                ("ssh", "Remove-Item -Force C:\\image-build\\payload.tgz")),
}
SCRIPTS = {"linux": ("setup.sh", "verify.sh", "seal_linux.sh"),
           "windows": ("setup.ps1", "verify.ps1", "seal_windows.ps1")}
RETRY_LINE = "(exit 255); retrying"


def _fail(env: dict, tool: str, marker: str, rc: int, times=None) -> None:
    prefix = {"ssh": "FAKE_SSH", "scp": "FAKE_SCP"}[tool]
    env.update({f"{prefix}_FAIL_ON": marker, f"{prefix}_FAIL_RC": str(rc)})
    if times is not None:
        env[f"{prefix}_FAIL_TIMES"] = str(times)


def _matching(calls: str, tool: str, marker: str) -> list:
    return [l for l in _remote_commands(calls, tool) if marker in l]


def test_upload_step_retried_on_255(tmp_path):
    for os_family, steps in UPLOAD_STEPS.items():
        setup, verify, seal = SCRIPTS[os_family]
        for i, (tool, marker) in enumerate(steps):
            sub = tmp_path / f"{os_family}-{i}"
            env, recipe = _build_env(sub, os_family)
            _fail(env, tool, marker, 255, times=2)
            result = _build(env, recipe, "fake")
            assert result.returncode == 0, (marker, result.stderr)
            calls = _calls(sub)
            tries = _matching(calls, tool, marker)
            assert len(tries) == 3, (marker, tries)
            assert result.stderr.count(RETRY_LINE) == 2, result.stderr
            events = _events(calls, setup, verify, seal)
            assert [e for e in events if e != "upload"] == [
                "check_config", "resolve_base", "start", "setup", "verify", "seal", "save", "destroy"], events
            assert events.index("upload") < events.index("setup"), events
            if "tar" in marker:
                # A retried extract must find its archive again: it never
                # deletes the archive itself.
                assert all("rm -f" not in t and "Remove-Item" not in t for t in tries), tries


def test_upload_gives_up_after_deadline(tmp_path):
    for os_family, steps in UPLOAD_STEPS.items():
        setup, verify, seal = SCRIPTS[os_family]
        for i, (tool, marker) in enumerate(steps[:2]):
            sub = tmp_path / f"{os_family}-{i}"
            env, recipe = _build_env(sub, os_family)
            _fast_sleep(sub)
            _fail(env, tool, marker, 255)
            env["IMAGE_BUILD_SSH_WAIT_SECONDS"] = "2"
            started = time.monotonic()
            result = _build(env, recipe, "fake")
            assert result.returncode == 1, result.stderr
            assert time.monotonic() - started < 30
            assert "giving up" in result.stderr, result.stderr
            calls = _calls(sub)
            assert len(_matching(calls, tool, marker)) >= 2
            events = _events(calls, setup, verify, seal)
            assert "setup" not in events and "save" not in events, events
            assert events[-1] == "destroy", events


def test_upload_failure_other_than_255_not_retried(tmp_path):
    for os_family, steps in UPLOAD_STEPS.items():
        setup, verify, seal = SCRIPTS[os_family]
        for i, (tool, marker) in enumerate(steps):
            sub = tmp_path / f"{os_family}-{i}"
            env, recipe = _build_env(sub, os_family)
            # It would succeed if tried again.
            _fail(env, tool, marker, 1, times=1)
            result = _build(env, recipe, "fake")
            assert result.returncode == 1, result.stderr
            calls = _calls(sub)
            assert len(_matching(calls, tool, marker)) == 1, marker
            assert RETRY_LINE not in result.stderr
            assert "payload upload: " in result.stderr and "(exit 1)" in result.stderr, result.stderr
            events = _events(calls, setup, verify, seal)
            assert "setup" not in events and "save" not in events, events
            assert events[-1] == "destroy", events


def test_setup_verify_seal_never_retried(tmp_path):
    # The upload hits the race (and is retried once); a later exit 255 is not
    # retried. Setup, verify and seal are not idempotent.
    for os_family, steps in UPLOAD_STEPS.items():
        setup, verify, seal = SCRIPTS[os_family]
        (dir_tool, dir_marker), (scp_tool, scp_marker) = steps[0], steps[1]
        cases = [(f"ssh-{n}", ("ssh", s), (scp_tool, scp_marker))
                 for n, s in zip(("setup", "verify", "seal"), (setup, verify, seal))]
        # The copy of the seal script into the VM is part of the seal.
        cases.append(("scp-seal", ("scp", seal), (dir_tool, dir_marker)))
        for name, (tool, marker), (race_tool, race_marker) in cases:
            # No marker in the directory name: the key path is in every ssh line.
            sub = tmp_path / f"{os_family}-{name}"
            env, recipe = _build_env(sub, os_family)
            _fail(env, race_tool, race_marker, 255, times=1)
            _fail(env, tool, marker, 255)
            env["IMAGE_BUILD_SSH_WAIT_SECONDS"] = "2"
            result = _build(env, recipe, "fake")
            assert result.returncode == 1, (name, result.stderr)
            calls = _calls(sub)
            assert len(_matching(calls, race_tool, race_marker)) == 2, (name, calls)
            assert len(_matching(calls, tool, marker)) == 1, (name, _matching(calls, tool, marker))
            assert result.stderr.count(RETRY_LINE) == 1, (name, result.stderr)
            events = _events(calls, setup, verify, seal)
            assert "save" not in events and events[-1] == "destroy", (name, events)


def test_wait_ssh_needs_consecutive_successes(tmp_path):
    for os_family, steps in UPLOAD_STEPS.items():
        sub = tmp_path / os_family
        env, recipe = _build_env(sub, os_family)
        # Answers, drops, answers twice, drops, then stays up.
        env["FAKE_SSH_PROBES"] = "0 255 0 0 255 0 0 0"
        result = _build(env, recipe, "fake")
        assert result.returncode == 0, result.stderr
        remote = _remote_lines(sub)
        first_upload = next(i for i, c in enumerate(remote) if steps[0][1] in c)
        # The upload starts only after three answers in a row.
        assert remote[:first_upload] == ["exit 0"] * 8, remote
        assert "answered 3 times in a row" in result.stderr, result.stderr

    # Never three in a row: the build stops when the wait runs out.
    sub = tmp_path / "unstable"
    env, recipe = _build_env(sub, "windows")
    _fast_sleep(sub)
    env.update(FAKE_SSH_PROBES="0 0 255", IMAGE_BUILD_SSH_WAIT_SECONDS="2")
    result = _build(env, recipe, "fake")
    assert result.returncode == 1, result.stderr
    assert "no stable SSH" in result.stderr, result.stderr
    events = _events(_calls(sub), *SCRIPTS["windows"])
    assert "upload" not in events and "setup" not in events, events
    assert events[-1] == "destroy", events


def test_new_boot_needs_stable_ssh_before_next_pass(tmp_path):
    # After a reboot the VM answers with its new boot ID, then drops one
    # connection: the next pass starts only after three answers in a row.
    for os_family in ("linux", "windows"):
        setup, verify, _seal = SCRIPTS[os_family]
        sub = tmp_path / os_family
        env, recipe = _build_env(sub, os_family, SETUP_PASSES="2")
        _fail(env, "ssh", setup, 100, times=1)
        # Three for the first wait; then ok, fail, ok, ok, ok after the reboot.
        env["FAKE_SSH_PROBES"] = "0 0 0 0 255 0 0 0"
        result = _build(env, recipe, "fake")
        assert result.returncode == 0, result.stderr
        timeline = _timeline(sub)
        commands = [c for _b, c in timeline]
        setups = [i for i, c in enumerate(commands) if setup in c]
        assert len(setups) == 2, commands
        new_boot = next(i for i, (b, c) in enumerate(timeline) if b == "boot-2" and _is_boot_read(c))
        probes = [c for c in commands[new_boot + 1:setups[1]] if c == "exit 0"]
        assert probes == ["exit 0"] * 5, commands
        assert timeline[setups[1]][0] == "boot-2", timeline
        tail = result.stderr[result.stderr.index("the VM rebooted"):]
        assert "answered 1 time(s), then failed; counting again" in tail, result.stderr
        assert "answered 3 times in a row" in tail, result.stderr


def test_upload_retry_stops_at_build_expiry(tmp_path):
    # IMAGE_BUILD_SSH_WAIT_SECONDS outlasts the build's TTL: the retries stop
    # at the expiry, and no attempt starts after it.
    for os_family in ("linux", "windows"):
        setup, verify, seal = SCRIPTS[os_family]
        sub = tmp_path / os_family
        env, recipe = _build_env(sub, os_family)
        bin_dir = sub / "bin"
        # The clock reads 55 s into a minute, so a 1-minute TTL expires in 5 s.
        now = int(time.time())
        _tool(bin_dir, "date", 'if [ "$*" = "-u +%s" ]; then echo "$FAKE_NOW"; exit 0; fi\n'
                               'PATH=/usr/bin:/bin exec date "$@"\n')
        # Sleeps shorter than the 10 s poll (a clamped one) are real.
        _tool(bin_dir, "sleep", LOG_CALL + 'case "$1" in [0-9]) PATH=/usr/bin:/bin exec sleep "$1" ;; esac\n'
                                           'PATH=/usr/bin:/bin exec sleep 0.01\n')
        tool, marker = UPLOAD_STEPS[os_family][1]
        _fail(env, tool, marker, 255)
        env.update(FAKE_NOW=str(now - now % 60 + 55), IMAGE_BUILD_TTL_MINUTES="1",
                   IMAGE_BUILD_SSH_WAIT_SECONDS="30")
        started = time.monotonic()
        result = _build(env, recipe, "fake")
        assert result.returncode == 1, result.stderr
        assert time.monotonic() - started < 15, result.stderr
        assert "stopped at the build's expiry" in result.stderr, result.stderr
        assert "IMAGE_BUILD_TTL_MINUTES=1" in result.stderr, result.stderr
        calls = _calls(sub).splitlines()
        tries = [i for i, l in enumerate(calls) if l.startswith("scp ") and marker in l]
        assert len(tries) == 1, calls
        # The attempt's connect timeout and the sleep after it fit in what was left.
        timeout = int(re.search(r"ConnectTimeout=(\d+)", calls[tries[0]]).group(1))
        assert 1 <= timeout <= 5, calls[tries[0]]
        sleeps = [i for i, l in enumerate(calls) if l.startswith("sleep ")]
        assert int(calls[sleeps[-1]].split()[1]) <= 5, calls
        assert tries[-1] < sleeps[-1], calls
        events = _events("\n".join(calls), setup, verify, seal)
        assert "setup" not in events and events[-1] == "destroy", events


# --- LAB_VALUES: the per-deployment values receiver ---------------------------
# With LAB_VALUES=yes the core installs guest/lab-values (Linux) or
# guest/lab-values.ps1 (Windows) after the payload upload and before setup, so
# a setup can add the hook next to it, and the seal checks the installation.
# The receiver travels as the stdin of the one SSH command that installs it,
# never through a staging path. Unset or "no", the core sends no command of
# its own; the seal's removal of a stale values file is the one change every
# build gets (tests/test_lab_values.py).

# A text only the install command holds, per OS.
LAB_VALUES_INSTALL = {"linux": "d=\"$(mktemp -d)\"", "windows": "[Console]::In.ReadToEnd()"}
LAB_VALUES_SEAL = {"linux": " sudo bash /tmp/image-build/seal_linux.sh no lab-values",
                   "windows": " powershell -NoProfile -ExecutionPolicy Bypass -File C:\\image-build\\seal_windows.ps1 -LabValues"}
RECEIVER = {"linux": "lab-values", "windows": "lab-values.ps1"}


def _line_index(lines: list, tool: str, text: str) -> int:
    found = [i for i, line in enumerate(lines) if line.startswith(tool + " ") and text in line]
    assert len(found) == 1, (tool, text, lines)
    return found[0]


def test_lab_values_yes_installs_before_setup(tmp_path):
    for os_family in ("linux", "windows"):
        setup, verify, seal = SCRIPTS[os_family]
        sub = tmp_path / os_family
        env, recipe = _build_env(sub, os_family, LAB_VALUES="yes")
        stdin = sub / "install-stdin"
        env.update(FAKE_SSH_STDIN_ON=LAB_VALUES_INSTALL[os_family], FAKE_SSH_STDIN_TO=str(stdin))
        result = _build(env, recipe, "fake")
        assert result.returncode == 0, result.stderr
        lines = _calls(sub).splitlines()
        upload_done = _line_index(lines, *UPLOAD_STEPS[os_family][-1])
        install = _line_index(lines, "ssh", LAB_VALUES_INSTALL[os_family])
        first_setup = min(i for i, line in enumerate(lines) if line.startswith("ssh ") and setup in line)
        assert upload_done < install < first_setup, lines
        # Without -n: the receiver from this repo is the command's stdin.
        assert " -n " not in lines[install], lines[install]
        assert stdin.read_bytes() == (IMAGE_BUILD / "guest" / RECEIVER[os_family]).read_bytes()
        # No copy of the receiver goes anywhere a guest user could know.
        scp = [line.split(" ")[-2:] for line in lines if line.startswith("scp ")]
        assert not [s for s in scp if "/guest/" in s[0].replace("\\", "/") or "lab-values" in s[1].lower()], scp
        assert not [c for c in _remote_lines(sub) if "image-build-lab-values" in c], _remote_lines(sub)
        seal_line = lines[_line_index(lines, "ssh", seal)]
        assert seal_line.endswith(LAB_VALUES_SEAL[os_family]), seal_line
        assert _events("\n".join(lines), setup, verify, seal) == [
            "check_config", "resolve_base", "start", "upload", "setup", "verify", "seal", "save", "destroy"]


def test_lab_values_unset_is_no_and_sends_no_command(tmp_path):
    for os_family in ("linux", "windows"):
        runs = {}
        for value in (None, "no"):
            sub = tmp_path / f"{os_family}-{value}"
            env, recipe = _build_env(sub, os_family, **({} if value is None else {"LAB_VALUES": value}))
            result = _build(env, recipe, "fake")
            assert result.returncode == 0, result.stderr
            scp_targets = [line.rsplit(" ", 1)[1] for line in _remote_commands(_calls(sub), "scp")]
            runs[value] = (_remote_lines(sub), scp_targets, result.stderr)
        assert runs[None][:2] == runs["no"][:2]
        remote, scp_targets, stderr = runs[None]
        assert not [c for c in remote + scp_targets if "lab-values" in c.lower() or "LabValues" in c], remote
        assert not [c for c in remote if LAB_VALUES_INSTALL[os_family] in c], remote
        assert "LAB_VALUES" not in stderr
        seal = [c for c in remote if SCRIPTS[os_family][2] in c]
        assert seal == [{"linux": "sudo bash /tmp/image-build/seal_linux.sh no",
                         "windows": "powershell -NoProfile -ExecutionPolicy Bypass -File "
                                    "C:\\image-build\\seal_windows.ps1"}[os_family]], seal


def test_lab_values_dry_run_shows_the_install(tmp_path):
    for os_family in ("linux", "windows"):
        sub = tmp_path / os_family
        env, recipe = _build_env(sub, os_family, LAB_VALUES="yes")
        result = _build(env, "--dry-run", recipe, "fake")
        assert result.returncode == 0, result.stderr
        assert _remote_commands(_calls(sub), "ssh") == [] and _remote_commands(_calls(sub), "scp") == []
        assert "LAB_VALUES=yes" in result.stderr
        printed = [line for line in result.stderr.splitlines() if line.startswith("DRY-RUN: ")]
        assert [line for line in printed if line.startswith("DRY-RUN: ssh ") and LAB_VALUES_INSTALL[os_family] in line], printed
        assert [line for line in printed if line.endswith(LAB_VALUES_SEAL[os_family])], printed


def test_lab_values_install_retried_only_on_255(tmp_path):
    for os_family, marker in LAB_VALUES_INSTALL.items():
        setup, verify, seal = SCRIPTS[os_family]
        sub = tmp_path / f"{os_family}-retried"
        env, recipe = _build_env(sub, os_family, LAB_VALUES="yes")
        _fail(env, "ssh", marker, 255, times=2)
        result = _build(env, recipe, "fake")
        assert result.returncode == 0, (marker, result.stderr)
        assert len(_matching(_calls(sub), "ssh", marker)) == 3, marker

        sub = tmp_path / f"{os_family}-failed"
        env, recipe = _build_env(sub, os_family, LAB_VALUES="yes")
        _fail(env, "ssh", marker, 66, times=1)
        result = _build(env, recipe, "fake")
        assert result.returncode == 1, (marker, result.stderr)
        calls = _calls(sub)
        assert len(_matching(calls, "ssh", marker)) == 1, marker
        assert "(exit 66)" in result.stderr, result.stderr
        events = _events(calls, setup, verify, seal)
        assert "setup" not in events and "save" not in events and events[-1] == "destroy", events


def test_lab_values_install_command_installs_from_stdin(tmp_path):
    # The Linux install command, run here as the VM's root shell would (sudo
    # dropped), with the receiver as its stdin: it installs, and leaves no
    # staging directory behind.
    from tests.test_lab_values import FAKE_STAT, _system_modes
    env, recipe = _build_env(tmp_path, LAB_VALUES="yes")
    assert _build(env, recipe, "fake").returncode == 0
    command, = [c for c in _remote_lines(tmp_path) if LAB_VALUES_INSTALL["linux"] in c]
    assert command.startswith("sudo bash -c "), command
    root = tmp_path / "guest"
    (root / "etc").mkdir(parents=True)
    (root / "usr/local/sbin").mkdir(parents=True)
    _system_modes(root)
    bin_dir = tmp_path / "guest-bin"
    bin_dir.mkdir()
    _tool(bin_dir, "stat", FAKE_STAT)
    _tool(bin_dir, "chown", "exit 0\n")
    staging = tmp_path / "staging"
    staging.mkdir()
    receiver = IMAGE_BUILD / "guest" / "lab-values"
    with receiver.open("rb") as stdin:
        ran = subprocess.run(["sh", "-c", command.removeprefix("sudo ")], stdin=stdin,
                             env={**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "TMPDIR": str(staging),
                                  "LAB_VALUES_ROOT": str(root)},
                             capture_output=True, timeout=60)
    assert ran.returncode == 0, ran
    assert (root / "usr/local/sbin/lab-values").read_bytes() == receiver.read_bytes()
    assert (root / "etc/lab-playground").is_dir()
    assert list(staging.iterdir()) == []
