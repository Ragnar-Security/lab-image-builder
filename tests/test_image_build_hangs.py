"""A read that never answers must not keep the build VM alive. On each backend, a
read made once the build VM exists hangs, and the signal reaches only
build_image.sh, not the command it runs: the exit trap must run at once and
destroy the VM. The backends and their fakes are those of the per-backend
tests."""

import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

from tests.test_image_build import BUILD, SIGNAL_RC, _build_env, _keep_env, _still_running, _wait_for
from tests.test_image_build_aws import INSTANCE, _aws_env
from tests.test_image_build_azure import _azure_env
from tests.test_image_build_gcp import _gcp_env
from tests.test_image_build_proxmox import _cluster, _pve_env


def _json(path: Path) -> dict:
    return json.loads(path.read_text())


# backend: (its environment, the tool that hangs, what the hanging read has on
# its command line, whether the build VM still exists)
BACKENDS = {
    "proxmox": (lambda tmp: _pve_env(tmp, _cluster()), "ssh", "network-get-interfaces",
                lambda tmp: "8000" in _json(tmp / "pve-state.json")["guests"]),
    "aws": (_aws_env, "aws", "PublicIpAddress",
            lambda tmp: _json(tmp / "aws-world.json")["instances"][INSTANCE]["state"] != "terminated"),
    "gcp": (_gcp_env, "gcloud", "natIP",
            lambda tmp: _json(tmp / "gcp-state.json")["instances"] != {}),
    "azure": (_azure_env, "az", "publicIps",
              lambda tmp: _json(tmp / "az-state.json")["groups"] != {}),
}


def _hang(tmp_path: Path, env: dict, tool: str, text: str) -> dict:
    """The environment in which a `tool` call with `text` in it hangs, once it
    has marked tmp_path/hung."""
    bin_dir = tmp_path / "hang"
    bin_dir.mkdir()
    wrapper = bin_dir / tool
    wrapper.write_text(f'''#!/bin/sh
case "$*" in *{text}*) : > "{tmp_path}/hung"; PATH=/usr/bin:/bin exec sleep 30 ;; esac
exec "{shutil.which(tool, path=env["PATH"])}" "$@"
''')
    wrapper.chmod(0o755)
    return dict(env, PATH=f"{bin_dir}:{env['PATH']}")


def _signal_when_hung(tmp_path: Path, env: dict, args: list, sig) -> tuple:
    """Run the builder, signal it alone once the read hangs. Returns its exit
    code, its stderr and the seconds it took to exit."""
    with (tmp_path / "stderr.txt").open("w") as err:
        proc = subprocess.Popen(["bash", str(BUILD), *map(str, args)], env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=err, start_new_session=True)
    try:
        _wait_for((tmp_path / "hung").exists, proc, "the read hung")
        started = time.time()
        proc.send_signal(sig)
        rc = proc.wait(timeout=60)
        elapsed = time.time() - started
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
    return rc, (tmp_path / "stderr.txt").read_text(), elapsed


@pytest.mark.parametrize("backend, sig", [
    ("proxmox", signal.SIGTERM), ("proxmox", signal.SIGINT), ("proxmox", signal.SIGHUP),
    ("aws", signal.SIGTERM), ("gcp", signal.SIGTERM), ("azure", signal.SIGTERM),
], ids=lambda value: getattr(value, "name", value))
def test_signal_during_a_hung_read_destroys_the_build_vm(tmp_path, backend, sig):
    make_env, tool, text, vm_exists = BACKENDS[backend]
    env, recipe = make_env(tmp_path)
    rc, stderr, elapsed = _signal_when_hung(tmp_path, _hang(tmp_path, env, tool, text), [recipe, backend], sig)
    assert rc == SIGNAL_RC[sig], stderr
    assert elapsed < 15, elapsed
    assert "FAILED during start build VM" in stderr, stderr
    assert not vm_exists(tmp_path), stderr
    assert list((tmp_path / "tmp").iterdir()) == []


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP], ids=lambda value: value.name)
def test_keep_on_failure_still_destroys_on_a_signal(tmp_path, sig):
    # Whoever stops a build wants it gone.
    env, recipe, kept = _keep_env(tmp_path)
    rc, stderr, elapsed = _signal_when_hung(tmp_path, _hang(tmp_path, env, "ssh", "setup.sh"),
                                            ["--keep-on-failure", recipe, "fake"], sig)
    assert rc == SIGNAL_RC[sig], stderr
    assert elapsed < 15, elapsed
    assert "fake-cloud destroy vm-" in (tmp_path / "calls.log").read_text()
    assert not kept.exists()
    assert list((tmp_path / "tmp").iterdir()) == []


def test_signal_during_the_catalog_write_ends_with_the_failure(tmp_path):
    env, recipe = _build_env(tmp_path)
    pending = tmp_path / "pending"
    pending.mkdir()
    rc, stderr, _ = _signal_when_hung(tmp_path, _hang(tmp_path, env, "python3", r"images_entry.py\ /"),
                                      ["--catalog-dir", pending, recipe, "fake"], signal.SIGTERM)
    assert rc == 143, stderr
    lines = stderr.splitlines()
    assert lines[-1].startswith("[image-build] FAILED during write pending catalog entry (exit 143), after"), stderr
    assert lines[-2].startswith("[image-build] Rerun: python3 "), stderr


def test_log_copy_ends_with_a_killed_builder(tmp_path):
    env, recipe = _build_env(tmp_path)
    logs = tmp_path / "logs"
    logs.mkdir()
    env["IMAGE_BUILD_LOG_DIR"] = str(logs)
    env = _hang(tmp_path, env, "ssh", "setup.sh")
    ssh = tmp_path / "hang" / "ssh"
    ssh.write_text(ssh.read_text().replace(": >", "echo $$ >"))
    rc, _, _ = _signal_when_hung(tmp_path, env, [recipe, "fake"], signal.SIGKILL)
    assert rc == -signal.SIGKILL
    # The command it left behind still had stderr open.
    os.kill(int((tmp_path / "hung").read_text()), signal.SIGKILL)
    # What was written until then is there, and nothing goes on writing.
    left = [line for line in _still_running(tmp_path).splitlines() if "build_image.sh" in line or "tee " in line]
    subprocess.run(["pkill", "-KILL", "-f", str(tmp_path)])
    assert left == []
    (log,) = logs.iterdir()
    assert "setup pass 1/1: setup.sh" in log.read_text()


def test_signal_during_a_hung_check_stops_the_build(tmp_path):
    # No VM exists yet: there is nothing to destroy.
    env, recipe = _build_env(tmp_path)
    env["FAKE_CHECK"] = "ok"
    rc, stderr, elapsed = _signal_when_hung(tmp_path, _hang(tmp_path, env, "fake-cloud", "check"),
                                            [recipe, "fake"], signal.SIGTERM)
    assert rc == 143, stderr
    assert elapsed < 15, elapsed
    assert "backend_destroy" not in (tmp_path / "calls.log").read_text()
    assert list((tmp_path / "tmp").iterdir()) == []


def test_signal_during_a_hung_reap_read_stops_the_reap(tmp_path):
    env, _recipe = _build_env(tmp_path)
    rc, stderr, elapsed = _signal_when_hung(tmp_path, _hang(tmp_path, env, "fake-cloud", "leftovers"),
                                            ["--reap", "fake"], signal.SIGTERM)
    assert rc == 143, stderr
    assert elapsed < 15, elapsed
    assert list((tmp_path / "tmp").iterdir()) == []
