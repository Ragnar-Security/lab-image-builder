"""lab-values: the guest-side receiver a lab portal runs as root through the
QEMU guest agent, with one JSON document of per-deployment values (secrets
such as flags) on stdin. It must print nothing, accept only a complete,
well-formed document, write it where only root can read it, and exit 0 only
once the file is in place and the optional hook has succeeded.

The receiver runs for real against a temporary tree (LAB_VALUES_ROOT
prefixes every path). The tests do not run as root, so a fake `stat` on PATH
reports every path as root's, except those listed in FAKE_STAT_NOT_ROOT."""

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from tests.lab_values_cases import DOC, INVALID, VALID, padded
from tests.test_image_build import IMAGE_BUILD, _calls, _seal, _seal_env, _tool

LAB_VALUES = IMAGE_BUILD / "guest" / "lab-values"

# Every field after the owner comes from the real stat; the owner is 0 unless
# the path is listed (|-separated) in FAKE_STAT_NOT_ROOT. Unless LC_ALL is C,
# the type comes back translated, as a German locale prints it: whatever
# compares stat's type names must set the locale itself.
FAKE_STAT = (
    'out="$(PATH=/usr/bin:/bin LC_ALL=C stat "$@")" || exit\n'
    'for a in "$@"; do p="$a"; done\n'
    'case "|${FAKE_STAT_NOT_ROOT:-}|" in *"|$p|"*) owner=1000 ;; *) owner=0 ;; esac\n'
    'out="${out#*:}"\n'
    'if [ "${LC_ALL:-}" != C ]; then\n'
    '  case "$out" in *directory) out="${out%directory}Verzeichnis" ;; *"regular file") out="${out%regular file}'
    'regul\\303\\244re Datei" ;; esac\n'
    'fi\n'
    'printf "%s:%b\\n" "$owner" "$out"\n'
)
LOG_CALL = 'printf "%s %s\\n" "$(basename "$0")" "$*" >> "$CALL_LOG"\n'


def _system_modes(root: Path) -> None:
    """Give the directories above the receiver and its directory the modes a
    stock image has (0755), whatever the umask of the test run."""
    for rel in ("", "etc", "usr", "usr/local", "usr/local/sbin"):
        (root / rel).chmod(0o755)


def make_root(tmp_path: Path, hook: str = None) -> Path:
    """A guest after `lab-values install`: the receiver, its directory, and
    optionally the hook (an executable script)."""
    root = tmp_path / "root"
    values_dir = root / "etc" / "lab-playground"
    values_dir.mkdir(parents=True)
    values_dir.chmod(0o700)
    sbin = root / "usr" / "local" / "sbin"
    sbin.mkdir(parents=True)
    _system_modes(root)
    shutil.copyfile(LAB_VALUES, sbin / "lab-values")
    (sbin / "lab-values").chmod(0o755)
    if hook is not None:
        (values_dir / "on-values").write_text(hook)
        (values_dir / "on-values").chmod(0o755)
    return root


def _env(root: Path, **extra) -> dict:
    bin_dir = root.parent / "bin"
    if not bin_dir.exists():
        bin_dir.mkdir()
        _tool(bin_dir, "stat", FAKE_STAT)
        _tool(bin_dir, "chown", LOG_CALL)
    env = dict(os.environ)
    env.update(PATH=f"{bin_dir}:{os.environ['PATH']}", LAB_VALUES_ROOT=str(root),
               CALL_LOG=str(root.parent / "calls.log"))
    env.update(extra)
    # A value of None removes the variable.
    return {k: v for k, v in env.items() if v is not None}


def run_lab_values(root: Path, *args, stdin: bytes = b"", script: Path = None, **extra):
    """Run the installed receiver as the portal does (by its path, so its
    shebang counts), or `script` (the repo's copy) through bash."""
    command = ["bash", str(script)] if script else [str(root / "usr" / "local" / "sbin" / "lab-values")]
    return subprocess.run([*command, *args], input=stdin, env=_env(root, **extra),
                          capture_output=True, timeout=60)


def values_dir(root: Path) -> Path:
    return root / "etc" / "lab-playground"


def target(root: Path) -> Path:
    return values_dir(root) / "deployment.json"


def mode(path: Path) -> int:
    return path.stat().st_mode & 0o7777


def leftovers(root: Path) -> list:
    """Temporary files the receiver left in its directory."""
    return sorted(p.name for p in values_dir(root).iterdir() if p.name.startswith(".deployment.json"))


def assert_silent(result) -> None:
    assert result.stdout == b"" and result.stderr == b"", (result.stdout, result.stderr)


HOOK_COPY = '#!/bin/sh\ncp "$1" "$LAB_VALUES_ROOT/hook-saw"\n'


# --- receive: the success path ---------------------------------------------------

def test_receive_writes_0600_and_runs_hook_silently(tmp_path):
    root = make_root(tmp_path, hook='#!/bin/sh\ncp "$1" "$LAB_VALUES_ROOT/hook-saw"\n'
                                  'echo LEAK; echo LEAK >&2; ls /nonexistent\nexit 0\n')
    r = run_lab_values(root, "receive", stdin=DOC)
    assert r.returncode == 0
    assert_silent(r)
    assert target(root).read_bytes() == DOC
    assert mode(target(root)) == 0o600
    assert (root / "hook-saw").read_bytes() == DOC
    assert leftovers(root) == []


def test_receive_without_hook_exits_zero(tmp_path):
    root = make_root(tmp_path)
    r = run_lab_values(root, "receive", stdin=DOC)
    assert r.returncode == 0
    assert_silent(r)
    assert target(root).read_bytes() == DOC
    assert sorted(p.name for p in values_dir(root).iterdir()) == ["deployment.json"]


def test_receive_hook_gets_the_file_path_and_no_stdin(tmp_path):
    root = make_root(tmp_path, hook='#!/bin/sh\nprintf "%s|%s" "$1" "$(cat)" > "$LAB_VALUES_ROOT/hook-args"\n')
    r = run_lab_values(root, "receive", stdin=DOC)
    assert r.returncode == 0
    assert (root / "hook-args").read_text() == f"{target(root)}|"


def test_receive_replaces_the_file_by_rename(tmp_path):
    # A rename, never a write into the old file: a hard link to the old file
    # still holds the old document, and the new file is a new inode.
    root = make_root(tmp_path)
    old = b'{"schema":1,"deployment_id":"old","values":{}}'
    assert run_lab_values(root, "receive", stdin=old).returncode == 0
    os.link(target(root), values_dir(root) / "old-link")
    before = target(root).stat().st_ino
    r = run_lab_values(root, "receive", stdin=DOC)
    assert r.returncode == 0
    assert target(root).read_bytes() == DOC
    assert target(root).stat().st_ino != before
    assert (values_dir(root) / "old-link").read_bytes() == old


def test_receive_reads_input_to_eof(tmp_path):
    # The document arrives in pieces; the receiver waits for the end of input
    # instead of acting on the first read.
    root = make_root(tmp_path, hook=HOOK_COPY)
    proc = subprocess.Popen([str(root / "usr/local/sbin/lab-values"), "receive"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_env(root))
    for i in range(0, len(DOC), 9):
        proc.stdin.write(DOC[i:i + 9])
        proc.stdin.flush()
        time.sleep(0.05)
        assert proc.poll() is None
    proc.stdin.close()
    assert proc.wait(timeout=60) == 0
    assert proc.stdout.read() == b"" and proc.stderr.read() == b""
    assert target(root).read_bytes() == DOC
    assert (root / "hook-saw").read_bytes() == DOC


@pytest.mark.parametrize("name", sorted(VALID))
def test_receive_accepts_every_valid_document(tmp_path, name):
    root = make_root(tmp_path)
    r = run_lab_values(root, "receive", stdin=VALID[name])
    assert r.returncode == 0, name
    assert_silent(r)
    assert target(root).read_bytes() == VALID[name]


# --- receive: input it refuses (64) ---------------------------------------------

def test_receive_refuses_empty_and_over_4096_bytes(tmp_path):
    for i, (doc, code) in enumerate(((b"", 64), (padded(4097), 64), (padded(4096), 0),
                                     (padded(70000), 64))):
        root = make_root(tmp_path / str(i), hook=HOOK_COPY)
        r = run_lab_values(root, "receive", stdin=doc)
        assert r.returncode == code, len(doc)
        assert_silent(r)
        assert leftovers(root) == []
        if code:
            assert not target(root).exists() and not (root / "hook-saw").exists()
        else:
            assert target(root).read_bytes() == doc


@pytest.mark.parametrize("name", sorted(INVALID))
def test_receive_refuses_what_is_not_the_document(tmp_path, name):
    root = make_root(tmp_path, hook=HOOK_COPY)
    r = run_lab_values(root, "receive", stdin=INVALID[name])
    assert r.returncode == 64, name
    assert_silent(r)
    assert not target(root).exists()
    assert not (root / "hook-saw").exists()
    assert leftovers(root) == []


def test_receive_keeps_the_previous_file_when_input_is_refused(tmp_path):
    root = make_root(tmp_path)
    assert run_lab_values(root, "receive", stdin=DOC).returncode == 0
    r = run_lab_values(root, "receive", stdin=INVALID["truncated"])
    assert r.returncode == 64
    assert target(root).read_bytes() == DOC


def test_receive_usage_errors_exit_64_silently(tmp_path):
    root = make_root(tmp_path)
    r = run_lab_values(root, "receive", "extra", stdin=DOC)
    assert r.returncode == 64
    assert_silent(r)
    assert not target(root).exists()
    assert run_lab_values(root, stdin=DOC).returncode == 64
    assert run_lab_values(root, "bogus", stdin=DOC).returncode == 64
    assert not target(root).exists()


# --- receive: unsafe paths (66) --------------------------------------------------

def _unsafe(root: Path, setup: str) -> dict:
    """Make one path unsafe; returns extra environment for the run."""
    d = values_dir(root)
    hook = d / "on-values"
    if setup == "dir_symlink":
        real = root / "elsewhere"
        d.rename(real)
        d.symlink_to(real)
    elif setup == "dir_missing":
        shutil.rmtree(d)
    elif setup == "dir_mode_0755":
        d.chmod(0o755)
    elif setup == "dir_mode_0750":
        d.chmod(0o750)
    elif setup == "dir_not_root":
        return {"FAKE_STAT_NOT_ROOT": str(d)}
    elif setup == "etc_group_writable":
        (root / "etc").chmod(0o775)
    elif setup == "root_world_writable":
        root.chmod(0o777)
    elif setup == "sbin_world_writable":
        (root / "usr/local/sbin").chmod(0o777)
    elif setup == "receiver_not_root":
        return {"FAKE_STAT_NOT_ROOT": str(root / "usr/local/sbin/lab-values")}
    elif setup == "receiver_group_writable":
        (root / "usr/local/sbin/lab-values").chmod(0o775)
    elif setup == "target_symlink":
        (root / "decoy").write_text("decoy\n")
        (d / "deployment.json").symlink_to(root / "decoy")
    elif setup == "target_directory":
        (d / "deployment.json").mkdir()
    elif setup == "target_not_root":
        (d / "deployment.json").write_text("old\n")
        return {"FAKE_STAT_NOT_ROOT": str(d / "deployment.json")}
    elif setup == "hook_world_writable":
        hook.chmod(0o757)
    elif setup == "hook_group_writable":
        hook.chmod(0o775)
    elif setup == "hook_symlink":
        real = root / "real-hook"
        hook.rename(real)
        hook.symlink_to(real)
    elif setup == "hook_not_root":
        return {"FAKE_STAT_NOT_ROOT": str(hook)}
    elif setup == "hook_directory":
        hook.unlink()
        hook.mkdir()
    else:
        raise AssertionError(setup)
    return {}


UNSAFE = ["dir_symlink", "dir_missing", "dir_mode_0755", "dir_mode_0750", "dir_not_root",
          "etc_group_writable", "root_world_writable", "sbin_world_writable", "receiver_not_root",
          "receiver_group_writable", "target_symlink", "target_directory", "target_not_root",
          "hook_world_writable", "hook_group_writable", "hook_symlink", "hook_not_root", "hook_directory"]


@pytest.mark.parametrize("setup", UNSAFE)
def test_receive_refuses_unsafe_paths(tmp_path, setup):
    root = make_root(tmp_path, hook=HOOK_COPY)
    extra = _unsafe(root, setup)
    r = run_lab_values(root, "receive", stdin=DOC, **extra)
    assert r.returncode == 66, setup
    assert_silent(r)
    assert not (root / "hook-saw").exists()
    # Nothing was written anywhere: not the file, not a temporary, not through a link.
    assert DOC not in b"".join(p.read_bytes() for p in root.rglob("*") if p.is_file() and not p.is_symlink())
    check = run_lab_values(root, "check", **extra)
    assert check.returncode == 66, setup
    assert_silent(check)


def test_check_passes_on_a_clean_install(tmp_path):
    root = make_root(tmp_path, hook=HOOK_COPY)
    r = run_lab_values(root, "check")
    assert r.returncode == 0
    assert_silent(r)
    assert not (root / "hook-saw").exists()


# --- receive: write failure (73) and hook failure (65) ---------------------------

@pytest.mark.parametrize("tool", ["mktemp", "head", "sync", "mv"])
def test_receive_write_failure_exits_73(tmp_path, tool):
    root = make_root(tmp_path, hook=HOOK_COPY)
    env = _env(root)
    _tool(Path(env["PATH"].split(":")[0]), tool, 'echo "no space left on device" >&2; exit 1\n')
    r = run_lab_values(root, "receive", stdin=DOC)
    assert r.returncode == 73, tool
    assert_silent(r)
    assert not target(root).exists()
    assert leftovers(root) == []
    assert not (root / "hook-saw").exists()


@pytest.mark.parametrize("hook", [
    '#!/bin/sh\necho "secret F{x}"\nexit 3\n',
    '#!/bin/sh\necho "hook failed: $(cat "$1")" >&2\nexit 1\n',
    '#!/bin/sh\nkill -KILL $$\n',
    '#!/bin/sh\nset -e\nfalse\necho unreachable\n',
    "not executable",
], ids=["exit-3", "stderr-exit-1", "killed", "set-e", "not-executable"])
def test_receive_hook_failure_exits_65(tmp_path, hook):
    root = make_root(tmp_path, hook=hook)
    if hook == "not executable":
        (values_dir(root) / "on-values").chmod(0o644)
    r = run_lab_values(root, "receive", stdin=DOC)
    assert r.returncode == 65
    assert_silent(r)
    # The file is in place; the delivery as a whole failed.
    assert target(root).read_bytes() == DOC


@pytest.mark.parametrize("hook", [
    '#!/bin/sh\nrm -f "$1"\n',
    '#!/bin/sh\nmv "$1" "$1.moved"\n',
    '#!/bin/sh\nprintf x >> "$1"\n',
    '#!/bin/sh\nchmod 0644 "$1"\n',
    '#!/bin/sh\nrm -f "$1"; ln -s /etc/hostname "$1"\n',
], ids=["removed", "moved", "changed", "chmod-0644", "symlink"])
def test_receive_hook_that_disturbs_the_file_exits_65(tmp_path, hook):
    # Exit 0 means the delivered document is in place, after the hook too.
    root = make_root(tmp_path, hook=hook)
    r = run_lab_values(root, "receive", stdin=DOC)
    assert r.returncode == 65
    assert_silent(r)


def test_receive_reads_stat_in_the_c_locale(tmp_path):
    # A guest whose locale translates stat's type names (LANG set, LC_ALL
    # not) still delivers.
    root = make_root(tmp_path)
    r = run_lab_values(root, "receive", stdin=DOC, LANG="de_DE.UTF-8", LC_ALL=None)
    assert r.returncode == 0
    assert target(root).read_bytes() == DOC


# --- install ----------------------------------------------------------------------

def test_install_creates_the_receiver_and_its_directory(tmp_path):
    root = tmp_path / "root"
    (root / "etc").mkdir(parents=True)
    (root / "usr/local/sbin").mkdir(parents=True)
    _system_modes(root)
    r = run_lab_values(root, "install", script=LAB_VALUES)
    assert r.returncode == 0, r.stderr
    assert_silent(r)
    receiver = root / "usr/local/sbin/lab-values"
    assert receiver.read_bytes() == LAB_VALUES.read_bytes()
    assert mode(receiver) == 0o755
    assert values_dir(root).is_dir() and mode(values_dir(root)) == 0o700
    calls = (tmp_path / "calls.log").read_text().splitlines()
    assert f"chown 0:0 -- {values_dir(root)}" in calls
    assert any(c.startswith(f"chown 0:0 -- {root}/usr/local/sbin/.lab-values.") for c in calls), calls
    # The installed receiver works.
    assert run_lab_values(root, "receive", stdin=DOC).returncode == 0


def test_install_is_idempotent_and_removes_values(tmp_path):
    root = make_root(tmp_path)
    values_dir(root).chmod(0o755)
    (root / "usr/local/sbin/lab-values").write_text("old receiver\n")
    target(root).write_bytes(DOC)
    (values_dir(root) / ".deployment.json.abc123").write_bytes(DOC)
    (values_dir(root) / "on-values").write_text(HOOK_COPY)
    for _ in range(2):
        r = run_lab_values(root, "install", script=LAB_VALUES)
        assert r.returncode == 0, r.stderr
    assert mode(values_dir(root)) == 0o700
    assert (root / "usr/local/sbin/lab-values").read_bytes() == LAB_VALUES.read_bytes()
    assert sorted(p.name for p in values_dir(root).iterdir()) == ["on-values"]


@pytest.mark.parametrize("setup", ["dir_symlink", "receiver_symlink", "dir_is_file"])
def test_install_refuses_symlinks(tmp_path, setup):
    root = make_root(tmp_path)
    if setup == "dir_symlink":
        real = root / "elsewhere"
        values_dir(root).rename(real)
        values_dir(root).symlink_to(real)
    elif setup == "receiver_symlink":
        receiver = root / "usr/local/sbin/lab-values"
        receiver.unlink()
        receiver.symlink_to(root / "decoy")
    else:
        values_dir(root).rmdir()
        values_dir(root).write_text("")
    r = run_lab_values(root, "install", script=LAB_VALUES)
    assert r.returncode == 66, setup
    assert not (root / "decoy").exists()


# --- seal_linux.sh ----------------------------------------------------------------

def _sealed_values_env(tmp_path: Path, **values):
    """_seal_env's tree plus an installed receiver, its directory holding a
    values file and a temporary one, and the fake stat."""
    env = _seal_env(tmp_path)
    root = Path(env["SEAL_ROOT"])
    receiver = root / "usr/local/sbin/lab-values"
    receiver.parent.mkdir(parents=True)
    _system_modes(root)
    shutil.copyfile(LAB_VALUES, receiver)
    receiver.chmod(0o755)
    d = values_dir(root)
    d.mkdir()
    d.chmod(0o700)
    (d / "deployment.json").write_bytes(DOC)
    (d / ".deployment.json.Xy12Ab34Cd").write_bytes(DOC)
    (d / "on-values").write_text(HOOK_COPY)
    (d / "on-values").chmod(0o755)
    _tool(tmp_path / "bin", "stat", FAKE_STAT)
    env.update(values)
    return env, root


# Stands in for the receiver where the seal must refuse to run it.
MARKER_RECEIVER = '#!/bin/sh\ntouch "$LAB_VALUES_ROOT/receiver-ran"\nexit 0\n'


def _seal_lab_values(env: dict):
    return subprocess.run(["bash", str(IMAGE_BUILD / "seal_linux.sh"), "no", "lab-values"], env=env,
                          capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)


def test_seal_linux_removes_values_file_and_checks_modes(tmp_path):
    # Without lab-values: the file and its temporaries go, nothing is checked.
    env, root = _sealed_values_env(tmp_path / "plain")
    (root / "usr/local/sbin/lab-values").chmod(0o777)
    result = _seal(tmp_path / "plain", env, "no")
    assert result.returncode == 0, result.stderr
    assert sorted(p.name for p in values_dir(root).iterdir()) == ["on-values"]

    # With lab-values: the same, and the installation is checked.
    env, root = _sealed_values_env(tmp_path / "checked")
    result = _seal_lab_values(env)
    assert result.returncode == 0, result.stderr
    assert sorted(p.name for p in values_dir(root).iterdir()) == ["on-values"]


@pytest.mark.parametrize("setup", [
    "receiver_missing", "receiver_mode_0775", "receiver_mode_0700", "receiver_not_root", "receiver_symlink",
    "sbin_world_writable", "usr_local_symlink", "usr_group_writable", "etc_group_writable", "root_not_root",
    "dir_mode_0755", "dir_symlink", "hook_world_writable", "hook_not_root", "hook_not_executable", "hook_symlink"])
def test_seal_linux_lab_values_fails_on_a_bad_installation(tmp_path, setup):
    # The seal checks every path itself and never runs a receiver it has not
    # proven only root can change: here the receiver only leaves a marker.
    env, root = _sealed_values_env(tmp_path)
    receiver = root / "usr/local/sbin/lab-values"
    receiver.write_text(MARKER_RECEIVER)
    hook = values_dir(root) / "on-values"
    if setup == "receiver_missing":
        receiver.unlink()
    elif setup == "receiver_mode_0775":
        receiver.chmod(0o775)
    elif setup == "receiver_mode_0700":
        receiver.chmod(0o700)
    elif setup == "receiver_not_root":
        env["FAKE_STAT_NOT_ROOT"] = str(receiver)
    elif setup == "receiver_symlink":
        real = root / "real-receiver"
        receiver.rename(real)
        receiver.symlink_to(real)
    elif setup == "sbin_world_writable":
        receiver.parent.chmod(0o777)
    elif setup == "usr_local_symlink":
        real = root / "local-elsewhere"
        (root / "usr/local").rename(real)
        (root / "usr/local").symlink_to(real)
    elif setup == "usr_group_writable":
        (root / "usr").chmod(0o775)
    elif setup == "etc_group_writable":
        (root / "etc").chmod(0o775)
    elif setup == "root_not_root":
        env["FAKE_STAT_NOT_ROOT"] = str(root)
    elif setup == "dir_mode_0755":
        values_dir(root).chmod(0o755)
    elif setup == "dir_symlink":
        real = root / "elsewhere"
        values_dir(root).rename(real)
        values_dir(root).symlink_to(real)
    elif setup == "hook_world_writable":
        hook.chmod(0o757)
    elif setup == "hook_not_root":
        env["FAKE_STAT_NOT_ROOT"] = str(hook)
    elif setup == "hook_not_executable":
        hook.chmod(0o644)
    elif setup == "hook_symlink":
        real = root / "real-hook"
        hook.rename(real)
        hook.symlink_to(real)
    result = _seal_lab_values(env)
    assert result.returncode == 1, (setup, result.stderr)
    assert "sealed" not in result.stdout
    assert not (root / "receiver-ran").exists(), setup
    assert not (Path(env["SEAL_ROOT"]) / "receiver-ran").exists()


@pytest.mark.parametrize("setup", ["dir_symlink", "etc_symlink", "etc_group_writable", "dir_world_writable"])
def test_seal_linux_removes_nothing_through_an_unsafe_directory(tmp_path, setup):
    # With or without LAB_VALUES: a values directory reached through a
    # symlink, or one someone else can change, stops the seal before it
    # removes anything.
    env, root = _sealed_values_env(tmp_path)
    if setup == "dir_symlink":
        real = tmp_path / "outside"
        values_dir(root).rename(real)
        values_dir(root).symlink_to(real)
        kept = real / "deployment.json"
    elif setup == "etc_symlink":
        real = tmp_path / "outside-etc"
        (root / "etc").rename(real)
        (root / "etc").symlink_to(real)
        kept = real / "lab-playground/deployment.json"
    else:
        (root / "etc" if setup == "etc_group_writable" else values_dir(root)).chmod(
            0o775 if setup == "etc_group_writable" else 0o777)
        kept = target(root)
    result = _seal(tmp_path, env, "no")
    assert result.returncode == 1, (setup, result.stderr)
    assert "nothing is removed through it" in result.stderr, result.stderr
    assert kept.read_bytes() == DOC


def test_seal_linux_removes_a_symlink_named_like_the_file_but_not_its_target(tmp_path):
    env, root = _sealed_values_env(tmp_path)
    outside = tmp_path / "outside.json"
    outside.write_bytes(DOC)
    target(root).unlink()
    target(root).symlink_to(outside)
    result = _seal(tmp_path, env, "no")
    assert result.returncode == 0, result.stderr
    assert not target(root).is_symlink() and not target(root).exists()
    assert outside.read_bytes() == DOC


def test_seal_linux_fails_if_values_file_survives(tmp_path):
    env, root = _sealed_values_env(tmp_path)
    target(root).unlink()
    target(root).mkdir()
    (target(root) / "inner").write_text("x")
    result = _seal(tmp_path, env, "no")
    assert result.returncode == 1
    assert "deployment.json" in result.stderr
    assert "sealed" not in result.stdout
    # Never removed recursively.
    assert (target(root) / "inner").read_text() == "x"


def test_seal_linux_rejects_a_bad_second_argument(tmp_path):
    env = _seal_env(tmp_path)
    result = subprocess.run(["bash", str(IMAGE_BUILD / "seal_linux.sh"), "no", "values"], env=env,
                            capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    assert result.returncode == 2
    assert _calls(tmp_path) == ""

