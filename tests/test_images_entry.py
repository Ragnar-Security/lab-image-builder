import fcntl
import json
import multiprocessing

import pytest


NAME = "example-lab"
AWS = {"image_id": "ami-0123456789abcdef0"}
GCP = {"image": "projects/example/global/images/example-lab"}


def test_concurrent_writers_for_two_backends_keep_both_keys(tmp_path):
    from scripts.image_build import images_entry

    path = tmp_path / f"{NAME}.json"
    ctx = multiprocessing.get_context("fork")
    replacing, release, contended = (ctx.Event() for _ in range(3))

    def write_aws():
        replace = images_entry.os.replace

        def pause_before_replace(source, target):
            replacing.set()
            if not release.wait(5):
                raise TimeoutError("second writer did not reach the lock")
            replace(source, target)

        images_entry.os.replace = pause_before_replace
        images_entry.update_entry(path, NAME, "aws", AWS)

    def write_gcp():
        # Probe from a different process while the first writer has read the
        # file but has not replaced it. A lock on the replaced inode is unsafe.
        with (tmp_path / f"{NAME}.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                contended.set()
        images_entry.update_entry(path, NAME, "gcp", GCP)

    first, second = (ctx.Process(target=target) for target in (write_aws, write_gcp))
    first.start()
    try:
        assert replacing.wait(5), "first writer never reached its replace"
        second.start()
        assert contended.wait(5), "first writer did not hold the shared lock through replace"
    finally:
        release.set()
        for child in (first, second):
            if child.pid is not None:
                child.join(5)
                if child.is_alive():
                    child.kill()
                    child.join()
    assert first.exitcode == second.exitcode == 0
    assert json.loads(path.read_text()) == {"images": {NAME: {"aws": AWS, "gcp": GCP}}}


@pytest.mark.parametrize("original", [
    '{"deployment_groups": []}\n',
    '{"images": {"example-lab": []}}\n',
    '{"images": {"example-lab": {"azure": {"image_id": "wrong-key"}}}}\n',
    '{"images": {"example-lab": {"aws": {}, "aws": {}}}}\n',
    'images: {}\n',
])
def test_refuses_foreign_format(tmp_path, original):
    from scripts.image_build import images_entry

    path = tmp_path / f"{NAME}.json"
    path.write_text(original)
    with pytest.raises(ValueError, match="pending image entry"):
        images_entry.update_entry(path, NAME, "aws", AWS)
    assert path.read_text() == original


def test_atomic_replace_survives_failure(tmp_path, monkeypatch):
    from scripts.image_build import images_entry

    path = tmp_path / f"{NAME}.json"
    previous = {"images": {NAME: {"aws": {"image_id": "ami-00000000000000000"}, "gcp": GCP}}}
    original = json.dumps(previous).encode()
    path.write_bytes(original)

    def fail_replace(source, target):
        assert target == path
        assert source.parent == path.parent and source != path
        assert path.read_bytes() == original
        assert json.loads(source.read_text()) == {"images": {NAME: {"aws": AWS, "gcp": GCP}}}
        raise OSError("injected replace failure")

    with monkeypatch.context() as patch:
        patch.setattr(images_entry.os, "replace", fail_replace)
        with pytest.raises(OSError, match="injected replace failure"):
            images_entry.update_entry(path, NAME, "aws", AWS)
    assert path.read_bytes() == original
    assert set(tmp_path.iterdir()) == {path, tmp_path / f"{NAME}.lock"}

    path.chmod(0o640)
    images_entry.update_entry(path, NAME, "aws", AWS)
    assert json.loads(path.read_text()) == {"images": {NAME: {"aws": AWS, "gcp": GCP}}}
    # A replaced entry keeps its mode; a new one is readable by the portal.
    assert path.stat().st_mode & 0o777 == 0o640
    fresh = tmp_path / "fresh.json"
    images_entry.update_entry(fresh, NAME, "aws", AWS)
    assert fresh.stat().st_mode & 0o777 == 0o644
