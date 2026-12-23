"""With PROOF set, an image counts as built only once a copy of the saved image
has booted and passed. These tests run the core's proof on the fake backend:
what happens in which order, that every failure and signal leaves no VM behind
and the image marked as failed, and that a recipe without PROOF builds as it
always did."""

import os
import re
import shutil
import signal
import subprocess
from pathlib import Path

import pytest

from tests.test_image_build import (
    BUILD, FAKE_BACKENDS, IMAGE_BUILD, LOG_CALL, SIGNAL_RC, _append, _build, _build_env, _build_log, _calls,
    _remote_commands, _still_running, _tool, _wait_for)
from tests.test_image_build_hangs import _signal_when_hung
from tests.test_proof_open import _image, _keys, _result

NO_PROOF = FAKE_BACKENDS.parent / "no-proof-build.txt"


def _proof_env(tmp_path: Path, os_family: str = "linux", **recipe):
    """A recipe with PROOF set (verify unless given), and a second script in
    its payload for PROOF_SCRIPT."""
    env, recipe_path = _build_env(tmp_path, os_family, **{"PROOF": "verify", **recipe})
    (recipe_path.parent / "payload" / "prove.sh").write_text("echo step\n")
    return env, recipe_path


STEPS = ("start", "save", "destroy", "prove_start", "replicate", "accept", "reject")


def _steps(tmp_path: Path, proof_script: str = "verify.") -> list:
    """CALL_LOG reduced to the steps that change a VM or the image."""
    steps = []
    for line in _calls(tmp_path).splitlines():
        word = line.split(" ", 1)[0]
        if word.startswith("backend_") and word[len("backend_"):] in STEPS:
            steps.append(word[len("backend_"):])
        elif word == "scp" and "payload.tgz" in line:
            steps.append("upload")
        elif word == "ssh":
            for name, text in (("seal", "seal_"), ("setup", "setup."), ("verify", proof_script)):
                if text in line:
                    steps.append(name)
                    break
    return steps


def _backend_calls(tmp_path: Path, name: str) -> list:
    """The arguments of each call of one backend function."""
    prefix = f"backend_{name} "
    return [line[len(prefix):].split() for line in _calls(tmp_path).splitlines() if line.startswith(prefix)]


def _after_save(steps: list) -> list:
    return steps[steps.index("save"):]


# --- a recipe without PROOF ---------------------------------------------------

def _normalised(text: str, tmp_path: Path) -> str:
    """Without what differs between two runs: paths, run IDs, times."""
    text = text.replace(str(tmp_path), "<tmp>").replace(str(IMAGE_BUILD), "<image_build>")
    text = re.sub(r"image-build\.\w{6}\b", "image-build.<random>", text)
    text = re.sub(r"ib-\d{12}-[0-9a-f]{16}", "<run>", text)
    text = re.sub(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", "<date>", text)
    return re.sub(r"\b\d{12}\b", "<minute>", text)


def test_no_proof_key_changes_nothing(tmp_path):
    # The fixture was recorded with the builder as it was before PROOF existed.
    env, recipe = _build_env(tmp_path)
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    record = "\n".join(["# commands", _calls(tmp_path), "# stdout", result.stdout,
                        "# build log", _build_log(tmp_path).read_text()])
    assert _normalised(record, tmp_path) == NO_PROOF.read_text()

    # PROOF=off says the same thing.
    env, recipe = _build_env(tmp_path / "off", PROOF="off")
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert _normalised(_calls(tmp_path / "off"), tmp_path / "off") in NO_PROOF.read_text()


# --- the order of a proof -----------------------------------------------------

def test_verify_proof_order(tmp_path):
    env, recipe = _proof_env(tmp_path)
    backends = tmp_path / "backends"
    shutil.copytree(FAKE_BACKENDS, backends)
    # Nothing may be logged for an image that is not accepted yet.
    _append(backends / "fake.sh", 'eval "real_$(declare -f backend_accept)"\n'
                                  'backend_accept() { test ! -e "$EXPECTED_LOG"; real_backend_accept "$@"; }\n')
    env.update(IMAGE_BUILD_BACKENDS_DIR=str(backends), EXPECTED_LOG=str(_build_log(tmp_path)))
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert _steps(tmp_path) == [
        "start", "upload", "setup", "verify", "seal", "save", "destroy",
        "prove_start", "upload", "verify", "destroy", "replicate", "accept"]
    # The core tells the backend that what it saves is only a candidate, and
    # publishes the ID the accepted image has.
    assert re.search(r"^fake-cloud save \S+ \S+ candidate$", _calls(tmp_path), re.M)
    image_id, image_name = _build_log(tmp_path).read_text().splitlines()[1].split("\t")[2:4]
    assert image_id == f"proven-img-{image_name}"
    assert result.stdout == f"fake: {{image: {image_id}, disk_gb: 20}}\n"
    (_, proved, _, _, _), = _backend_calls(tmp_path, "prove_start")
    assert proved == f"img-{image_name}"
    assert _backend_calls(tmp_path, "accept") == [[image_name]]
    # Every VM is gone, and so is the run's temporary directory.
    assert list((tmp_path / "tmp").iterdir()) == []


def test_proof_script_runs_instead_of_verify(tmp_path):
    env, recipe = _proof_env(tmp_path, PROOF_SCRIPT="prove.sh")
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    ran = [name for line in _remote_commands(_calls(tmp_path)) for name in ("setup.sh", "verify.sh", "prove.sh")
           if name in line]
    assert ran == ["setup.sh", "verify.sh", "prove.sh"]


def test_boot_proof_uploads_nothing(tmp_path):
    env, recipe = _proof_env(tmp_path, PROOF="boot")
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert _after_save(_steps(tmp_path)) == [
        "save", "destroy", "prove_start", "destroy", "replicate", "accept"]
    calls = _calls(tmp_path)
    proof = calls[calls.index("backend_prove_start "):]
    assert _remote_commands(proof, "scp") == []
    # Still checked: what the copy carries, and its host keys.
    assert "/run/image-proof/result" in proof and "ssh_host_" in proof


def test_replica_gets_a_boot_proof(tmp_path):
    env, recipe = _proof_env(tmp_path)
    env["FAKE_REPLICA"] = "1"
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert _after_save(_steps(tmp_path)) == [
        "save", "destroy", "prove_start", "upload", "verify", "destroy",
        "replicate", "prove_start", "destroy", "accept"]
    first, second = _backend_calls(tmp_path, "prove_start")
    assert second[1] == f"replica-of-{first[1]}"


def test_proof_vm_has_its_own_run_id_and_key(tmp_path):
    env, recipe = _proof_env(tmp_path)
    env["FAKE_REPLICA"] = "1"
    # A key pair that shows whose it is. The key itself does not hold the run
    # ID: looking for that would not find a key without its comment.
    _tool(tmp_path / "bin", "ssh-keygen", LOG_CALL + (
        'while [ $# -gt 0 ]; do case "$1" in -f) f="$2" ;; -C) c="$2" ;; esac; shift; done\n'
        '[ ! -e "$f" ] || { echo "$f exists" >&2; exit 1; }\n'
        'echo private > "$f"; echo "ssh-ed25519 AAAA$(echo "$c" | rev) $c" > "$f.pub"\n'))
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    (build_run, *_), = _backend_calls(tmp_path, "start")
    proof_runs = [call[0] for call in _backend_calls(tmp_path, "prove_start")]
    assert len({build_run, *proof_runs}) == 3, proof_runs
    for run in proof_runs:
        assert re.fullmatch(r"ib-\d{12}-[0-9a-f]{16}", run), run
        # Tagged with its own ID, so a cleanup or a reap finds it by that.
        assert re.search(rf"^fake-cloud prove {run} \S+ image-build={run} image-build-expires=\d{{12}}$",
                         _calls(tmp_path), re.M)
        assert f"fake-cloud destroy vm-{run}\n" in _calls(tmp_path)
        key = Path(f"{env['CALL_LOG']}.pub.{run}").read_text().strip()
        assert key == f"ssh-ed25519 AAAA{run[::-1]} {run}"

        # The open script comes with its arguments: it runs as it is, looks
        # for the build's key, whatever its comment, and lets this proof's
        # key in.
        image = _image(tmp_path / run)
        stray = Path(image["SEAL_ROOT"]) / "root/.ssh/authorized_keys"
        stray.parent.mkdir()
        stray.write_text(f"ssh-ed25519 AAAA{build_run[::-1]}\n")
        subprocess.run(["bash", f"{env['CALL_LOG']}.open.{run}"], env=image, check=True, timeout=60)
        assert _result(image) == "failed\nbuild key present\n"
        assert _keys(image) == key + "\n"


@pytest.mark.parametrize("keep_ssh", ["no", "yes"])
def test_open_script_carries_keep_ssh(tmp_path, keep_ssh):
    env, recipe = _proof_env(tmp_path, KEEP_SSH=keep_ssh)
    assert _build(env, recipe, "fake").returncode == 0
    (run, *_), = _backend_calls(tmp_path, "prove_start")
    image = _image(tmp_path / "image")
    subprocess.run(["bash", f"{env['CALL_LOG']}.open.{run}"], env=image, check=True, timeout=60)
    assert ("systemctl start" in _calls(tmp_path / "image")) == (keep_ssh == "no")


@pytest.mark.parametrize("keep_ssh, switch", [("no", ""), ("yes", " -KeepSsh")])
def test_windows_proof(tmp_path, keep_ssh, switch):
    env, recipe = _proof_env(tmp_path, "windows", KEEP_SSH=keep_ssh)
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert _after_save(_steps(tmp_path)) == [
        "save", "destroy", "prove_start", "upload", "verify", "destroy", "replicate", "accept"]
    (run, *_), = _backend_calls(tmp_path, "prove_start")
    script = (IMAGE_BUILD / "proof_open_windows.ps1").read_text()
    key = Path(f"{env['CALL_LOG']}.pub.{run}").read_text().strip()
    # The form tests/test_image_build_powershell.py runs it in.
    assert Path(f"{env['CALL_LOG']}.open.{run}").read_text() == (
        f"& {{\n{script}}} -BuildKey 'AAAAC3FAKEPUBLIC'{switch} -PublicKey '{key}'\n")
    remote = "\n".join(_remote_commands(_calls(tmp_path)))
    assert "C:\\ProgramData\\image-proof\\result.txt" in remote
    assert "C:\\ProgramData\\ssh\\ssh_host_*_key.pub" in remote


# --- failures -------------------------------------------------------------------

# name: (environment, the step it fails in, what the error says)
FAILURES = {
    "leftover": ({"FAKE_PROOF_RESULT": "failed\nbuild key present\nssh is on"}, "leftovers",
                 "build key present; ssh is on"),
    "no-result": ({"FAKE_PROOF_RESULT": ""}, "leftovers", "no result"),
    "same-host-keys": ({"FAKE_SAME_HOST_KEYS": "1"}, "host keys", "same SSH host key"),
    # Six answers for the build VM (after its start and its setup), then none.
    # The wait counts whole seconds and holds for the build VM too: not 1.
    "no-ssh": ({"FAKE_SSH_PROBES": "0 0 0 0 0 0 255", "IMAGE_BUILD_SSH_WAIT_SECONDS": "4"}, "wait for SSH",
               "no stable SSH"),
    "proof-script": ({"FAKE_SSH_FAIL_ON": "prove.sh"}, "prove.sh", "exit 1"),
    "start": ({"FAKE_MIDFAIL": "backend_prove_start"}, "start VM", ""),
}


def _assert_rejected(tmp_path: Path, result, pending: Path, step: str) -> None:
    assert result.returncode == 1, result.stderr
    assert result.stdout == ""
    name, *words = _backend_calls(tmp_path, "reject")[0]
    assert len(_backend_calls(tmp_path, "reject")) == 1
    assert name.startswith("example-lab-linux-abc1234-")
    assert " ".join(words) == step
    assert f"FAILED during {step} (exit 1); no image was recorded" in result.stderr, result.stderr
    assert "fake: delete it with: fake-cloud delete " in result.stderr
    assert not _build_log(tmp_path).exists()
    assert list(pending.iterdir()) == []
    assert _backend_calls(tmp_path, "accept") == []
    _assert_no_vm_left(tmp_path)


def _assert_no_vm_left(tmp_path: Path) -> None:
    calls = _calls(tmp_path)
    started = re.findall(r"^fake-cloud (?:start|prove) (\S+) ", calls, re.M)
    destroyed = re.findall(r"^fake-cloud destroy vm-(\S+)$", calls, re.M)
    assert set(started) == set(destroyed), calls
    assert list((tmp_path / "tmp").iterdir()) == []


@pytest.mark.parametrize("name", sorted(FAILURES))
def test_failed_proof(tmp_path, name):
    extra, step, says = FAILURES[name]
    env, recipe = _proof_env(tmp_path, PROOF_SCRIPT="prove.sh")
    env.update(extra)
    pending = tmp_path / "pending"
    pending.mkdir()
    result = _build(env, "--catalog-dir", pending, recipe, "fake")
    image = _backend_calls(tmp_path, "prove_start")[0][1]
    _assert_rejected(tmp_path, result, pending, f"proof of {image}: {step}")
    assert says in result.stderr, result.stderr
    # Neither copied nor tried again.
    assert _backend_calls(tmp_path, "replicate") == []
    assert len(_backend_calls(tmp_path, "prove_start")) == 1


def test_failed_replica_proof_names_the_replica(tmp_path):
    env, recipe = _proof_env(tmp_path)
    # Host keys are read in the build VM, the first copy and the replica.
    env.update(FAKE_REPLICA="1", FAKE_SSH_PROBES="0 " * 9 + "255", IMAGE_BUILD_SSH_WAIT_SECONDS="4")
    pending = tmp_path / "pending"
    pending.mkdir()
    result = _build(env, "--catalog-dir", pending, recipe, "fake")
    replica = _backend_calls(tmp_path, "prove_start")[1][1]
    assert replica.startswith("replica-of-")
    _assert_rejected(tmp_path, result, pending, f"proof of {replica}: wait for SSH")


@pytest.mark.parametrize("function, step", [
    ("backend_save", "save image"), ("backend_replicate", "copy image"), ("backend_accept", "accept image")])
def test_failure_around_the_proof_rejects_the_image(tmp_path, function, step):
    env, recipe = _proof_env(tmp_path)
    env["FAKE_FAIL"] = function
    pending = tmp_path / "pending"
    pending.mkdir()
    result = _build(env, "--catalog-dir", pending, recipe, "fake")
    assert result.returncode == 1 and result.stdout == "", result.stderr
    (_, *words), = _backend_calls(tmp_path, "reject")
    assert " ".join(words) == step
    assert not _build_log(tmp_path).exists() and list(pending.iterdir()) == []
    _assert_no_vm_left(tmp_path)


def test_failure_before_the_save_rejects_nothing(tmp_path):
    env, recipe = _proof_env(tmp_path)
    env["FAKE_SSH_FAIL_ON"] = "seal_linux.sh"
    result = _build(env, recipe, "fake")
    assert result.returncode == 1, result.stderr
    assert _backend_calls(tmp_path, "reject") == []


def test_failed_reject_is_reported(tmp_path):
    env, recipe = _proof_env(tmp_path)
    env.update(FAKE_PROOF_RESULT="failed\nssh is on", FAKE_FAIL="backend_reject")
    result = _build(env, recipe, "fake")
    assert result.returncode == 1
    assert re.search(r"WARNING: could not mark image example-lab-linux-\S+ as failed", result.stderr), result.stderr
    _assert_no_vm_left(tmp_path)


def test_lost_connection_during_a_read_is_retried(tmp_path):
    # Reading the result changes nothing, so one dropped connection does not
    # cost a build that has already been saved.
    env, recipe = _proof_env(tmp_path)
    env.update(FAKE_SSH_FAIL_ON="/run/image-proof/result", FAKE_SSH_FAIL_RC="255", FAKE_SSH_FAIL_TIMES="2")
    result = _build(env, recipe, "fake")
    assert result.returncode == 0, result.stderr
    reads = [c for c in _remote_commands(_calls(tmp_path)) if "/run/image-proof/result" in c]
    assert len(reads) == 3


# --- signals --------------------------------------------------------------------

def _hang_once(tmp_path: Path, env: dict, tool: str, text: str) -> dict:
    """The environment in which the first `tool` call with `text` in it hangs,
    once it has marked tmp_path/hung; later ones (the exit trap's) do not."""
    bin_dir = tmp_path / "hang"
    bin_dir.mkdir()
    _tool(bin_dir, tool, f'''
case "$*" in *"{text}"*)
  if [ ! -e "{tmp_path}/hung" ]; then : > "{tmp_path}/hung"; PATH=/usr/bin:/bin exec sleep 30; fi ;;
esac
exec "{shutil.which(tool, path=env["PATH"])}" "$@"
''')
    return dict(env, PATH=f"{bin_dir}:{env['PATH']}")


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP], ids=lambda s: s.name)
def test_signal_during_proof_destroys_and_rejects(tmp_path, sig):
    env, recipe = _proof_env(tmp_path, PROOF_SCRIPT="prove.sh")
    env = _hang_once(tmp_path, env, "ssh", "prove.sh")
    rc, stderr, elapsed = _signal_when_hung(tmp_path, env, [recipe, "fake"], sig)
    assert rc == SIGNAL_RC[sig], stderr
    assert elapsed < 15, elapsed
    # The VM first: it costs money and an address, the mark does not.
    assert _steps(tmp_path)[-2:] == ["destroy", "reject"]
    assert len(_backend_calls(tmp_path, "reject")) == 1
    assert "FAILED during proof of img-" in stderr
    assert not _build_log(tmp_path).exists()
    _assert_no_vm_left(tmp_path)


@pytest.mark.parametrize("command, proofs", [
    ("save vm-", 0),          # the image may or may not exist
    ("destroy vm-", 0),       # between the save and the proof
    ("prove ib-", 1),         # the proof VM is being made
    ("replicate img-", 1),    # between two proofs: no VM exists
    ("accept example-", 1),
], ids=["save", "destroy", "start", "replicate", "accept"])
def test_signal_around_the_proof_leaves_no_vm_and_rejects(tmp_path, command, proofs):
    env, recipe = _proof_env(tmp_path)
    env = _hang_once(tmp_path, env, "fake-cloud", command)
    rc, stderr, elapsed = _signal_when_hung(tmp_path, env, [recipe, "fake"], signal.SIGTERM)
    assert rc == 143, stderr
    assert elapsed < 15, elapsed
    assert len(_backend_calls(tmp_path, "reject")) == 1, stderr
    assert len(_backend_calls(tmp_path, "prove_start")) == proofs
    assert not _build_log(tmp_path).exists()
    if command.startswith("prove"):
        # The hung call never reached the log; its VM is destroyed by its ID.
        (run, *_), = _backend_calls(tmp_path, "prove_start")
        assert f"fake-cloud destroy vm-{run}\n" in _calls(tmp_path)
    else:
        _assert_no_vm_left(tmp_path)


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP], ids=lambda s: s.name)
def test_signal_during_proof_with_a_log_and_no_reader_of_stderr(tmp_path, sig):
    # As above, sent to the whole group once the reader of stderr has gone.
    env, recipe = _proof_env(tmp_path, PROOF_SCRIPT="prove.sh")
    env = _hang_once(tmp_path, env, "ssh", "prove.sh")
    logs = tmp_path / "logs"
    logs.mkdir()
    env["IMAGE_BUILD_LOG_DIR"] = str(logs)
    proc = subprocess.Popen(["bash", str(BUILD), str(recipe), "fake"], env=env, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True)
    try:
        _wait_for((tmp_path / "hung").exists, proc, "the proof script hung")
        proc.stderr.close()
        os.killpg(proc.pid, sig)
        assert proc.wait(timeout=30) == SIGNAL_RC[sig]
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
    assert _steps(tmp_path)[-2:] == ["destroy", "reject"]
    _assert_no_vm_left(tmp_path)
    (log,) = logs.iterdir()
    assert re.fullmatch(rf"\[image-build\] FAILED during proof of img-\S+: prove\.sh \(exit {SIGNAL_RC[sig]}\); "
                        r"no image was recorded", log.read_text().splitlines()[-1])


@pytest.mark.parametrize("signalled", [True, False], ids=["TERM", "no-signal"])
def test_stalled_log_holds_up_neither_build_nor_cleanup(tmp_path, signalled):
    # The log is a pipe here that nobody reads, like a file on a file system that
    # has stopped answering. The proof script prints more than any pipe holds.
    env, recipe = _proof_env(tmp_path, PROOF_SCRIPT="prove.sh")
    logs = tmp_path / "logs"
    logs.mkdir()
    env["IMAGE_BUILD_LOG_DIR"] = str(logs)
    _tool(tmp_path / "bin", "mkfifo", f'''PATH=/usr/bin:/bin
mkfifo "$@"
for log in "{logs}"/*.log; do rm "$log" && mkfifo "$log"; done
''')
    ssh = tmp_path / "bin" / "ssh"
    ssh.write_text(ssh.read_text().replace("#!/bin/sh\n", f'''#!/bin/sh
case "$*" in *prove.sh*)
  echo "$0 $*" >> "$CALL_LOG"
  : > "{tmp_path}/hung"; PATH=/usr/bin:/bin
  yes "a line of a long log" | head -c 300000
  exec sleep {30 if signalled else 0} ;;
esac
'''))
    if not signalled:
        result = _build(env, recipe, "fake")
        assert result.returncode == 0, result.stderr[-2000:]
        assert _steps(tmp_path)[-1] == "accept" and result.stdout.startswith("fake: {image: ")
        assert "is not complete" in result.stderr
        return
    rc, stderr, elapsed = _signal_when_hung(tmp_path, env, [recipe, "fake"], signal.SIGTERM)
    assert rc == 143, stderr[-2000:]
    assert elapsed < 20, elapsed
    assert _steps(tmp_path)[-2:] == ["destroy", "reject"]
    _assert_no_vm_left(tmp_path)
    assert "is not complete" in stderr, stderr[-2000:]
    assert _still_running(tmp_path) == ""


# --- refusals and dry run -----------------------------------------------------------

@pytest.mark.parametrize("recipe_keys, says", [
    ({"PROOF": "yes"}, "PROOF must be verify, boot or off"),
    ({"PROOF": "boot", "PROOF_SCRIPT": "prove.sh"}, "PROOF_SCRIPT"),
    ({"PROOF": "off", "PROOF_SCRIPT": "prove.sh"}, "PROOF_SCRIPT"),
    ({"PROOF_SCRIPT": "missing.sh"}, "PROOF_SCRIPT: payload/missing.sh does not exist"),
    ({"PROOF_SCRIPT": "../recipe.env"}, "PROOF_SCRIPT must be a relative path"),
], ids=["value", "script-with-boot", "script-with-off", "script-missing", "script-outside"])
def test_refused_before_start(tmp_path, recipe_keys, says):
    env, recipe = _proof_env(tmp_path, **recipe_keys)
    result = _build(env, recipe, "fake")
    assert result.returncode == 2, result.stderr
    assert says in result.stderr, result.stderr
    assert "backend_start" not in _calls(tmp_path)


@pytest.mark.parametrize("function", ["backend_prove_start", "backend_accept", "backend_reject"])
def test_backend_without_the_proof_functions_refused(tmp_path, function):
    env, recipe = _proof_env(tmp_path)
    backends = tmp_path / "backends"
    shutil.copytree(FAKE_BACKENDS, backends)
    _append(backends / "fake.sh", f"unset -f {function}\n")
    env["IMAGE_BUILD_BACKENDS_DIR"] = str(backends)
    result = _build(env, recipe, "fake")
    assert result.returncode == 2, result.stderr
    assert "backend 'fake' cannot prove an image" in result.stderr and "PROOF=off" in result.stderr, result.stderr
    assert "backend_start" not in _calls(tmp_path)

    # Without PROOF it builds as before.
    env, recipe = _build_env(tmp_path / "off")
    env["IMAGE_BUILD_BACKENDS_DIR"] = str(backends)
    assert _build(env, recipe, "fake").returncode == 0


def test_config_may_not_set_proof(tmp_path):
    env, recipe = _build_env(tmp_path)
    with open(env["IMAGE_BUILD_CONFIG"], "a") as config:
        config.write("PROOF=off\n")
    result = _build(env, recipe, "fake")
    assert result.returncode == 2
    assert "sets PROOF, a recipe key" in result.stderr


def test_proof_dry_run_runs_no_mutation(tmp_path):
    env, recipe = _proof_env(tmp_path)
    env["FAKE_REPLICA"] = "1"
    result = _build(env, "--dry-run", recipe, "fake")
    assert result.returncode == 0, result.stderr
    calls = _calls(tmp_path)
    for tool in ("ssh", "scp", "fake-cloud"):
        assert _remote_commands(calls, tool) == [], tool
    for printed in ("prove ib-", "replicate img-", "accept example-lab-linux-"):
        assert f"DRY-RUN: fake-cloud {printed}" in result.stderr, printed
    assert "sudo cat /run/image-proof/result" in result.stderr
    # The same steps as a real build, in the same order.
    assert _steps(tmp_path) == ["start", "save", "destroy", "prove_start", "destroy",
                                "replicate", "prove_start", "destroy", "accept"]
    assert result.stdout.startswith("fake: {image: proven-img-")
    assert not _build_log(tmp_path).exists()
