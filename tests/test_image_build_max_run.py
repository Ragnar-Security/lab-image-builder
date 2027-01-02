"""A cloud build VM ends by itself, whatever becomes of its builder, and --reap
deletes what is left where it cannot.

The guest part runs for real: the script that the AWS launch data holds is taken
out of a build's user data and run against a temporary root, with fakes for the
metadata service, the clock, systemctl and shutdown."""

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.test_image_build import _build, _calls, _seal, _seal_env, _tool
from tests.test_image_build_aws import INSTANCE, _aws_env, _only, _ops
from tests.test_image_build_gcp import _create_call, _gcp_env

ENVS = {"aws": _aws_env, "gcp": _gcp_env}
both_clouds = pytest.mark.parametrize("backend", ["aws", "gcp"])
DEFAULT_MINUTES = 315


def _limit_minutes(tmp_path: Path, backend: str) -> int:
    """How long after its start the build's VM ends by itself."""
    if backend == "gcp":
        return int(re.search(r" --max-run-duration (\d+)m ", _create_call(_calls(tmp_path))).group(1))
    deadline = re.search(r'image-build-max-run, arm, "(\d+)"\]', _only(tmp_path, "run-instances")["user_data"])
    return round((int(deadline.group(1)) - time.time()) / 60)


# --- the setting ------------------------------------------------------------------


@both_clouds
def test_limit_leaves_time_for_the_build_and_its_save(tmp_path, backend):
    for name, extra, minutes in (("default", {}, DEFAULT_MINUTES),
                                 ("longer-build", {"IMAGE_BUILD_TTL_MINUTES": "600"}, 675),
                                 ("set", {"IMAGE_BUILD_MAX_RUN_MINUTES": "400"}, 400)):
        env, recipe = ENVS[backend](tmp_path / name)
        env.update(extra)
        result = _build(env, recipe, backend)
        assert result.returncode == 0, result.stderr
        assert _limit_minutes(tmp_path / name, backend) == minutes, name
        assert f"at the latest {minutes} minutes after its start" in result.stderr, result.stderr


@both_clouds
@pytest.mark.parametrize("ttl, too_short, enough", [("240", "299", "300"), ("600", "300", "660")])
def test_limit_that_would_end_a_build_early_is_refused(tmp_path, backend, ttl, too_short, enough):
    env, recipe = ENVS[backend](tmp_path)
    env.update(IMAGE_BUILD_TTL_MINUTES=ttl, IMAGE_BUILD_MAX_RUN_MINUTES=too_short)
    for args in (("--check",), ()):
        result = _build(env, *args, recipe, backend)
        assert result.returncode == 2, (args, result.stderr)
        assert f"IMAGE_BUILD_MAX_RUN_MINUTES={too_short} is too short" in result.stderr, result.stderr
        assert f"at least {enough}" in result.stderr, result.stderr
        assert "run-instances" not in _calls(tmp_path) and "instances create" not in _calls(tmp_path)
    env["IMAGE_BUILD_MAX_RUN_MINUTES"] = enough
    result = _build(env, "--check", recipe, backend)
    assert result.returncode == 0, result.stderr


@both_clouds
def test_limit_must_be_a_number(tmp_path, backend):
    env, recipe = ENVS[backend](tmp_path)
    env["IMAGE_BUILD_MAX_RUN_MINUTES"] = "6h"
    result = _build(env, "--check", recipe, backend)
    assert result.returncode == 2
    assert "IMAGE_BUILD_MAX_RUN_MINUTES must be a positive integer" in result.stderr, result.stderr


NOTE = "AWS does not end a Windows build VM by itself"


@pytest.mark.parametrize("args", [("--check",), ()], ids=["check", "build"])
def test_windows_on_aws_says_that_nothing_ends_the_vm(tmp_path, args):
    env, recipe = _aws_env(tmp_path / "windows", "windows", DISK_GB="40")
    result = _build(env, *args, recipe, "aws")
    assert result.returncode == 0, result.stderr
    notes = [line for line in result.stderr.splitlines() if NOTE in line]
    assert len(notes) == 1 and "--reap aws" in notes[0], result.stderr
    if not args:
        assert result.stderr.index(NOTE) < result.stderr.index("build VM i-"), result.stderr
    for name, (env, recipe), backend in (("linux", _aws_env(tmp_path / "linux"), "aws"),
                                         ("gcp", _gcp_env(tmp_path / "gcp", "windows"), "gcp")):
        result = _build(env, *args, recipe, backend)
        assert result.returncode == 0, result.stderr
        assert NOTE not in result.stderr, name


# --- the timer in an AWS build VM ----------------------------------------------------

# The metadata service, which knows the real time. It sends its answer's headers
# only when asked to.
FAKE_CURL = r'''[ -z "${IMDS_DOWN:-}" ] || exit 7
case "$*" in
  *" --include "*) printf 'HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nDate: %s\r\nServer: EC2ws\r\n\r\n' \
    "$(LC_ALL=C /bin/date -u -d "@$REAL_NOW" '+%a, %d %b %Y %H:%M:%S GMT')" ;;
esac
case "$*" in
  */api/token) printf token ;;
  */meta-data/instance-id) printf %s "$INSTANCE_ID" ;;
  *) echo "fake curl: unexpected: $*" >&2; exit 22 ;;
esac
'''
# What reads the clock, or counts from it, gets the guest's. Any other date is only
# converted.
FAKE_DATE = r'''case "$*" in
  "-u +"*) exec /bin/date -u -d "@$GUEST_NOW" "$2" ;;
  "-u -d +"*) exec /bin/date -u -d "$(/bin/date -u -d "@$GUEST_NOW" '+%F %T') UTC ${3#+}" "$4" ;;
esac
exec /bin/date "$@"
'''
# A unit is enabled and active while its file is there.
FAKE_SYSTEMCTL = r'''for unit in "$@"; do :; done
case "$1" in
  is-enabled|is-active) [ -f "$GUEST_ROOT/etc/systemd/system/$unit" ] ;;
esac
'''


class _Guest:
    """The disk, the clocks and the launch data of a build VM."""

    def __init__(self, tmp_path: Path):
        env, recipe = _aws_env(tmp_path / "build")
        self.now = int(time.time())
        result = _build(env, recipe, "aws")
        assert result.returncode == 0, result.stderr
        user_data = _only(tmp_path / "build", "run-instances")["user_data"]
        found = re.search(r"  - path: (\S+)\n    permissions: '0755'\n    content: \|\n((?: {6}.*\n)+)"
                          r"runcmd:\n  - \[(.*)\]\n", user_data)
        assert found, user_data
        self.root = tmp_path / "guest"
        for rel in ("etc/systemd/system", "usr/local/sbin", "var/lib", "run", "proc"):
            (self.root / rel).mkdir(parents=True)
        self.bin = tmp_path / "guest-bin"
        self.bin.mkdir()
        self.ended = tmp_path / "ended"
        for name, body in (("curl", FAKE_CURL), ("date", FAKE_DATE), ("systemctl", FAKE_SYSTEMCTL),
                           ("shutdown", f"touch '{self.ended}'\n")):
            _tool(self.bin, name, body)
        self.script = self._in_root(found.group(1))
        self.content = self._in_root(re.sub(r"(?m)^ {6}", "", found.group(2)))
        self.arm_args = [arg.strip('"') for arg in found.group(3).split(", ")][1:]
        self.instance = INSTANCE
        self.booted = self.now
        self.clock_step = 0
        self.imds_down = False

    def _in_root(self, text: str) -> str:
        return re.sub(r"(?<![\w.])/(etc/systemd|usr/local/sbin|var/lib|run/|proc/)", rf"{self.root}/\1", text)

    def _run(self, *args) -> int:
        (self.root / "proc/uptime").write_text(f"{self.now - self.booted}.42 99.00\n")
        env = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}", GUEST_ROOT=str(self.root),
                   REAL_NOW=str(self.now), GUEST_NOW=str(self.now + self.clock_step),
                   INSTANCE_ID=self.instance, IMDS_DOWN="1" if self.imds_down else "")
        return subprocess.run(["sh", self.script, *args], env=env, timeout=30, stdin=subprocess.DEVNULL).returncode

    def launch_data(self, seconds_ago: int = 0) -> None:
        """What cloud-init does at an instance's first boot, and again after a
        `cloud-init clean`. The VM was launched `seconds_ago` earlier than the build's."""
        Path(self.script).write_text(self.content)
        Path(self.script).chmod(0o755)
        args = [str(int(arg) - seconds_ago) if arg.isdigit() else arg for arg in self.arm_args]
        assert self._run(*args) == 0
        assert self._run("check") == 0

    def wait(self, minutes: int) -> None:
        self.now += minutes * 60

    def reboot(self) -> None:
        shutil.rmtree(self.root / "run")
        (self.root / "run").mkdir()
        self.booted = self.now

    def ends(self) -> bool:
        """Whether the timer's next run ends the VM."""
        self._run("tick")
        return self.ended.exists()

    def files(self) -> dict:
        return {str(path.relative_to(self.root)): path.read_bytes()
                for path in self.root.rglob("*") if path.is_file() and "proc" not in path.parts}


def test_limit_does_not_move_with_the_guest_clock(tmp_path):
    guest = _Guest(tmp_path)
    guest.launch_data()
    guest.clock_step = 86400
    guest.wait(1)
    assert not guest.ends()
    guest.clock_step = -86400
    guest.wait(DEFAULT_MINUTES - 3)
    assert not guest.ends()
    guest.wait(3)
    assert guest.ends()


def test_limit_counts_on_after_a_reboot(tmp_path):
    guest = _Guest(tmp_path)
    guest.launch_data()
    guest.wait(200)
    guest.reboot()
    guest.clock_step = 86400
    # Early in a boot the metadata service may not answer yet.
    guest.imds_down = True
    assert not guest.ends()
    guest.imds_down = False
    assert not guest.ends()
    guest.wait(DEFAULT_MINUTES - 200 - 2)
    assert not guest.ends()
    guest.wait(3)
    assert guest.ends()


def test_arming_again_keeps_the_first_deadline(tmp_path):
    # The seal removed the timer and ran `cloud-init clean`. If somebody starts the
    # stopped VM of a killed builder, it runs the launch data a second time.
    guest = _Guest(tmp_path)
    guest.launch_data()
    guest.wait(DEFAULT_MINUTES - 15)
    for path in sorted(guest.root.rglob("image-build*"), reverse=True):
        shutil.rmtree(path) if path.is_dir() else path.unlink(missing_ok=True)
    guest.reboot()
    guest.launch_data()
    assert not guest.ends()
    guest.wait(16)
    assert guest.ends()


def test_inherited_timer_changes_nothing_and_ends_nothing(tmp_path):
    # An image made by hand of a build VM that was kept still has its timer.
    days = 10 * 86400
    guest = _Guest(tmp_path)
    guest.now -= days
    guest.booted = guest.now
    guest.launch_data(seconds_ago=days)
    guest.now += days
    guest.instance = "i-0aaaaaaaaaaaaaaaa"
    guest.reboot()
    before = guest.files()
    assert not guest.ends()
    assert guest.files() == before
    # A build from that image arms its own on top, and the old deadline is gone.
    guest.launch_data()
    assert not guest.ends()
    guest.wait(DEFAULT_MINUTES + 1)
    assert guest.ends()


def _sealed_build_vm(tmp_path: Path):
    """The seal's test root, with an armed timer in it."""
    guest = _Guest(tmp_path)
    guest.launch_data()
    env = _seal_env(tmp_path / "seal")
    shutil.copytree(guest.root, env["SEAL_ROOT"], dirs_exist_ok=True)
    return env, Path(env["SEAL_ROOT"])


def test_image_has_no_timer(tmp_path):
    env, root = _sealed_build_vm(tmp_path)
    assert list(root.glob("etc/systemd/system/image-build*.timer"))
    result = _seal(tmp_path, env, "no")
    assert result.returncode == 0, result.stderr
    assert [str(path) for path in root.rglob("image-build*")] == []
    assert "systemctl disable --now image-build-max-run.timer" in _calls(tmp_path / "seal")


def test_seal_fails_if_the_timer_survives(tmp_path):
    env, _root = _sealed_build_vm(tmp_path)
    _tool(tmp_path / "seal/bin", "rm",
          'case "$*" in *image-build-max-run*) exit 0 ;; esac\nPATH=/usr/bin:/bin exec rm "$@"\n')
    result = _seal(tmp_path, env, "no")
    assert result.returncode == 1, result.stderr
    assert "image-build-max-run.timer still exists" in result.stderr, result.stderr


# --- a builder that was killed --------------------------------------------------------

# Runs the fake CLI it stands in front of, then kills the builder that called it,
# which gets no chance to clean up.
KILLER = r'''#!@PYTHON@
import os, subprocess, sys

done = subprocess.run(["@REAL@", *sys.argv[1:]])
if os.environ["KILL_BUILDER_AFTER"] in " ".join(sys.argv[1:]):
    pid, builders = os.getppid(), []
    while pid > 1:
        with open("/proc/%d/cmdline" % pid) as f:
            argv = f.read().split("\0")
        if argv[0] == "bash" and argv[1].endswith("/build_image.sh"):
            builders.append(pid)
        with open("/proc/%d/stat" % pid) as f:
            pid = int(f.read().rpartition(")")[2].split()[1])
    for pid in reversed(builders):
        os.kill(pid, 9)
sys.exit(done.returncode)
'''


def _killed_build(tmp_path: Path, backend: str, after: str) -> dict:
    env, recipe = ENVS[backend](tmp_path)
    cli = tmp_path / "bin" / {"aws": "aws", "gcp": "gcloud"}[backend]
    real = cli.rename(cli.with_name("real-cli"))
    cli.write_text(KILLER.replace("@PYTHON@", sys.executable).replace("@REAL@", str(real)))
    cli.chmod(0o755)
    result = _build(dict(env, KILL_BUILDER_AFTER=after), recipe, backend)
    assert result.returncode == -9, result.stderr
    return dict(env, KILL_BUILDER_AFTER="nothing")


def _expire(state: Path) -> None:
    world = json.loads(state.read_text())
    for instance in world["instances"].values():
        instance.get("tags", instance.get("labels"))["image-build-expires"] = "202601010400"
    state.write_text(json.dumps(world))


@pytest.mark.parametrize("after, left", [("ec2 run-instances", "running"),
                                         ("ec2 stop-instances --region", "stopping"),
                                         ("ec2 create-image", "stopped")],
                         ids=["before-the-timer", "during-the-stop", "during-the-save"])
def test_reap_deletes_an_aws_vm_without_a_timer(tmp_path, after, left):
    env = _killed_build(tmp_path, "aws", after)
    state = Path(env["FAKE_AWS_STATE"])
    assert json.loads(state.read_text())["instances"][INSTANCE]["state"] == left
    # Not before its expiry: until then, a build may still be using it.
    result = _build(env, "--reap", "aws")
    assert result.returncode == 0 and "nothing to reap" in result.stderr, result.stderr
    _expire(state)
    result = _build(env, "--reap", "aws")
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"destroyed {INSTANCE}\n"
    assert json.loads(state.read_text())["instances"][INSTANCE]["state"] == "terminated"
    assert _ops(tmp_path)[-1] == "wait instance-terminated"


@pytest.mark.parametrize("after", ["instances stop", "images create"])
def test_reap_deletes_a_stopped_gcp_vm_and_its_disk(tmp_path, after):
    env = _killed_build(tmp_path, "gcp", after)
    state = Path(env["GCP_STATE"])
    world = json.loads(state.read_text())
    assert [instance["status"] for instance in world["instances"].values()] == ["TERMINATED"]
    assert len(world["disks"]) == 1
    _expire(state)
    result = _build(env, "--reap", "gcp")
    assert result.returncode == 0, result.stderr
    assert re.fullmatch(r"destroyed us-east1-b/ib-\S+\n", result.stdout), result.stdout
    world = json.loads(state.read_text())
    assert world["instances"] == {} and world["disks"] == {}
