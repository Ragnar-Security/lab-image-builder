"""Write one backend result to a pending catalog v2 JSON fragment."""

import argparse
import fcntl
import json
import os
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path


CLOUD_IMAGE_KEYS = {"aws": "image_id", "gcp": "image", "azure": "image"}


def _text(value):
    return isinstance(value, str) and bool(value)


def _valid_location(backend, location):
    if not isinstance(location, Mapping):
        return False
    if backend != "proxmox":
        key = CLOUD_IMAGE_KEYS.get(backend)
        return key is not None and location.keys() == {key} and _text(location[key])
    if not location:
        return False
    for node, entry in location.items():
        if not _text(node):
            return False
        if isinstance(entry, Mapping):
            if entry.keys() - {"vmid", "name"} or ("name" in entry and not _text(entry["name"])):
                return False
            entry = entry.get("vmid")
        if type(entry) is not int or entry <= 0:
            return False
    return True


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _read_images(path):
    if path.is_symlink():
        raise ValueError(f"{path}: a pending image entry must not be a symlink")
    try:
        with path.open(encoding="utf-8") as source:
            document = json.load(source, object_pairs_hook=_unique_keys)
    except FileNotFoundError:
        return {}
    except ValueError as exc:
        raise ValueError(f"{path}: not a pending image entry: {exc}") from exc

    images = document.get("images") if isinstance(document, dict) else None
    if (not isinstance(images, dict) or document.keys() != {"images"} or not images
            or not all(_text(name) and isinstance(backends, dict)
                       and all(_valid_location(backend, location) for backend, location in backends.items())
                       for name, backends in images.items())):
        raise ValueError(f"{path}: not a pending image entry (expected an images mapping of backend locations)")
    return images


def _replace(path, document):
    # Keep an existing file's mode; a new file is readable by the portal's
    # user, which runs the promotion (mkstemp alone would leave it 0600).
    try:
        mode = path.stat().st_mode & 0o777
    except FileNotFoundError:
        mode = 0o644
    fd, filename = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    temp = Path(filename)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(document, output, indent=2)
            output.write("\n")
            # On disk before the rename, so a crash never leaves an empty entry.
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temp, mode)
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def update_entry(path: Path, name: str, backend: str, location: Mapping) -> None:
    """Replace this backend's location without losing other writers' entries."""
    directory = path.parent.resolve(strict=True)
    if "images.d" in path.parent.parts or "images.d" in directory.parts:
        raise ValueError(f"{path}: cannot write to live images.d; use a pending directory")
    path = directory / path.name
    if not _text(name) or not _valid_location(backend, location):
        raise ValueError(f"{path}: invalid pending image entry for {name!r} on {backend!r}")

    # Lock a stable inode, not the JSON file we replace. Leave it in place
    # so a later writer cannot create a new lock while someone holds this one.
    lock_path = path.with_suffix(".lock")
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
    with os.fdopen(os.open(lock_path, flags, 0o600), "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        images = _read_images(path)
        images.setdefault(name, {})[backend] = dict(location)
        _replace(path, {"images": images})


def _location(backend, image_id, image_name):
    if backend in CLOUD_IMAGE_KEYS:
        return {CLOUD_IMAGE_KEYS[backend]: image_id}
    if backend != "proxmox":
        raise ValueError(f"unsupported catalog backend {backend!r}")

    nodes = {}
    for pair in image_id.split(","):
        node, _, vmid = pair.partition(":")
        if not node or node in nodes or not vmid.isascii() or not vmid.isdecimal():
            raise ValueError("Proxmox image ID must contain a build and replica node with their VMIDs")
        nodes[node] = {"vmid": int(vmid), "name": image_name}
    if len(nodes) != 2:
        raise ValueError("Proxmox image ID must contain a build and replica node with their VMIDs")
    return nodes


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    # `--check PATH` reads an existing entry the way a write would and writes
    # nothing, so a build can find a bad pending file before it starts a VM.
    if argv[:1] == ["--check"]:
        if len(argv) != 2:
            print("usage: images_entry.py --check PATH", file=sys.stderr)
            return 2
        try:
            _read_images(Path(argv[1]))
        except (OSError, ValueError) as exc:
            print(f"images_entry.py: {exc}", file=sys.stderr)
            return 1
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("path", type=Path)
    parser.add_argument("name")
    parser.add_argument("backend")
    parser.add_argument("image_id")
    parser.add_argument("image_name")
    args = parser.parse_args(argv)
    try:
        location = _location(args.backend, args.image_id, args.image_name)
        if args.dry_run:
            print(f"DRY-RUN: pending catalog entry {args.path}: "
                  + json.dumps({"images": {args.name: {args.backend: location}}}))
        else:
            update_entry(args.path, args.name, args.backend, location)
    except (OSError, ValueError) as exc:
        print(f"{parser.prog}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
