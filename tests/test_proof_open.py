"""proof_open_linux.sh runs as root in a copy of a saved image, before anything
else touches the copy. It reports what the image should not have carried, then
opens SSH for the proof's own key, whatever it found: a finding must reach the
builder as text, not as an SSH timeout."""

import stat
import subprocess
from pathlib import Path

import pytest

from tests.test_image_build import IMAGE_BUILD, LOG_CALL, _calls, _seal_env, _tool

PROOF_OPEN = IMAGE_BUILD / "proof_open_linux.sh"
BUILD_KEY = "AAAAC3BUILD+key/0="
PROOF_KEY = "ssh-ed25519 AAAAC3PROOF ib-202612010100-fedcba9876543210"

# systemctl on the copy: a unit named in FAKE_ACTIVE or FAKE_ENABLED is on.
# `start` keeps a copy of the builder's authorized_keys as sshd would find it.
FAKE_SYSTEMCTL = LOG_CALL + (
    'for a in "$@"; do unit="$a"; done\n'
    'case "$1" in\n'
    '  is-active) case " ${FAKE_ACTIVE:-} " in *" $unit "*) exit 0 ;; esac; exit 3 ;;\n'
    '  is-enabled) case " ${FAKE_ENABLED:-} " in *" $unit "*) exit 0 ;; esac; exit 1 ;;\n'
    '  start) cp "$SEAL_ROOT/home/builder/.ssh/authorized_keys" "$CALL_LOG.keys-at-start" ;;\n'
    'esac\n'
)


def _image(tmp_path: Path, family: str = "debian") -> dict:
    """The tree a sealed image boots with: no payload, an empty key file, SSH
    turned off."""
    env = _seal_env(tmp_path, family)
    root = Path(env["SEAL_ROOT"])
    subprocess.run(["rm", "-rf", str(root / "tmp/image-build")], check=True)
    (root / "home/builder/.ssh/authorized_keys").write_text("")
    if family == "debian":
        (root / "etc/ssh/sshd_not_to_be_run").touch()
    bin_dir = tmp_path / "bin"
    _tool(bin_dir, "systemctl", FAKE_SYSTEMCTL)
    _tool(bin_dir, "chown", LOG_CALL)
    return env


def _open(env: dict, keep_ssh: str = "no"):
    return subprocess.run(["bash", str(PROOF_OPEN), BUILD_KEY, keep_ssh, PROOF_KEY], env=env,
                          capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)


def _result(env: dict) -> str:
    return (Path(env["SEAL_ROOT"]) / "run/image-proof/result").read_text()


def _keys(env: dict) -> str:
    return (Path(env["SEAL_ROOT"]) / "home/builder/.ssh/authorized_keys").read_text()


def _assert_ssh_opened(tmp_path: Path, env: dict, units=("ssh.service", "ssh.socket")) -> None:
    calls = _calls(tmp_path).splitlines()
    unmasked = [w for c in calls if c.startswith("systemctl unmask ") for w in c.split()[2:]]
    assert sorted(unmasked) == sorted(units), calls
    assert f"systemctl start {units[0]}" in calls, calls
    assert not (Path(env["SEAL_ROOT"]) / "etc/ssh/sshd_not_to_be_run").exists()
    assert _keys(env).splitlines()[-1] == PROOF_KEY
    # The key was there when sshd started.
    assert (tmp_path / "calls.log.keys-at-start").read_text() == _keys(env)


def test_clean_image_reports_ok_and_opens_ssh(tmp_path):
    env = _image(tmp_path)
    result = _open(env)
    assert result.returncode == 0, result.stderr
    assert _result(env) == "ok\n"
    _assert_ssh_opened(tmp_path, env)
    root = Path(env["SEAL_ROOT"])
    for path, mode in (("home/builder/.ssh", 0o700), ("home/builder/.ssh/authorized_keys", 0o600),
                       ("run/image-proof", 0o700), ("run/image-proof/result", 0o600)):
        assert stat.S_IMODE((root / path).stat().st_mode) == mode, path
    assert f"chown -R builder: {root}/home/builder/.ssh" in _calls(tmp_path)


def _leave_payload(root: Path, env: dict) -> None:
    (root / "tmp/image-build").mkdir()


def _leave_values(root: Path, env: dict) -> None:
    (root / "etc/lab-playground").mkdir()
    (root / "etc/lab-playground/deployment.json").write_text("{}")


def _leave_key(home: str, comment: str = " ib-202612010000-0123456789abcdef"):
    def leave(root: Path, env: dict) -> None:
        (root / home / ".ssh").mkdir(parents=True, exist_ok=True)
        # No newline at the end: the proof's key must still get its own line.
        (root / home / ".ssh/authorized_keys").write_text(f"ssh-ed25519 {BUILD_KEY}{comment}")
    return leave


def _leave_ssh(state: str, unit: str):
    def leave(root: Path, env: dict) -> None:
        env[state] = unit
    return leave


@pytest.mark.parametrize("leave, finding", [
    (_leave_payload, "build payload present"),
    (_leave_key("root"), "build key present"),
    (_leave_key("home/other"), "build key present"),
    (_leave_key("home/builder"), "build key present"),
    (_leave_key("root", ""), "build key present"),
    (_leave_key("root", " me@laptop"), "build key present"),
    (_leave_values, "deployment values present"),
    (_leave_ssh("FAKE_ACTIVE", "ssh.service"), "ssh is on"),
    (_leave_ssh("FAKE_ENABLED", "ssh.service"), "ssh is on"),
    (_leave_ssh("FAKE_ENABLED", "ssh.socket"), "ssh is on"),
], ids=["payload", "root-key", "home-key", "builder-key", "no-comment", "other-comment", "values", "active", "enabled", "socket"])
def test_each_leftover_is_named(tmp_path, leave, finding):
    env = _image(tmp_path)
    leave(Path(env["SEAL_ROOT"]), env)
    result = _open(env)
    assert result.returncode == 0, result.stderr
    assert _result(env) == f"failed\n{finding}\n"
    _assert_ssh_opened(tmp_path, env)


def test_another_key_is_not_the_build_key(tmp_path):
    env = _image(tmp_path)
    keys = Path(env["SEAL_ROOT"]) / "home/other/.ssh/authorized_keys"
    keys.parent.mkdir()
    # Base64 is case-sensitive.
    keys.write_text(f"ssh-ed25519 AAAAC3LAB student@lab\nssh-ed25519 {BUILD_KEY.swapcase()} other@lab\n")
    assert _open(env).returncode == 0
    assert _result(env) == "ok\n"


def test_rhel_unit_names(tmp_path):
    env = _image(tmp_path, "rhel")
    result = _open(env)
    assert result.returncode == 0, result.stderr
    assert _result(env) == "ok\n"
    _assert_ssh_opened(tmp_path, env, ("sshd.service", "sshd.socket"))

    env = _image(tmp_path / "on", "rhel")
    env["FAKE_ENABLED"] = "sshd.socket"
    assert _open(env).returncode == 0
    assert _result(env) == "failed\nssh is on\n"


def test_keep_ssh_yes_ignores_running_ssh(tmp_path):
    # Such an image starts sshd itself. Starting it here would hide an image
    # whose sshd does not come up.
    env = _image(tmp_path)
    env.update(FAKE_ACTIVE="ssh.service", FAKE_ENABLED="ssh.service")
    result = _open(env, "yes")
    assert result.returncode == 0, result.stderr
    assert _result(env) == "ok\n"
    assert _keys(env).splitlines()[-1] == PROOF_KEY
    assert "systemctl" not in _calls(tmp_path)


def test_findings_precede_changes(tmp_path):
    # From the first change on, SSH counts as on: a check that ran after it
    # would report the script's own work.
    env = _image(tmp_path)
    _tool(tmp_path / "bin", "systemctl", FAKE_SYSTEMCTL.replace(
        'case "$1" in\n',
        'on="$CALL_LOG.changed"\n'
        'case "$1" in\n'
        '  is-active|is-enabled) [ ! -e "$on" ] || exit 0 ;;\n'
        '  unmask) : > "$on"; cp "$SEAL_ROOT/run/image-proof/result" "$CALL_LOG.result-at-change" ;;\n'
        'esac\n'
        'case "$1" in\n', 1))
    result = _open(env)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "calls.log.changed").exists()
    assert _result(env) == "ok\n"
    # Written by then, too.
    assert (tmp_path / "calls.log.result-at-change").read_text() == "ok\n"


def test_failure_to_start_ssh_is_a_failure(tmp_path):
    env = _image(tmp_path)
    _tool(tmp_path / "bin", "systemctl", FAKE_SYSTEMCTL + '[ "$1" != start ] || exit 1\n')
    assert _open(env).returncode == 1
    assert _result(env) == "ok\n"


def test_bad_arguments_change_nothing(tmp_path):
    env = _image(tmp_path)
    for args in ((), (BUILD_KEY, "maybe", PROOF_KEY), ("", "no", PROOF_KEY), (BUILD_KEY, "no", "")):
        result = subprocess.run(["bash", str(PROOF_OPEN), *args], env=env, capture_output=True, text=True,
                                timeout=60, stdin=subprocess.DEVNULL)
        assert result.returncode == 2, (args, result.stderr)
    assert _calls(tmp_path) == "" and _keys(env) == ""
