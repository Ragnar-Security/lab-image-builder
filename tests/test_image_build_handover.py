"""One build hands named files to a later build. The producer's recipe names them
in OUTPUTS, and its build gets --outputs DIR; the consumer's names them in INPUTS,
and its build gets --inputs DIR. The build VM here is a directory: what the
builder sends to it over SSH runs for real, as far as it touches
/tmp/image-build, so the files take the way they take in a build."""

import os
import re
import shutil
import signal
import subprocess
from pathlib import Path

import pytest

from tests.test_image_build import (
    FAKE_BACKENDS, FAKE_SCP, FAKE_SSH, IMAGE_BUILD, _append, _build, _build_env, _build_log, _calls, _files,
    _git, _remote_commands, _tool)
from tests.test_image_build_hangs import _signal_when_hung
from tests.test_image_build_proof import _backend_calls, _hang_once, _normalised

NO_HANDOVER = FAKE_BACKENDS.parent / "no-handover-build.txt"
MAX = 1024 * 1024
BINARY = b"\x00\x01line one\r\nline two\n\xff\xfe no newline at the end \x00\r"
SECRET = "S3CRET-value-of-the-hand-over"

# The VM's /tmp/image-build is $FAKE_VM. A command that names it runs here, as
# bash would run it there; the seal and a reboot empty it. FAKE_SSH_NOISE is
# printed before and after every such command, as a profile or a banner would.
VM_SSH = FAKE_SSH.removesuffix("exit 0\n") + (
    'case "$last" in\n'
    '  *seal_linux.sh*) rm -rf "$FAKE_VM" ;;\n'
    '  *"systemctl reboot"*) rm -rf "$FAKE_VM" ;;\n'
    '  */tmp/image-build*)\n'
    '    printf "%s" "${FAKE_SSH_NOISE:-}"\n'
    '    bash -c "$(printf "%s" "$last" | sed "s#/tmp/image-build#$FAKE_VM#g")"; rc=$?\n'
    '    printf "%s" "${FAKE_SSH_NOISE:-}"\n'
    '    exit "$rc" ;;\n'
    'esac\n'
    'exit 0\n')
VM_SCP = FAKE_SCP + 'for a in "$@"; do last="$a"; done; cp "$src" "$FAKE_VM/${last##*/}"\n'


def _vm_env(tmp_path: Path, setup: str = "", verify: str = "", os_family: str = "linux", **recipe):
    """A recipe whose setup and verify run in the fake VM."""
    env, recipe_path = _build_env(tmp_path, os_family, **recipe)
    if os_family == "linux":
        _tool(tmp_path / "bin", "ssh", VM_SSH)
        _tool(tmp_path / "bin", "scp", VM_SCP)
        _tool(tmp_path / "bin", "sudo", 'exec "$@"\n')
        payload = recipe_path.parent / "payload"
        (payload / "setup.sh").write_text(f"set -e\n{setup}\n")
        (payload / "verify.sh").write_text(f"set -e\n{verify}\n")
    env["FAKE_VM"] = str(tmp_path / "vm")
    return env, recipe_path


def _producer(tmp_path: Path, files=None, outputs=None, **recipe):
    """A recipe whose setup writes `files` (name: bytes) to build-outputs."""
    files = {"pair.env": f"SECRET={SECRET}\n".encode()} if files is None else files
    source = tmp_path / "written-by-setup"
    source.mkdir(parents=True)
    for name, data in files.items():
        (source / name).write_bytes(data)
    env, recipe_path = _vm_env(tmp_path, f'cp "{source}"/* build-outputs/' if files else "",
                               **{"OUTPUTS": " ".join(files) if outputs is None else outputs, **recipe})
    return env, recipe_path, tmp_path / "handover"


def _image_file(directory: Path) -> dict:
    return dict(line.split("=", 1) for line in (directory / "IMAGE").read_text().splitlines())


def _modes(directory: Path) -> dict:
    return {p.name: p.stat().st_mode & 0o777 for p in [directory, *directory.iterdir()]}


# --- the producer: OUTPUTS and --outputs --------------------------------------

def test_outputs_reach_the_directory(tmp_path):
    files = {"pair.env": f"SECRET={SECRET}\n".encode(), "ca.bin": BINARY, "full.bin": os.urandom(MAX), "one": b"\n"}
    env, recipe, handover = _producer(tmp_path, files)
    logs = tmp_path / "logs"
    logs.mkdir()
    env["IMAGE_BUILD_LOG_DIR"] = str(logs)
    result = _build(env, "--outputs", handover, recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert {p.name for p in handover.iterdir()} == {*files, "IMAGE"}
    for name, data in files.items():
        assert (handover / name).read_bytes() == data, name
    assert _modes(handover) == {"handover": 0o700, "IMAGE": 0o600, **{name: 0o600 for name in files}}
    image_name = _build_log(tmp_path).read_text().splitlines()[1].split("\t")[3]
    assert (handover / "IMAGE").read_text() == f"image={image_name}\nbackend=fake\ncommit=abc1234\n"
    # Names and sizes are told, contents nowhere: not on a command line either.
    assert f"outputs: {handover}\n" in result.stderr
    assert re.search(r"pair\.env\W+37 bytes", result.stderr), result.stderr
    (log,) = logs.iterdir()
    encoded = subprocess.run(["base64", "-w0"], input=files["pair.env"], capture_output=True).stdout.decode()
    for text in (result.stdout, result.stderr, log.read_text(), _calls(tmp_path)):
        assert SECRET not in text and encoded[:20] not in text
    # Nothing of it stays on the build host but the directory.
    assert list((tmp_path / "tmp").iterdir()) == []


@pytest.mark.parametrize("noise", ["Welcome to this VM\n", "no newline", "c29tZSBiYXNlNjQ=\n"])
def test_what_else_the_vm_prints_is_not_in_the_file(tmp_path, noise):
    env, recipe, handover = _producer(tmp_path, {"ca.bin": BINARY})
    env["FAKE_SSH_NOISE"] = noise
    result = _build(env, "--outputs", handover, recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert (handover / "ca.bin").read_bytes() == BINARY


def test_outputs_are_read_after_a_lost_connection(tmp_path):
    env, recipe, handover = _producer(tmp_path)
    env.update(FAKE_SSH_FAIL_ON="base64", FAKE_SSH_FAIL_RC="255", FAKE_SSH_FAIL_TIMES="2")
    result = _build(env, "--outputs", handover, recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert SECRET in (handover / "pair.env").read_text()


def test_outputs_come_from_the_build_and_not_from_its_proof(tmp_path):
    # A proof runs the verify script again, which may write its outputs again.
    env, recipe = _vm_env(tmp_path, verify='grep -c backend_prove_start "$CALL_LOG" > build-outputs/n || true',
                          PROOF="verify", OUTPUTS="n")
    result = _build(env, "--outputs", tmp_path / "handover", recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "handover" / "n").read_text() == "0\n"
    assert _image_file(tmp_path / "handover")["image"] == _backend_calls(tmp_path, "accept")[0][0]


def test_outputs_windows_commands(tmp_path):
    env, recipe = _vm_env(tmp_path, os_family="windows", OUTPUTS="pair.env ca.bin")
    # What the guest prints: CR LF at the end of each line, CR LF in the data.
    reply = tmp_path / "reply.py"
    reply.write_text(
        "import base64, re, sys\n"
        "command = sys.argv[1]\n"
        f"data = {BINARY!r} if 'ca.bin' in command else b'A=1\\r\\n'\n"
        "marker = re.search(r'image-build-output ib-\\d{12}-[0-9a-f]{16}', command).group(0)\n"
        "lines = ['', f'{marker} begin {len(data)}', base64.b64encode(data).decode(), f'{marker} end', '']\n"
        "sys.stdout.buffer.write('\\r\\n'.join(lines).encode())\n")
    ssh = tmp_path / "bin" / "ssh"
    ssh.write_text(ssh.read_text().removesuffix("exit 0\n") + (
        f'case "$last" in *image-build-output*) exec python3 "{reply}" "$last" ;; esac\nexit 0\n'))
    result = _build(env, "--outputs", tmp_path / "handover", recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "handover" / "ca.bin").read_bytes() == BINARY
    assert (tmp_path / "handover" / "pair.env").read_bytes() == b"A=1\r\n"
    remote = Path(env["CALL_LOG"] + ".remote").read_text().split("\0")
    reads = [c for c in remote if "image-build-output" in c]
    assert len(reads) == 2
    for name, command in zip(("pair.env", "ca.bin"), reads):
        inner = re.fullmatch(r'powershell -NoProfile -ExecutionPolicy Bypass -Command "(.*)"', command).group(1)
        # cmd.exe, which gets the line first, has no escape for a double quote
        # and expands %name% even inside quotes.
        assert '"' not in inner and "%" not in inner, inner
        assert f"'C:\\image-build\\build-outputs\\{name}'" in inner
    assert ("powershell -NoProfile -ExecutionPolicy Bypass -Command "
            '"New-Item -ItemType Directory -Force -Path C:\\image-build\\build-outputs | Out-Null"') in remote


BAD_OUTPUTS = {
    "missing": ("", "missing"),
    "empty": (": > build-outputs/pair.env", "empty"),
    "directory": ("mkdir build-outputs/pair.env", "not a regular file"),
    "fifo": ("mkfifo build-outputs/pair.env", "not a regular file"),
    "symlink": ("echo x > real; ln -s ../real build-outputs/pair.env", "symbolic link"),
    "symlinked-directory": ("rm -r build-outputs; mkdir real; echo x > real/pair.env; ln -s real build-outputs",
                            "symbolic link"),
    "too-large": (f"head -c {MAX + 1} /dev/zero > build-outputs/pair.env", "larger than 1048576 bytes"),
}


@pytest.mark.parametrize("name", BAD_OUTPUTS)
def test_missing_output_fails_before_the_seal(tmp_path, name):
    script, says = BAD_OUTPUTS[name]
    # The first file is good, and is gone all the same.
    env, recipe = _vm_env(tmp_path, verify=f"echo {SECRET} > build-outputs/good\n{script}", OUTPUTS="good pair.env")
    result = _build(env, "--outputs", tmp_path / "handover", recipe, "fake")
    assert result.returncode == 1, result.stderr
    assert re.search(rf"build-outputs/(good|pair\.env) .*{says}", result.stderr), result.stderr
    assert "FAILED during read outputs (exit 1); no image was recorded" in result.stderr
    calls = _calls(tmp_path)
    assert "seal_linux.sh" not in calls and "backend_save" not in calls
    assert "fake-cloud destroy vm-" in calls
    assert not (tmp_path / "handover").exists()
    assert SECRET not in result.stderr


@pytest.mark.parametrize("fault", ["cut", "noise-inside", "no-end"])
def test_incomplete_read_fails(tmp_path, fault):
    env, recipe, handover = _producer(tmp_path, {"ca.bin": BINARY * 20})
    change = {"cut": "sed -E '/^[A-Za-z0-9+\\/=]{40,}$/{x;s/^/x/;/^xx$/{x;d};x}'",
              "noise-inside": "sed '/ begin /a Welcome1'", "no-end": "sed '/ end$/d'"}[fault]
    _tool(tmp_path / "bin", "sudo", f'case "$*" in *image-build-output*) "$@" | {change} ;; *) exec "$@" ;; esac\n')
    result = _build(env, "--outputs", handover, recipe, "fake")
    assert result.returncode == 1, result.stderr
    assert "ca.bin did not arrive whole" in result.stderr, result.stderr
    assert "backend_save" not in _calls(tmp_path)
    assert not handover.exists()


# name: (recipe keys, environment)
FAILED_BUILDS = {
    "verify": ({}, {"FAKE_SSH_FAIL_ON": "./verify.sh"}),
    "seal": ({}, {"FAKE_SSH_FAIL_ON": "sudo bash /tmp/image-build/seal_linux.sh"}),
    "save": ({}, {"FAKE_FAIL": "backend_save"}),
    "save-of-a-candidate": ({"PROOF": "boot"}, {"FAKE_FAIL": "backend_save"}),
    "proof": ({"PROOF": "boot"}, {"FAKE_PROOF_RESULT": "failed\nssh is on"}),
    "accept": ({"PROOF": "boot"}, {"FAKE_FAIL": "backend_accept"}),
}


@pytest.mark.parametrize("name", FAILED_BUILDS)
def test_failed_build_leaves_no_outputs(tmp_path, name):
    keys, extra = FAILED_BUILDS[name]
    env, recipe, handover = _producer(tmp_path, **keys)
    env.update(extra)
    result = _build(env, "--outputs", handover, recipe, "fake")
    assert result.returncode == 1, result.stderr
    assert not handover.exists()
    assert not _build_log(tmp_path).exists()
    # Their owner learns why it is gone.
    assert f"removed {handover}" in result.stderr


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP], ids=lambda s: s.name)
@pytest.mark.parametrize("tool, text, proof", [
    ("ssh", "image-build-output", "off"), ("fake-cloud", "save vm-", "off"), ("fake-cloud", "accept ", "boot")],
    ids=["read", "save", "accept"])
def test_failed_or_stopped_build_leaves_no_outputs(tmp_path, tool, text, proof, sig):
    env, recipe, handover = _producer(tmp_path, PROOF=proof)
    env = _hang_once(tmp_path, env, tool, text)
    rc, stderr, elapsed = _signal_when_hung(tmp_path, env, ["--outputs", handover, recipe, "fake"], sig)
    assert rc == 128 + sig, stderr
    assert elapsed < 15, elapsed
    assert not handover.exists()
    assert "fake-cloud destroy vm-" in _calls(tmp_path)
    assert list((tmp_path / "tmp").iterdir()) == []


def test_kill_leaves_a_directory_without_image(tmp_path):
    env, recipe, handover = _producer(tmp_path)
    env = _hang_once(tmp_path, env, "fake-cloud", "save vm-")
    rc, _, _ = _signal_when_hung(tmp_path, env, ["--outputs", handover, recipe, "fake"], signal.SIGKILL)
    subprocess.run(["pkill", "-KILL", "-f", str(tmp_path)])
    assert rc == -signal.SIGKILL
    assert SECRET in (handover / "pair.env").read_text() and not (handover / "IMAGE").exists()
    assert _modes(handover)["handover"] == 0o700


# --- what is not this build's stays --------------------------------------------

def _during_save(tmp_path: Path, script: str, then: str = "exit 1") -> None:
    """Have the operator run `script` while the image is being saved."""
    cloud = tmp_path / "bin" / "fake-cloud"
    cloud.write_text(cloud.read_text().replace(
        "#!/bin/sh\n", f'#!/bin/sh\ncase "$1" in save) {script}; {then} ;; esac\n'))


def test_cleanup_leaves_files_of_others(tmp_path):
    env, recipe, handover = _producer(tmp_path)
    _during_save(tmp_path, f'echo mine > "{handover}/notes.txt"')
    result = _build(env, "--outputs", handover, recipe, "fake")
    assert result.returncode == 1, result.stderr
    assert _files(handover) == {"notes.txt": b"mine\n"}
    assert f"could not remove {handover}" in result.stderr, result.stderr


@pytest.mark.parametrize("save", ["exit 1", "true"], ids=["failed-save", "good-save"])
def test_directory_put_in_its_place_is_left_alone(tmp_path, save):
    # The operator removed the directory and another build made one there: with
    # a file of the same name, and not finished yet.
    env, recipe, handover = _producer(tmp_path)
    _during_save(tmp_path, f'rm -rf "{handover}"; mkdir "{handover}"; echo other > "{handover}/pair.env"', save)
    result = _build(env, "--outputs", handover, recipe, "fake")
    assert result.returncode == 1, result.stderr
    assert _files(handover) == {"pair.env": b"other\n"}
    assert f"left {handover} as it is" in result.stderr, result.stderr


def test_file_put_in_the_way_is_not_overwritten(tmp_path):
    handover = tmp_path / "handover"
    env, recipe = _vm_env(tmp_path, 'echo one > build-outputs/one; cp build-outputs/one build-outputs/two',
                          f'echo mine > "{handover}/two"', OUTPUTS="one two")
    result = _build(env, "--outputs", handover, recipe, "fake")
    assert result.returncode == 1, result.stderr
    assert "backend_save" not in _calls(tmp_path)
    assert _files(handover) == {"two": b"mine\n"}


def test_directory_made_during_the_checks_is_left_alone(tmp_path):
    env, recipe, handover = _producer(tmp_path)
    cloud = tmp_path / "bin" / "fake-cloud"
    cloud.write_text(cloud.read_text().replace("#!/bin/sh\n", f'#!/bin/sh\n[ "$1" != resolve ] || mkdir "{handover}"\n'))
    result = _build(env, "--outputs", handover, recipe, "fake")
    assert result.returncode == 1, result.stderr
    assert "backend_start" not in _calls(tmp_path) and "backend_destroy" not in _calls(tmp_path)
    assert handover.is_dir()


# --- outputs that cannot be finished, or hold things up --------------------------

# How the operator, or the disk, spoils the directory during the save.
SPOILED = {
    "changed": 'echo changed > "{0}/pair.env"',
    "removed-file": 'rm "{0}/pair.env"',
    "removed-directory": 'rm -r "{0}"',
    "image-is-there": 'echo x > "{0}/IMAGE"',
}


@pytest.mark.parametrize("name", SPOILED)
@pytest.mark.parametrize("proof", ["off", "boot"])
def test_good_image_without_usable_outputs(tmp_path, name, proof):
    env, recipe, handover = _producer(tmp_path, PROOF=proof)
    _during_save(tmp_path, SPOILED[name].format(handover), "true")
    result = _build(env, "--outputs", handover, recipe, "fake")
    assert result.returncode == 1, result.stderr
    # The image is logged and printed as ever, and nothing of it is rejected.
    row = _build_log(tmp_path).read_text().splitlines()[1].split("\t")
    assert result.stdout == f"fake: {{image: {row[2]}, disk_gb: 20}}\n"
    assert _backend_calls(tmp_path, "reject") == []
    assert re.search(rf"image {row[2]} is good.*no usable outputs", result.stderr), result.stderr
    assert result.stderr.splitlines()[-1] == (
        f"[image-build] FAILED during publish outputs (exit 1), after image {row[2]} was saved and logged")
    assert f"outputs: {handover}\n" not in result.stderr
    if name == "image-is-there":
        assert _files(handover) == {"IMAGE": b"x\n"}
    else:
        assert not handover.exists()


@pytest.mark.parametrize("tool, text", [("mv", "IMAGE"), ("rmdir", "handover")])
def test_stalled_directory_holds_up_neither_vm_nor_image(tmp_path, tool, text):
    # The file system under the directory stops answering: when IMAGE is
    # written, or when a failed build removes what it had.
    env, recipe, handover = _producer(tmp_path, PROOF="boot")
    if tool == "rmdir":
        env["FAKE_PROOF_RESULT"] = "failed\nssh is on"
    real = shutil.which(tool)
    _tool(tmp_path / "bin", tool, f'case "$*" in *{text}*)\n'
                                  '  echo "stalled" >> "$CALL_LOG"; trap "" TERM; PATH=/usr/bin:/bin\n'
                                  f'  sleep 100; exit 1 ;;\nesac\nexec {real} "$@"\n')
    result = _build(env, "--outputs", handover, recipe, "fake")
    assert result.returncode == 1, result.stderr
    calls = _calls(tmp_path)
    before, after = calls.split("stalled\n")
    assert before.count("fake-cloud destroy vm-") == 2 and after.count("fake-cloud destroy") == 0, calls
    assert not (handover / "IMAGE").exists()
    if tool == "mv":
        assert "no usable outputs" in result.stderr
        assert len(_build_log(tmp_path).read_text().splitlines()) == 2
        assert not handover.exists()
    else:
        assert before.count("fake-cloud reject ") == 1, calls
        assert f"could not remove {handover}" in result.stderr


def test_outputs_survive_a_failed_build_log(tmp_path):
    env, recipe, handover = _producer(tmp_path)
    # The log's directory cannot be made: a file is in its place.
    (tmp_path / "course" / "coursework").write_text("")
    result = _build(env, "--outputs", handover, recipe, "fake")
    assert result.returncode == 1, result.stderr
    assert "FAILED during write build log" in result.stderr
    assert {p.name for p in handover.iterdir()} == {"pair.env", "IMAGE"}
    assert _image_file(handover)["image"] == _backend_calls(tmp_path, "save")[0][0]


# --- refusals ---------------------------------------------------------------------

def _refused(tmp_path: Path, result, says: str) -> None:
    assert result.returncode == 2, result.stderr
    assert says in result.stderr, result.stderr
    assert "backend_start" not in _calls(tmp_path)
    assert list((tmp_path / "tmp").iterdir()) == []


@pytest.mark.parametrize("outputs", [
    "../pair.env", "sub/pair.env", ".hidden", "-rf", "a.env 'b c'", "a;b", "a.env a.env", "IMAGE", "a.env image",
    "a.env A.env", "*", " ", "a.env\n$(id)"])
def test_output_names_refused(tmp_path, outputs):
    env, recipe, handover = _producer(tmp_path, outputs=outputs)
    _refused(tmp_path, _build(env, "--outputs", handover, recipe, "fake"), "OUTPUTS")
    assert not handover.exists()


def test_output_names_on_several_lines(tmp_path):
    env, recipe, handover = _producer(tmp_path, {"a": b"1", "b": b"2"}, outputs="a\n\tb\n")
    result = _build(env, "--outputs", handover, recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert {p.name for p in handover.iterdir()} == {"a", "b", "IMAGE"}


REFUSED_DIRS = {
    "exists": ("handover", "exists"),
    "file": ("a-file", "exists"),
    "dangling-symlink": ("dangling", "exists"),
    "no-parent": ("nowhere/handover", "does not exist"),
    "in-the-repo": ("course/handover", "inside the recipe's repo"),
    "in-the-repo-through-a-symlink": ("alias/handover", "inside the recipe's repo"),
    "in-the-repo-with-dots": ("tmp/../course/labs/../handover", "inside the recipe's repo"),
    "dot": ("nowhere/.", "does not exist"),
}


@pytest.mark.parametrize("mode", [(), ("--check",), ("--dry-run",)], ids=["build", "check", "dry-run"])
@pytest.mark.parametrize("name", REFUSED_DIRS)
def test_outputs_refused(tmp_path, name, mode):
    path, says = REFUSED_DIRS[name]
    env, recipe, handover = _producer(tmp_path)
    if name == "exists":
        handover.mkdir()
    (tmp_path / "a-file").write_text("")
    (tmp_path / "dangling").symlink_to("nothing")
    (tmp_path / "alias").symlink_to("course/labs")
    before = _files(tmp_path / "course")
    result = _build(env, *mode, "--outputs", f"{tmp_path}/{path}", recipe, "fake")
    _refused(tmp_path, result, says)
    assert "--outputs" in result.stderr
    assert _files(tmp_path / "course") == before
    assert handover.exists() == (name == "exists")


def test_outputs_parent_must_be_writable(tmp_path):
    env, recipe, _ = _producer(tmp_path)
    parent = tmp_path / "read-only"
    parent.mkdir(mode=0o500)
    if os.access(parent, os.W_OK):
        pytest.skip("root writes anywhere")
    _refused(tmp_path, _build(env, "--outputs", parent / "handover", recipe, "fake"), "not writable")


def test_outputs_and_its_option_go_together(tmp_path):
    env, recipe, handover = _producer(tmp_path / "recipe-only")
    _refused(tmp_path / "recipe-only", _build(env, recipe, "fake"), "--outputs")
    env, recipe = _build_env(tmp_path / "option-only")
    _refused(tmp_path / "option-only", _build(env, "--outputs", handover, recipe, "fake"), "OUTPUTS")
    # A value from the environment or the config is not the recipe's.
    _refused(tmp_path / "option-only", _build(dict(env, OUTPUTS="a"), "--outputs", handover, recipe, "fake"), "OUTPUTS")
    _append(Path(env["IMAGE_BUILD_CONFIG"]), "OUTPUTS=a\n")
    _refused(tmp_path / "option-only", _build(env, recipe, "fake"), "sets OUTPUTS, a recipe key")
    assert not handover.exists()


@pytest.mark.parametrize("name", ["build-outputs", "build-inputs", "Build-Outputs"])
def test_payload_may_not_hold_the_directories(tmp_path, name):
    env, recipe, handover = _producer(tmp_path)
    (recipe.parent / "payload" / name).mkdir()
    _refused(tmp_path, _build(env, "--outputs", handover, recipe, "fake"), f"payload/{name}")


@pytest.mark.parametrize("args", [
    ("--reap", "fake", "--outputs", "x"), ("--outputs",), ("--outputs", "", "recipe", "fake")])
def test_outputs_usage(tmp_path, args):
    env, _ = _build_env(tmp_path)
    result = _build(env, *args)
    assert result.returncode == 2 and "Usage:" in result.stderr and "unknown option" not in result.stderr
    assert "backend_" not in _calls(tmp_path)


@pytest.mark.parametrize("path", ["new dir", "new dir///", "./sub/../new dir", "-new"])
def test_outputs_path_forms(tmp_path, path):
    env, recipe, _ = _producer(tmp_path)
    (tmp_path / "cwd" / "sub").mkdir(parents=True)
    env["CDPATH"] = str(tmp_path)
    result = subprocess.run(["bash", str(IMAGE_BUILD / "build_image.sh"), "--outputs", path, str(recipe), "fake"],
                            env=env, cwd=tmp_path / "cwd", capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    handover = tmp_path / "cwd" / path.rstrip("/")
    assert SECRET in (handover / "pair.env").read_text() and (handover / "IMAGE").is_file()
    assert f"outputs: {(tmp_path / 'cwd').resolve()}/{handover.name}\n" in result.stderr


@pytest.mark.parametrize("mode", ["--check", "--dry-run"])
@pytest.mark.parametrize("os_family", ["linux", "windows"])
def test_outputs_check_and_dry_run_create_nothing(tmp_path, mode, os_family):
    env, recipe = _vm_env(tmp_path, os_family=os_family, OUTPUTS="pair.env")
    handover = tmp_path / "handover"
    result = _build(env, mode, "--outputs", handover, recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert not handover.exists()
    assert list((tmp_path / "tmp").iterdir()) == []
    assert _remote_commands(_calls(tmp_path)) == []
    if mode == "--dry-run":
        printed = [line for line in result.stderr.splitlines() if line.startswith("DRY-RUN: ")]
        assert any(line.startswith("DRY-RUN: ssh ") and "image-build-output" in line for line in printed), printed
        assert any(str(handover / "IMAGE") in line for line in printed), printed


def test_kept_vm_leaves_no_outputs(tmp_path):
    env, recipe = _vm_env(tmp_path, verify=f"echo {SECRET} > build-outputs/a", OUTPUTS="a b")
    env["HOME"] = str(tmp_path / "home")
    (tmp_path / "home").mkdir()
    result = _build(env, "--keep-on-failure", "--outputs", tmp_path / "handover", recipe, "fake")
    assert result.returncode == 1 and "is kept. To log in:" in result.stderr, result.stderr
    assert "fake-cloud destroy" not in _calls(tmp_path)
    assert not (tmp_path / "handover").exists()


# --- the consumer: INPUTS, INPUTS_FROM and --inputs -------------------------------

PREFIX = "example-dc"
FROM = f"{PREFIX}-abc1234-202612230900"


def _handover(directory: Path, files: dict, image=FROM, backend="fake", commit="abc1234") -> Path:
    """A directory as a build with --outputs leaves it."""
    directory.mkdir(mode=0o700)
    for name, data in {**files, "IMAGE": f"image={image}\nbackend={backend}\ncommit={commit}\n".encode()}.items():
        (directory / name).write_bytes(data)
        (directory / name).chmod(0o600)
    return directory


def _consumer(tmp_path: Path, keep: str = "", os_family: str = "linux", **recipe):
    """A recipe that takes pair.env; its scripts copy it out of the VM, once
    for each time they run: seen.setup.1, seen.verify.1, seen.verify.2."""
    seen = ('n=1; while [ -e "{0}.$n" ]; do n=$((n + 1)); done; mkdir -p "{0}.$n"; cp build-inputs/* "{0}.$n/"')
    keys = {"INPUTS": "pair.env", "INPUTS_FROM": PREFIX, **recipe}
    keys = {key: value for key, value in keys.items() if value is not None}
    return _vm_env(tmp_path, seen.format(tmp_path / "seen.setup") + f"\n{keep}", seen.format(tmp_path / "seen.verify"),
                   os_family, **keys)


def test_inputs_are_uploaded_beside_the_payload(tmp_path):
    files = {"pair.env": BINARY, "full.bin": os.urandom(MAX), "not-named": b"stays here"}
    handover = _handover(tmp_path / "handover", files)
    env, recipe = _consumer(tmp_path, INPUTS="pair.env full.bin")
    result = _build(env, "--inputs", handover, recipe, "fake")
    assert result.returncode == 0, result.stderr
    named = {name: files[name] for name in ("pair.env", "full.bin")}
    assert _files(tmp_path / "seen.setup.1") == named and _files(tmp_path / "seen.verify.1") == named
    assert f"inputs from {FROM}\n" in result.stderr
    assert re.search(rf"pair\.env\W+{len(BINARY)} bytes", result.stderr), result.stderr
    assert list((tmp_path / "tmp").iterdir()) == []


def test_inputs_contents_are_never_printed(tmp_path):
    handover = _handover(tmp_path / "handover", {"pair.env": SECRET.encode()})
    env, recipe = _consumer(tmp_path)
    # The archive as it leaves the build host: only its owner may read it.
    scp = tmp_path / "bin" / "scp"
    scp.write_text(scp.read_text() + 'case "$src" in */build-inputs.tgz) stat -c "%a" "$(dirname "$src")" '
                                     '"$(dirname "$src")"/inputs/build-inputs/* >> "$CALL_LOG.modes" ;; esac\n')
    result = _build(env, "--inputs", handover, recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert SECRET not in result.stdout + result.stderr + _calls(tmp_path)
    assert Path(env["CALL_LOG"] + ".modes").read_text() == "700\n600\n"


def test_inputs_are_uploaded_again_after_a_reboot(tmp_path):
    handover = _handover(tmp_path / "handover", {"pair.env": BINARY})
    env, recipe = _consumer(tmp_path, "exit 100")
    result = _build(env, "--inputs", handover, recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert "/tmp/image-build is gone" in result.stderr
    assert _files(tmp_path / "seen.verify.1") == {"pair.env": BINARY}


def test_inputs_reach_a_verify_proof(tmp_path):
    handover = _handover(tmp_path / "handover", {"pair.env": BINARY})
    env, recipe = _consumer(tmp_path, PROOF="verify")
    result = _build(env, "--inputs", handover, recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "seen.setup.2").exists()
    assert _files(tmp_path / "seen.verify.2") == {"pair.env": BINARY}


def test_inputs_windows_commands(tmp_path):
    handover = _handover(tmp_path / "handover", {"pair.env": BINARY})
    env, recipe = _consumer(tmp_path, os_family="windows")
    result = _build(env, "--inputs", handover, recipe, "fake")
    assert result.returncode == 0, result.stderr
    remote = Path(env["CALL_LOG"] + ".remote").read_text().split("\0")
    # As the payload's own archive: tar.exe, or .NET where Windows has none.
    (extract,) = [c for c in remote if "-xzf" in c and "build-inputs.tgz" in c]
    assert "tar.exe -xzf C:\\image-build\\build-inputs.tgz -C C:\\image-build }" in extract
    assert "expand_payload.ps1 -Archive C:\\image-build\\build-inputs.tgz -Destination C:\\image-build" in extract
    assert [c for c in remote if "Remove-Item -Force C:\\image-build\\build-inputs.tgz" in c]
    assert any(line.endswith("/build-inputs.tgz Administrator@192.0.2.10:C:/image-build/build-inputs.tgz")
               for line in _remote_commands(_calls(tmp_path), "scp"))
    listing = subprocess.run(["tar", "-tzf", str(tmp_path / "sink" / "build-inputs.tgz")], capture_output=True, text=True)
    assert listing.stdout.split() == ["build-inputs/", "build-inputs/pair.env"]


def test_inputs_upload_is_retried(tmp_path):
    handover = _handover(tmp_path / "handover", {"pair.env": BINARY})
    env, recipe = _consumer(tmp_path)
    env.update(FAKE_SCP_FAIL_ON="build-inputs.tgz", FAKE_SCP_FAIL_RC="255", FAKE_SCP_FAIL_TIMES="2")
    result = _build(env, "--inputs", handover, recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert "copy build-inputs.tgz lost its SSH connection" in result.stderr
    assert _files(tmp_path / "seen.setup.1") == {"pair.env": BINARY}


def test_payload_exclude_does_not_drop_an_input(tmp_path):
    handover = _handover(tmp_path / "handover", {"pair.env": BINARY})
    env, recipe = _consumer(tmp_path, PAYLOAD_EXCLUDE="pair.env build-inputs *.tgz")
    # Nor does a file of the payload take the place of what carries them.
    (recipe.parent / "payload" / "pair.env").write_text("the payload's")
    result = _build(env, "--inputs", handover, recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert _files(tmp_path / "seen.setup.1") == {"pair.env": BINARY}


def test_payload_keeps_a_file_named_like_the_archive(tmp_path):
    handover = _handover(tmp_path / "handover", {"pair.env": BINARY})
    env, recipe = _consumer(tmp_path, 'grep -q "of the payload" build-inputs.tgz')
    (recipe.parent / "payload" / "build-inputs.tgz").write_text("of the payload")
    result = _build(env, "--inputs", handover, recipe, "fake")
    assert result.returncode == 0, result.stderr


def _spoil(directory: Path, name: str) -> None:
    file = directory / "pair.env"
    if name == "no-directory":
        shutil.rmtree(directory)
    elif name == "no-IMAGE":
        (directory / "IMAGE").unlink()
    elif name == "IMAGE-cut":
        (directory / "IMAGE").write_text(f"image={FROM}\n")
    elif name == "IMAGE-symlink":
        (directory / "IMAGE").rename(directory / "other")
        (directory / "IMAGE").symlink_to("other")
    elif name == "missing":
        file.unlink()
    elif name == "empty":
        file.write_bytes(b"")
    elif name == "too-large":
        file.write_bytes(b"x" * (MAX + 1))
    else:
        file.unlink()
        {"directory": file.mkdir, "fifo": lambda: os.mkfifo(file),
         "symlink": lambda: file.symlink_to("IMAGE")}[name]()


SPOILED_INPUTS = {
    "no-directory": "is not a directory", "no-IMAGE": "has no IMAGE file", "IMAGE-cut": "IMAGE is not",
    "IMAGE-symlink": "has no IMAGE file", "missing": "pair.env is missing", "empty": "pair.env is empty",
    "too-large": f"pair.env is larger than {MAX} bytes", "directory": "pair.env is not a regular file",
    "fifo": "pair.env is not a regular file", "symlink": "pair.env is not a regular file",
}
# The IMAGE file: (what it has, what the refusal names)
WRONG_IMAGES = {
    "other-prefix": ({"image": "example-other-abc1234-202612230900"}, "example-other-abc1234-202612230900"),
    "longer-prefix": ({"image": f"{PREFIX}-two-abc1234-202612230900"}, f"{PREFIX}-two-abc1234-202612230900"),
    "shorter-prefix": ({"image": "example-abc1234-202612230900"}, "example-abc1234-202612230900"),
    "no-minute": ({"image": f"{PREFIX}-abc1234-2026"}, f"{PREFIX}-abc1234-2026"),
    "other-backend": ({"backend": "proxmox"}, "proxmox"),
}


@pytest.mark.parametrize("mode", [(), ("--check",), ("--dry-run",)], ids=["build", "check", "dry-run"])
@pytest.mark.parametrize("name", [*SPOILED_INPUTS, *WRONG_IMAGES])
def test_inputs_refused(tmp_path, name, mode):
    image, says = WRONG_IMAGES.get(name, ({}, SPOILED_INPUTS.get(name)))
    handover = _handover(tmp_path / "handover", {"pair.env": BINARY}, **image)
    if name in SPOILED_INPUTS:
        _spoil(handover, name)
    env, recipe = _consumer(tmp_path)
    result = _build(env, *mode, "--inputs", handover, recipe, "fake")
    _refused(tmp_path, result, says)
    assert "backend_" not in _calls(tmp_path)


@pytest.mark.parametrize("keys, option, says", [
    ({}, False, "--inputs"),
    ({"INPUTS": None}, True, "INPUTS"),
    ({"INPUTS_FROM": None}, True, "INPUTS_FROM"),
    ({"INPUTS": None, "INPUTS_FROM": None}, True, "INPUTS"),
    ({"INPUTS": "../pair.env"}, True, "INPUTS"),
    ({"INPUTS": "IMAGE"}, True, "INPUTS"),
    ({"INPUTS_FROM": ".*"}, True, "INPUTS_FROM"),
    ({"INPUTS_FROM": f"{PREFIX} x"}, True, "INPUTS_FROM"),
], ids=["no-option", "from-alone", "inputs-alone", "option-alone", "path", "IMAGE", "pattern", "two"])
def test_inputs_recipe_and_option_refused(tmp_path, keys, option, says):
    handover = _handover(tmp_path / "handover", {"pair.env": BINARY})
    env, recipe = _consumer(tmp_path, **keys)
    result = _build(env, *(("--inputs", handover) if option else ()), recipe, "fake")
    _refused(tmp_path, result, says)


@pytest.mark.parametrize("name", ["build-outputs", "build-inputs"])
def test_consumer_payload_may_not_hold_the_directories(tmp_path, name):
    handover = _handover(tmp_path / "handover", {"pair.env": BINARY})
    env, recipe = _consumer(tmp_path)
    (recipe.parent / "payload" / name).write_text("")
    _refused(tmp_path, _build(env, "--inputs", handover, recipe, "fake"), f"payload/{name}")


def test_reap_takes_no_inputs(tmp_path):
    env, _ = _build_env(tmp_path)
    result = _build(env, "--reap", "fake", "--inputs", tmp_path)
    assert result.returncode == 2 and "Usage:" in result.stderr and "unknown option" not in result.stderr
    assert "backend_" not in _calls(tmp_path)


@pytest.mark.parametrize("mode", ["--check", "--dry-run"])
def test_inputs_check_and_dry_run_leave_nothing(tmp_path, mode):
    handover = _handover(tmp_path / "handover", {"pair.env": SECRET.encode()})
    env, recipe = _consumer(tmp_path)
    result = _build(env, mode, "--inputs", f"{handover}/", recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert f"inputs from {FROM}\n" in result.stderr and SECRET not in result.stderr
    assert _remote_commands(_calls(tmp_path)) == []
    assert list((tmp_path / "tmp").iterdir()) == []


def test_inputs_are_read_once(tmp_path):
    handover = _handover(tmp_path / "handover", {"pair.env": BINARY})
    env, recipe = _consumer(tmp_path, PROOF="verify")
    # Gone before the VM exists; the last upload is the proof's.
    cloud = tmp_path / "bin" / "fake-cloud"
    cloud.write_text(cloud.read_text().replace("#!/bin/sh\n", f'#!/bin/sh\nrm -rf "{handover}"\n'))
    result = _build(env, "--inputs", handover, recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert not handover.exists()
    assert _files(tmp_path / "seen.verify.2") == {"pair.env": BINARY}


def test_builds_share_one_directory(tmp_path):
    # Two recipes take the same file, and one of them another one as well.
    files = {"pair.env": BINARY, "ca.crt": b"a certificate\n"}
    env, recipe, handover = _producer(tmp_path / "producer", files, IMAGE_PREFIX=PREFIX)
    assert _build(env, "--outputs", handover, recipe, "fake").returncode == 0
    before = (_files(handover), _modes(handover))
    for name, inputs in (("first", "pair.env"), ("second", "pair.env ca.crt")):
        env, recipe = _consumer(tmp_path / name, IMAGE_PREFIX=f"example-{name}", INPUTS=inputs)
        result = _build(env, "--inputs", handover, recipe, "fake")
        assert result.returncode == 0, result.stderr
        assert _files(tmp_path / name / "seen.setup.1") == {n: files[n] for n in inputs.split()}
        assert (_files(handover), _modes(handover)) == before


def test_pair_builds_in_one_line(tmp_path):
    # Real git, one repo, and nothing committed between the two builds.
    env, producer = _vm_env(tmp_path, 'if [ -d build-outputs ]; then od -An -N16 -tx1 /dev/urandom > build-outputs/pair.env\n'
                                      'cp build-outputs/pair.env "$FAKE_VM/../made"; fi\n'
                                      'if [ -d build-inputs ]; then cp build-inputs/pair.env "$FAKE_VM/../taken"; fi',
                            IMAGE_PREFIX=PREFIX, OUTPUTS="pair.env")
    consumer = producer.with_name("consumer.env")
    consumer.write_text(producer.read_text().replace("OUTPUTS=pair.env", f"INPUTS=pair.env\nINPUTS_FROM={PREFIX}")
                        .replace(f"IMAGE_PREFIX={PREFIX}", "IMAGE_PREFIX=example-srv"))
    (tmp_path / "bin" / "git").unlink()
    repo = tmp_path / "course"
    for args in (("init", "-q"), ("add", "-A"), ("commit", "-q", "-m", "recipes")):
        _git(repo, *args)
    build = f'bash "{IMAGE_BUILD / "build_image.sh"}"'
    line = f'{build} --outputs "{tmp_path}/pair" "{producer}" fake && {build} --inputs "{tmp_path}/pair" "{consumer}" fake'
    result = subprocess.run(["bash", "-c", line], env=env, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "taken").read_bytes() == (tmp_path / "made").read_bytes()
    rows = [row.split("\t") for row in _build_log(tmp_path).read_text().splitlines()[1:]]
    assert [row[3].rsplit("-", 2)[0] for row in rows] == [PREFIX, "example-srv"]
    assert f"inputs from {rows[0][3]}\n" in result.stderr
    assert "dirty" not in "".join(row[6] for row in rows)


def test_one_build_takes_and_hands_over(tmp_path):
    handover = _handover(tmp_path / "handover", {"pair.env": BINARY})
    env, recipe = _consumer(tmp_path, "cat build-inputs/pair.env build-inputs/pair.env > build-outputs/twice", OUTPUTS="twice")
    result = _build(env, "--inputs", handover, "--outputs", tmp_path / "next", recipe, "fake")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "next" / "twice").read_bytes() == BINARY * 2


# --- a recipe with none of the keys -------------------------------------------------

def _record(tmp_path: Path) -> str:
    """Every command and all output of builds without the keys."""
    record = []
    for os_family in ("linux", "windows"):
        for options in ((), ("--dry-run",)):
            sub = tmp_path / f"{os_family}{len(options)}"
            env, recipe = _build_env(sub, os_family, PROOF="verify", PAYLOAD_EXCLUDE="packer *.iso")
            result = _build(env, *options, recipe, "fake")
            assert result.returncode == 0, result.stderr
            text = _normalised("\n".join([_calls(sub), result.stderr, result.stdout]), sub)
            # Nor how long a step took, or whether the cleanup took a second.
            text = re.sub(r"\b\d+:\d\d:\d\d\b", "<time>", re.sub(r".*  cleanup\n", "", text))
            record.append(f"# {os_family} {' '.join(options)}".rstrip() + "\n" + text)
    return "\n".join(record)


def test_recipe_without_handover_is_unchanged(tmp_path):
    # The fixture was recorded with the builder as it was before OUTPUTS and
    # INPUTS existed.
    assert _record(tmp_path) == NO_HANDOVER.read_text()
