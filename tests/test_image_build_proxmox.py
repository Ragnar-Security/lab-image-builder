"""The Proxmox backend of the image builder, and sync_template.sh's fixed
target VMID. A fake `ssh` plays the Proxmox cluster: a command sent to a node
runs in a real `sh` whose PATH holds fake node tools (qm, pvesh, vzdump, ...)
acting on a JSON state file, so a remote script behaves as it would on the
node and every tool invocation is logged.

The VMID block is the point of most of these tests: build VMs only in
8000-8499 with the replica at +500, and no command ever names a VMID >= 9000
(the portal's allocator takes the cluster's highest VMID as a high-water mark)."""

import base64
import json
import os
import pty
import re
import shlex
import signal
import subprocess
import time
from pathlib import Path

import pytest

from tests.test_image_build import ROOT, IMAGE_BUILD, _build, _build_env, _build_log, _printed_command, _tool

BACKENDS = IMAGE_BUILD / "backends"
SYNC = ROOT / "scripts" / "sync_template.sh"
HOSTS = {"pve-host.invalid": "pve", "pve2-host.invalid": "pve2"}
PVE_CONFIG = (
    "PVE_HOST=pve-host.invalid\n"
    "PVE_NODE=pve\n"
    "PVE_REPLICA_NODE=pve2\n"
    "PVE_REPLICA_HOST=pve2-host.invalid\n"
    "PVE_STORAGE=build-store\n"
    "PVE_REPLICA_STORAGE=replica-store\n"
    "PVE_BUILD_BRIDGE=vmbrtest\n"
    "PVE_BUILD_VLAN=999\n"
)
BASE_VMID = 8100
EXPIRED = "image-build=ib-202601010000-abcd image-build-expires=202601010400"
UNEXPIRED = "image-build=ib-209912310000-abcd image-build-expires=209912312359"
NODE_TOOLS = ("qm", "pvesh", "pvesm", "vzdump", "qmrestore", "pct", "scp", "ls", "du", "rm", "mkdir", "mv", "flock")

# One program, three roles by the name it runs as:
#   ssh   root@<host in FAKE_PVE_HOSTS> runs the command line in sh, as a node
#         would, with the node tools first on PATH (raw line logged to
#         $PVE_LOG.remote). Any other target is a build VM: every command
#         succeeds, and FAKE_SSH_FAIL_ON fails one, as in the core's fake.
#   <tool> a node tool on node $FAKE_PVE_NODE: logged to $PVE_LOG as
#         "<node>\t<command>" and acted on in $PVE_STATE.
# flock runs the real one, on a lock file next to $PVE_STATE instead of the
# node's. Each qm call that changes a build VM logs whether that VM's lock was
# held to $PVE_LOG.locks.
# FAKE_PVE_TAKEOVER="<when>|<guest JSON>": VMID 8000 changes hands (a guest of
# null: it is destroyed) when a command for the build VM contains <when>, or
# once `qm <when>` that made or changed 8000 is done. FAKE_PVE_TAKEOVER_VMID
# names another VMID; "<image>" in the guest is the name of the image being
# built, taken from the candidate at 8000.
# In a copy of a saved image, the result file reads "ok", or a finding when the
# running VM is on the node FAKE_PROOF_FAILS_ON names. Host keys carry the name
# of the running VM, its run ID, so every VM has its own.
# FAKE_PVE_FAIL="<node> <command prefix>" makes that node command fail;
# FAKE_PVE_LOST_REPLY=<the same> lets it do its work and then reports a failure;
# FAKE_PVE_UNREACHABLE=<node> makes every ssh to that node fail.
# FAKE_PVE_SCP=fail|hang: the transfer stops with only part of the file there.
# Each node has a storage of its own. FAKE_PVE_STORAGE is the cluster's answer
# about storages instead: any text, or JSON.
# FAKE_PVE_NO_BRIDGE=<node>: that node has no bridge. FAKE_PVE_BRIDGE_ERROR is
# what ls says instead of finding it.
FAKE_PVE = r'''#!/usr/bin/env python3
import fnmatch, json, os, shlex, shutil, subprocess, sys

prog, argv = os.path.basename(sys.argv[0]), sys.argv[1:]


def real(name):
    nodebin = os.environ["FAKE_PVE_NODEBIN"]
    path = os.pathsep.join(p for p in os.environ["PATH"].split(os.pathsep) if p != nodebin)
    return shutil.which(name, path=path)


def lock_file(vmid):
    return "%s.image-build-%s.lock" % (os.environ["PVE_STATE"], vmid)


def log_lock(sub, vmid):
    held = subprocess.run([real("flock"), "-n", lock_file(vmid), "true"]).returncode == 1
    with open(os.environ["PVE_LOG"] + ".locks", "a") as f:
        f.write("%s %s %s\n" % (sub, vmid, "held" if held else "free"))


def takeover(when, state):
    event, _, guest = os.environ.get("FAKE_PVE_TAKEOVER", "").partition("|")
    vmid = os.environ.get("FAKE_PVE_TAKEOVER_VMID", "8000")
    if event and event in when and not state.get("taken"):
        if "<image>" in guest:
            words = state["guests"]["8000"]["description"].split()
            guest = guest.replace("<image>", words[0][len("image-candidate="):])
        state["guests"].pop(vmid, None)
        if json.loads(guest):
            state["guests"][vmid] = json.loads(guest)
        state["taken"] = True


if prog == "ssh":
    with open(os.environ["CALL_LOG"], "a") as f:
        f.write("ssh " + " ".join(argv) + "\n")
    with_arg = {"-o", "-i", "-J", "-p", "-l", "-F"}
    i = 0
    while i < len(argv) and argv[i].startswith("-"):
        i += 2 if argv[i] in with_arg else 1
    target, cmd = argv[i], " ".join(argv[i + 1:])
    fail_on = os.environ.get("FAKE_SSH_FAIL_ON")
    if fail_on and fail_on in " ".join(argv):
        sys.exit(1)
    user, _, host = target.rpartition("@")
    nodes = json.loads(os.environ["FAKE_PVE_HOSTS"])
    if user != "root" or host not in nodes:
        # A build VM: it never reboots here, so its boot ID is constant.
        if "boot_id" in cmd or "StartTime" in cmd:
            print("boot-1")
        with open(os.environ["PVE_STATE"]) as f:
            state = json.load(f)
        up = [g for g in state["guests"].values() if g["name"].startswith("ib-") and g["status"] == "running"]
        if "ssh_host_" in cmd:
            print("ssh-ed25519 AAAA%s root@lab" % up[-1]["name"])
        if "image-proof" in cmd:
            bad = up[-1]["node"] == os.environ.get("FAKE_PROOF_FAILS_ON")
            print("failed\nbuild key present" if bad else "ok")
        takeover(cmd, state)
        with open(os.environ["PVE_STATE"], "w") as f:
            json.dump(state, f)
        sys.exit(0)
    if nodes[host] == os.environ.get("FAKE_PVE_UNREACHABLE"):
        print("ssh: connect to host %s port 22: No route to host" % host, file=sys.stderr)
        sys.exit(255)
    with open(os.environ["PVE_LOG"] + ".remote", "a") as f:
        f.write(nodes[host] + "\t" + cmd + "\0")
    env = dict(os.environ, FAKE_PVE_NODE=nodes[host],
               PATH=os.environ["FAKE_PVE_NODEBIN"] + ":" + os.environ["PATH"])
    sys.exit(subprocess.run(["sh", "-c", cmd], env=env, stdin=subprocess.DEVNULL).returncode)

if prog == "flock":
    # Not the script it runs, which spans lines; its commands are logged.
    at = argv.index("sh") - 1
    with open(os.environ["PVE_LOG"], "a") as f:
        f.write(os.environ["FAKE_PVE_NODE"] + "\t" + shlex.join(["flock"] + argv[:at + 1]) + "\n")
    vmid = argv[at][len("/run/lock/image-build-"):-len(".lock")]
    os.execv(real("flock"), ["flock"] + argv[:at] + [lock_file(vmid)] + argv[at + 1:])

node, w = os.environ["FAKE_PVE_NODE"], [prog] + argv
with open(os.environ["PVE_LOG"], "a") as f:
    f.write(node + "\t" + shlex.join(w) + "\n")
nodes = json.loads(os.environ["FAKE_PVE_HOSTS"])
path = os.environ["PVE_STATE"]
with open(path) as f:
    state = json.load(f)
guests = state["guests"]
dumps = state.setdefault("dumps", {}).setdefault(node, [])


def done(code=0):
    with open(path, "w") as f:
        json.dump(state, f)
    lost = os.environ.get("FAKE_PVE_LOST_REPLY")
    if lost and (node + " " + shlex.join(w)).startswith(lost):
        code = 255
    sys.exit(code)


def refuse(msg):
    print("fake pve: " + msg, file=sys.stderr)
    done(255)


def opts(words):
    out, k = {}, 0
    while k < len(words):
        if words[k].startswith("--"):
            out[words[k][2:]] = words[k + 1]
            k += 2
        else:
            k += 1
    return out


def description(vmid):
    override = os.environ.get("FAKE_PVE_DESC_OVERRIDE", "")
    if override.startswith(vmid + "="):
        return override[len(vmid) + 1:]
    return guests[vmid]["description"]


def local_vm(vmid):
    g = guests.get(vmid)
    if not g or g["node"] != node or g["type"] != "qemu" or vmid == vanished:
        refuse("Configuration file 'nodes/%s/qemu-server/%s.conf' does not exist" % (node, vmid))
    return g


fail = os.environ.get("FAKE_PVE_FAIL")
if fail and (node + " " + shlex.join(w)).startswith(fail):
    refuse("FAKE_PVE_FAIL")

# FAKE_PVE_VANISHED=<vmid>: listed by pvesh, but gone for qm and the
# /etc/pve probe (it was destroyed in between).
vanished = os.environ.get("FAKE_PVE_VANISHED", "")
if prog == "ls":
    shown = []
    if w[1] == "-t":
        shown = [d for d in reversed(dumps) if any(fnmatch.fnmatch(d, p) for p in w[2:])]
    elif w[1:] == ["-d", "/etc/pve/nodes"]:
        # FAKE_PVE_CLUSTERFS_DOWN: pmxcfs is not mounted.
        shown = [] if os.environ.get("FAKE_PVE_CLUSTERFS_DOWN") else ["/etc/pve/nodes"]
    elif w[1:] == ["-d", "/sys/class/net/vmbrtest"]:
        error = os.environ.get("FAKE_PVE_BRIDGE_ERROR")
        if os.environ.get("FAKE_PVE_NO_BRIDGE") == node:
            error = "ls: cannot access '%s': No such file or directory" % w[2]
        if error:
            print(error, file=sys.stderr)
        shown = [] if error else w[2:]
    else:
        for word in w[1:]:
            m = word.rsplit("/", 1)[-1].split(".")[0]
            if m in guests and m != vanished and ("/lxc/" in word) == (guests[m]["type"] == "lxc"):
                shown.append(word.replace("*", guests[m]["node"]))
    for s in shown:
        print(s)
    done(0 if shown else 2)
elif prog == "du":
    print("1.0G\t" + w[-1])
elif prog == "mv":
    # mv [-n] <file or pattern> <file or directory/>
    source, dest = w[-2:]
    for i, d in enumerate(dumps):
        if fnmatch.fnmatch(d, source):
            dumps[i] = dest + os.path.basename(d) if dest.endswith("/") else dest
elif prog == "rm":
    dumps[:] = [d for d in dumps if not any(d == p or d.startswith(p + "/") for p in w[2:])]
elif prog in ("pvesm", "mkdir"):
    pass
elif prog == "pct":
    refuse("no container " + w[2])
elif prog == "pvesh":
    if w[2:5] == ["/cluster/resources", "--type", "storage"]:
        print(os.environ.get("FAKE_PVE_STORAGE", os.environ["FAKE_PVE_STORAGES"]))
    elif w[2] == "/cluster/resources":
        print(json.dumps([{"id": g["type"] + "/" + v, "vmid": int(v), "node": g["node"],
                           "type": g["type"], "name": g["name"], "template": g["template"],
                           "status": g["status"]} for v, g in guests.items()]))
    elif w[2] == "/cluster/nextid":
        print(os.environ.get("FAKE_PVE_NEXTID", "100"))
    elif w[2].startswith("/nodes/") and w[2].endswith("/config"):
        _, _, n, kind, vmid, _ = w[2].split("/")
        if vmid not in guests or guests[vmid]["node"] != n:
            refuse("no VM " + vmid + " on " + n)
        # A guest's "scsi0" overrides its boot disk line; the default is 20G,
        # the recipe's DISK_GB in the shared fixture.
        cfg = {"name": guests[vmid]["name"], "description": description(vmid),
               "scsi0": guests[vmid].get("scsi0", "build-store:vm-%s-disk-0,discard=on,size=20G" % vmid)}
        if guests[vmid]["template"]:
            cfg["template"] = 1
        print(json.dumps(cfg))
    else:
        refuse("unexpected: " + shlex.join(w))
elif prog == "vzdump":
    local_vm(w[1])
    dumps.append(opts(w[2:])["dumpdir"] + "/vzdump-qemu-" + w[1] + "-2026_11_08-00_00_00.vma.zst")
elif prog == "scp":
    dest_host, _, dest_path = w[-1].partition(":")
    state["dumps"].setdefault(nodes[dest_host.split("@")[1]], []).append(dest_path)
    if os.environ.get("FAKE_PVE_SCP") == "fail":
        refuse("scp: lost connection")
    if os.environ.get("FAKE_PVE_SCP") == "hang":
        with open(path, "w") as f:
            json.dump(state, f)
        open(os.environ["PVE_LOG"] + ".hung", "w").close()
        os.execv("/bin/sleep", ["sleep", "30"])
elif prog == "qmrestore":
    if w[1] not in dumps:
        refuse("qmrestore: no dump " + w[1])
    if os.environ.get("FAKE_PVE_RESTORE_FAIL"):
        refuse("qmrestore: storage is full")
    if os.environ.get("FAKE_PVE_RESTORE_HANG"):
        open(os.environ["PVE_LOG"] + ".hung", "w").close()
        os.execv("/bin/sleep", ["sleep", "30"])
    if w[2] in guests:
        refuse("qmrestore: VMID " + w[2] + " exists")
    source = os.path.basename(w[1]).split("-")[2]
    guests[w[2]] = dict(guests[source], node=node, status="stopped",
                        storage=opts(w[3:]).get("storage"))
elif prog == "qm":
    sub = w[1]
    if sub == "guest":
        vmid = w[3]
        local_vm(vmid)
        if w[2] == "cmd" and w[4] == "ping":
            pass
        elif w[2] == "cmd" and w[4] == "network-get-interfaces":
            print(json.dumps([
                {"name": "lo", "ip-addresses": [{"ip-address-type": "ipv4", "ip-address": "127.0.0.1"}]},
                {"name": "eth0", "ip-addresses": [{"ip-address-type": "ipv6", "ip-address": "fe80::1"},
                                                  {"ip-address-type": "ipv4", "ip-address": "192.0.2.10"}]}]))
        elif w[2] == "exec":
            log_lock("exec", vmid)
            print(json.dumps({"exitcode": int(os.environ.get("FAKE_PVE_EXEC_EXITCODE", "0")),
                              "exited": 1, "out-data": ""}))
        else:
            refuse("unexpected: " + shlex.join(w))
        done()
    vmid = w[2]
    if sub == "config" and os.environ.get("FAKE_PVE_QM_CONFIG_ERROR"):
        # Any failure other than "does not exist", e.g. pmxcfs unreachable.
        print(os.environ["FAKE_PVE_QM_CONFIG_ERROR"], file=sys.stderr)
        done(255)
    g = local_vm(vmid)
    # Without a proof, a new description is written only to a finished template,
    # which nothing else changes.
    published = sub == "set" and w[3] == "--description" and w[4].startswith("image=")
    if sub in ("start", "shutdown", "stop", "template", "destroy") or (sub == "set" and not published):
        log_lock(sub, vmid)
    if sub == "clone":
        new = w[3]
        if new in guests:
            refuse("clone: VMID " + new + " exists")
        o = opts(w[4:])
        guests[new] = dict(g, node=node, name=o["name"], template=0, status="stopped",
                           description=o.get("description", ""))
    elif sub == "config":
        print("description: " + description(vmid))
        print("name: " + g["name"])
        if g["template"]:
            print("template: 1")
    elif sub == "set":
        o = opts(w[3:])
        if "memory" in o and os.environ.get("FAKE_PVE_SET_FAIL"):
            refuse("set failed")
        if o.get("description", "").startswith("image=") and os.environ.get("FAKE_PVE_DESC_FAIL"):
            refuse("set failed")
        for key in ("name", "description"):
            if key in o:
                g[key] = o[key]
    elif sub == "start":
        g["status"] = "running"
    elif sub == "shutdown":
        if os.environ.get("FAKE_PVE_SHUTDOWN_FAIL"):
            refuse("shutdown timed out")
        g["status"] = "stopped"
    elif sub == "stop":
        g["status"] = "stopped"
        if os.environ.get("FAKE_PVE_RETAG_ON_STOP"):
            g["description"] = os.environ["FAKE_PVE_RETAG_ON_STOP"]
    elif sub == "template":
        if os.environ.get("FAKE_PVE_TEMPLATE_FAIL"):
            refuse("template failed")
        g["template"] = 1
        done(int(os.environ.get("FAKE_PVE_TEMPLATE_RC", "0")))
    elif sub == "destroy":
        del guests[vmid]
    elif sub == "status":
        print("status: " + g["status"])
    else:
        refuse("unexpected: " + shlex.join(w))
    if sub == "clone" or (vmid == "8000" and sub in ("set", "start", "shutdown", "template")):
        takeover(" ".join(w[1:]), state)
else:
    refuse("unexpected: " + shlex.join(w))
done()
'''


def _guest(node, name, template=0, status="stopped", description="", kind="qemu"):
    return {"node": node, "type": kind, "name": name, "template": template, "status": status,
            "description": description}


def _cluster(**extra):
    """A base template, and the guests above the build block that must never be
    touched, one of them a newer template whose name matches the base glob."""
    guests = {
        str(BASE_VMID): _guest("pve", "base-ubuntu-2404-20261101", template=1),
        "9997": _guest("pve", "portal-a", status="running", description=EXPIRED),
        "9998": _guest("pve", "base-ubuntu-2404-20991231", template=1),
        "9999": _guest("pve2", "portal-c"),
        "9706": _guest("pve", "keep-9706"),
        "9806": _guest("pve2", "keep-9806"),
    }
    guests.update(extra)
    return guests


def _storages(**status) -> list:
    """The cluster's storages as it lists them, each with the status given
    ("available" if none); None leaves one out, as if disabled on its node."""
    found = []
    for node, storage in (("pve", "build-store"), ("pve2", "replica-store")):
        state = status.get(storage.replace("-", "_"), "available")
        # Both nodes have more, and one name that is only on the other node.
        found += [{"id": f"storage/{node}/{s}", "type": "storage", "node": node, "storage": s, "status": st,
                   "content": "images"} for s, st in (("local", "available"), (storage, state)) if st]
    return found


def _fake_pve(tmp_path: Path, env: dict, guests: dict) -> dict:
    bin_dir = tmp_path / "bin"
    node_bin = bin_dir / "node"
    node_bin.mkdir(parents=True, exist_ok=True)
    fake = bin_dir / "ssh"
    fake.write_text(FAKE_PVE)
    fake.chmod(0o755)
    for tool in NODE_TOOLS:
        (node_bin / tool).symlink_to(fake)
    (tmp_path / "pve-state.json").write_text(json.dumps({"guests": guests}))
    env.update(
        PATH=f"{bin_dir}:{env['PATH']}",
        CALL_LOG=env.get("CALL_LOG", str(tmp_path / "calls.log")),
        PVE_STATE=str(tmp_path / "pve-state.json"),
        PVE_LOG=str(tmp_path / "pve.log"),
        FAKE_PVE_HOSTS=json.dumps(HOSTS),
        FAKE_PVE_STORAGES=json.dumps(_storages()),
        FAKE_PVE_NODEBIN=str(node_bin),
    )
    return env


def _pve_env(tmp_path: Path, guests: dict, os_family: str = "linux", **recipe):
    env, recipe_path = _build_env(tmp_path, os_family, **recipe)
    _fake_pve(tmp_path, env, guests)
    Path(env["IMAGE_BUILD_CONFIG"]).write_text(PVE_CONFIG)
    env["IMAGE_BUILD_BACKENDS_DIR"] = str(BACKENDS)
    return env, recipe_path


def _pve_cmds(tmp_path: Path, node=None) -> list:
    """Every node tool invocation, as a shell-quoted command line."""
    log = tmp_path / "pve.log"
    if not log.exists():
        return []
    rows = [line.split("\t", 1) for line in log.read_text().splitlines()]
    return [cmd for n, cmd in rows if node is None or n == node]


def _ssh_calls(tmp_path: Path) -> list:
    log = tmp_path / "calls.log"
    return [l for l in log.read_text().splitlines() if l.startswith("ssh ")] if log.exists() else []


def _state(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "pve-state.json").read_text())["guests"]


def _yaml(result) -> str:
    return result.stdout.rstrip("\n").splitlines()[-1]


def test_proxmox_entry_has_build_and_replica_vmid_and_name_from_image_id(tmp_path):
    guests = _cluster(**{"8000": _guest("pve", "taken"), "8501": _guest("pve2", "taken")})
    env, recipe = _pve_env(tmp_path, guests)
    pending = tmp_path / "catalog-pending"
    pending.mkdir()

    result = _build(env, "--catalog-dir", pending, recipe, "proxmox")

    assert result.returncode == 0, result.stderr
    guests = _state(tmp_path)
    actual = json.loads((pending / "example-lab-linux.json").read_text())
    assert actual == {"images": {"example-lab-linux": {"proxmox": {
        "pve": {"vmid": 8002, "name": guests["8002"]["name"]},
        "pve2": {"vmid": 8502, "name": guests["8502"]["name"]},
    }}}}
    assert guests["8002"]["template"] == guests["8502"]["template"] == 1


def test_v1_snippet_still_printed(tmp_path):
    env, recipe = _pve_env(tmp_path, _cluster())
    pending = tmp_path / "catalog-pending"
    pending.mkdir()

    result = _build(env, "--catalog-dir", pending, recipe, "proxmox")

    assert result.returncode == 0, result.stderr
    assert result.stdout == "template_locations: {pve: 8000, pve2: 8500}\n"


def _clones(tmp_path: Path) -> list:
    return [c for c in _pve_cmds(tmp_path) if c.startswith("qm clone ")]


def _destroys(tmp_path: Path) -> list:
    return [c for c in _pve_cmds(tmp_path) if c.startswith(("qm stop", "qm destroy"))]


def test_proxmox_vmid_picks_lowest_free_pair(tmp_path):
    # 8000 is taken, and 8001's partner 8501 is taken: the first free pair is 8002/8502.
    guests = _cluster(**{"8000": _guest("pve", "taken"), "8501": _guest("pve2", "taken")})
    env, recipe = _pve_env(tmp_path, guests)
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 0, result.stderr
    clones = _clones(tmp_path)
    assert len(clones) == 1 and clones[0].startswith(f"qm clone {BASE_VMID} 8002 --name ib-"), clones
    assert _yaml(result) == "template_locations: {pve: 8002, pve2: 8502}"


def test_proxmox_vmid_skips_lxc_occupants(tmp_path):
    # Containers hold VMIDs too: an LXC at 8000, and one at 8501 (8001's partner).
    guests = _cluster(**{"8000": _guest("pve", "ct", kind="lxc"),
                         "8501": _guest("pve2", "ct2", kind="lxc")})
    env, recipe = _pve_env(tmp_path, guests)
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 0, result.stderr
    assert _clones(tmp_path)[0].startswith(f"qm clone {BASE_VMID} 8002 "), _clones(tmp_path)
    assert _yaml(result) == "template_locations: {pve: 8002, pve2: 8502}"


def test_proxmox_vmid_block_exhausted_refused(tmp_path):
    # The base template at 8100 fills its own slot.
    taken = {str(v): _guest("pve", f"g{v}") for v in range(8000, 8500) if v != BASE_VMID}
    env, recipe = _pve_env(tmp_path, _cluster(**taken))
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1
    assert "no free VMID pair" in result.stderr, result.stderr
    assert _clones(tmp_path) == []
    # Every replica slot taken refuses the same way: a pair needs both halves.
    partners = {str(v): _guest("pve2", f"g{v}") for v in range(8500, 9000)}
    env, recipe = _pve_env(tmp_path / "replicas", _cluster(**partners))
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1
    assert "no free VMID pair" in result.stderr, result.stderr
    assert _clones(tmp_path / "replicas") == []


def _vmids_named(cmd: str) -> list:
    """Every VMID a node tool invocation names: numeric arguments of qm/
    qmrestore/vzdump/pct, and VMIDs in a pvesh, /etc/pve or dump path."""
    words = shlex.split(cmd)
    found = [int(n) for n in re.findall(r"/(?:qemu|lxc|qemu-server)/(\d+)", cmd)]
    found += [int(n) for n in re.findall(r"vzdump-(?:qemu|lxc)-(\d+)-", cmd)]
    if words[0] in ("qm", "qmrestore", "vzdump", "pct"):
        found += [int(w) for w in words if w.isdigit()]
    return found


def test_proxmox_never_touches_9000_plus(tmp_path):
    # A successful build, a failed one, and a reap, with tagged-expired guest
    # 9997 and a newer matching template at 9998 as lures.
    env, recipe = _pve_env(tmp_path, _cluster())
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 0, result.stderr
    assert _clones(tmp_path)[0].startswith(f"qm clone {BASE_VMID} 8000 "), _clones(tmp_path)

    env, recipe = _pve_env(tmp_path / "fail", _cluster())
    env["FAKE_SSH_FAIL_ON"] = "verify.sh"
    assert _build(env, recipe, "proxmox").returncode == 1

    env, _recipe = _pve_env(tmp_path / "reap", _cluster(**{"8003": _guest("pve", "x", description=EXPIRED)}))
    result = _build(env, "--reap", "proxmox")
    assert result.returncode == 0, result.stderr

    commands = _pve_cmds(tmp_path) + _pve_cmds(tmp_path / "fail") + _pve_cmds(tmp_path / "reap")
    assert any(c.startswith("qm destroy 8003") for c in commands)
    assert any(c.startswith("qm destroy 8000") for c in commands)
    named = [(c, v) for c in commands for v in _vmids_named(c) if v >= 9000]
    assert named == [], named
    for sub in ("", "fail", "reap"):
        for vmid in ("9997", "9998", "9999", "9706", "9806"):
            assert vmid in _state(tmp_path / sub if sub else tmp_path)


def test_proxmox_resolve_base_newest(tmp_path):
    # Newest by the last field, not by VMID; templates only, on PVE_NODE only.
    guests = _cluster(**{
        "8100": _guest("pve", "base-ubuntu-2404-20261108", template=1),
        "8101": _guest("pve", "base-ubuntu-2404-20261101", template=1),
        "8102": _guest("pve", "base-ubuntu-2404-20261231"),  # not a template
        "8602": _guest("pve2", "base-ubuntu-2404-20261230", template=1),  # other node
    })
    env, recipe = _pve_env(tmp_path, guests)
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 0, result.stderr
    assert _clones(tmp_path)[0].startswith("qm clone 8100 8000 "), _clones(tmp_path)

    # The SHA sorts the other way; the timestamp decides.
    guests = _cluster(**{
        "8110": _guest("pve", "docker-host-ffff000-202611010000", template=1),
        "8111": _guest("pve", "docker-host-0000aaa-202611080000", template=1),
    })
    env, recipe = _pve_env(tmp_path / "sha", guests, BASE_PROXMOX="docker-host-*")
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 0, result.stderr
    assert _clones(tmp_path / "sha")[0].startswith("qm clone 8111 8000 "), _clones(tmp_path / "sha")

    env, recipe = _pve_env(tmp_path / "none", _cluster(), BASE_PROXMOX="base-nothing-*")
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1
    assert "base-nothing-*" in result.stderr, result.stderr
    assert _clones(tmp_path / "none") == []


def _base_disk(scsi0: str) -> dict:
    guests = _cluster()
    guests[str(BASE_VMID)]["scsi0"] = scsi0
    return guests


def test_proxmox_disk_gb_equal_to_base_passes(tmp_path):
    env, recipe = _pve_env(tmp_path, _base_disk("build-store:vm-8100-disk-0,discard=on,size=20G"))
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 0, result.stderr
    assert len(_clones(tmp_path)) == 1

    # A base measured in T: 1T is 1024G.
    env, recipe = _pve_env(tmp_path / "t", _base_disk("build-store:vm-8100-disk-0,size=1T"), DISK_GB="1024")
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 0, result.stderr
    assert len(_clones(tmp_path / "t")) == 1

    # The cloud backends' disk overrides do not apply: DISK_GB still must
    # equal the base, and a cloud override cannot satisfy or break that.
    env, recipe = _pve_env(tmp_path / "overrides", _cluster(), AWS_DISK_GB="64", GCP_DISK_GB="50",
                           AZURE_DISK_GB="127")
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 0, result.stderr
    env, recipe = _pve_env(tmp_path / "override-only", _cluster(), DISK_GB="40", GCP_DISK_GB="20",
                           AZURE_DISK_GB="20", AWS_DISK_GB="20")
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1
    assert f"DISK_GB is 40G but base template {BASE_VMID} has a 20G disk" in result.stderr, result.stderr


def test_proxmox_disk_gb_differing_from_base_refused(tmp_path):
    # DISK_GB larger than the base, then smaller: either way the build stops
    # before any VM exists, and the message names both sizes and the way out.
    for name, disk_gb in (("larger", "40"), ("smaller", "10")):
        env, recipe = _pve_env(tmp_path / name, _cluster(), DISK_GB=disk_gb)
        result = _build(env, recipe, "proxmox")
        assert result.returncode == 1, result.stderr
        assert f"DISK_GB is {disk_gb}G but base template {BASE_VMID} has a 20G disk" in result.stderr, result.stderr
        assert "take the base template's disk size" in result.stderr, result.stderr
        assert "DISK_GB=20" in result.stderr, result.stderr
        assert _clones(tmp_path / name) == []
        assert _destroys(tmp_path / name) == []
        assert set(_state(tmp_path / name)) == set(_cluster())


def test_proxmox_disk_size_spellings_equal_to_disk_gb(tmp_path):
    # The same 20 GiB as Proxmox may write it, with options reordered and spaced.
    for n, scsi0 in enumerate(("build-store:vm-8100-disk-0,discard=on,size=20.0G",
                               "build-store:vm-8100-disk-0,size=20480M",
                               "build-store:vm-8100-disk-0,size=20971520K",
                               "size=20G,build-store:vm-8100-disk-0,discard=on",
                               "build-store:vm-8100-disk-0 , discard=on , size=20G ,ssd=1",
                               "build-store:vm-8100-disk-0,discard=on, size = 20G")):
        env, recipe = _pve_env(tmp_path / str(n), _base_disk(scsi0))
        result = _build(env, recipe, "proxmox")
        assert result.returncode == 0, (scsi0, result.stderr)
        assert len(_clones(tmp_path / str(n))) == 1, scsi0


def test_proxmox_disk_size_not_a_whole_gib_is_a_mismatch(tmp_path):
    # 20.5G and 3584M are not DISK_GB GiB; the message shows the size as written
    # and offers no DISK_GB value, since none matches.
    for n, written in enumerate(("20.5G", "3584M")):
        env, recipe = _pve_env(tmp_path / str(n),
                               _base_disk(f"build-store:vm-8100-disk-0,size={written}"))
        result = _build(env, recipe, "proxmox")
        assert result.returncode == 1, result.stderr
        assert f"DISK_GB is 20G but base template {BASE_VMID} has a {written} disk" in result.stderr, result.stderr
        assert "take the base template's disk size" in result.stderr, result.stderr
        assert "set DISK_GB=" not in result.stderr, result.stderr
        assert _clones(tmp_path / str(n)) == []

    # A whole GiB written in M names the GiB value to set.
    env, recipe = _pve_env(tmp_path / "m", _base_disk("build-store:vm-8100-disk-0,size=2048M"))
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1
    assert "has a 2048M disk" in result.stderr and "set DISK_GB=2 in the recipe" in result.stderr, result.stderr
    assert _clones(tmp_path / "m") == []


def test_proxmox_unreadable_base_disk_size_refused(tmp_path):
    for n, scsi0 in enumerate(("build-store:vm-8100-disk-0,discard=on",   # no size
                               "build-store:vm-8100-disk-0,size=20X",     # unknown unit
                               "build-store:vm-8100-disk-0,size=abcG",
                               "build-store:vm-8100-disk-0,size=G")):
        env, recipe = _pve_env(tmp_path / str(n), _base_disk(scsi0))
        result = _build(env, recipe, "proxmox")
        assert result.returncode == 1, (scsi0, result.stderr)
        assert "cannot read the size of the scsi0 disk of base template 8100" in result.stderr, result.stderr
        assert _clones(tmp_path / str(n)) == []

    # A base with no scsi0 at all.
    guests = _cluster()
    guests[str(BASE_VMID)]["scsi0"] = ""
    env, recipe = _pve_env(tmp_path / "none", guests)
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1
    assert _clones(tmp_path / "none") == []


def test_check_starts_nothing(tmp_path):
    env, recipe = _pve_env(tmp_path, _cluster(), PROOF="verify")
    result = _build(env, "--check", recipe, "proxmox")
    assert result.returncode == 0, result.stderr
    assert "WARNING" not in result.stderr, result.stderr
    assert _state(tmp_path) == _cluster()
    commands = _pve_cmds(tmp_path)
    # The node's own list of storages would mount every one that is enabled.
    assert set(commands) == {
        "pvesh get /cluster/resources --type vm --output-format json",
        "pvesh get /nodes/pve/qemu/8100/config --output-format json",
        "pvesh get /cluster/resources --type storage --output-format json", "ls -d /sys/class/net/vmbrtest"}
    assert len([c for c in commands if "--type storage" in c]) == 1


def _all_taken() -> dict:
    return _cluster(**{str(v): _guest("pve", f"g{v}") for v in range(8000, 8500) if v != BASE_VMID})


# name: (guests, recipe keys, environment, what each of the two problems says)
CHECK_FAULTS = {
    "disk-and-vmids": (_all_taken, {"DISK_GB": "40"}, {},
                       ("DISK_GB is 40G but base template 8100 has a 20G disk", "no free VMID pair")),
    "storage": (_cluster, {}, {"FAKE_PVE_STORAGE": json.dumps(_storages(build_store=None, replica_store=None))},
                ("node pve has no storage build-store", "node pve2 has no storage replica-store")),
    "bridge": (_cluster, {"DISK_GB": "40", "PROOF": "boot"}, {"FAKE_PVE_NO_BRIDGE": "pve2"},
               ("DISK_GB is 40G", "bridge vmbrtest on node pve2 does not exist")),
}


@pytest.mark.parametrize("name", CHECK_FAULTS)
def test_check_lists_every_problem(tmp_path, name):
    guests, keys, extra, problems = CHECK_FAULTS[name]
    env, recipe = _pve_env(tmp_path, guests(), **keys)
    env.update(extra)
    for args in (("--check",), ()):
        result = _build(env, *args, recipe, "proxmox")
        assert result.returncode == 1, (args, result.stderr)
        for problem in problems:
            assert problem in result.stderr, (args, result.stderr)
        assert _state(tmp_path) == guests(), args


# name: (environment, what the warning is about)
NO_ANSWER = {
    "storage-read": ({"FAKE_PVE_FAIL": "pve pvesh get /cluster/resources --type storage"}, "storage build-store on node pve"),
    "storage-status": ({"FAKE_PVE_STORAGE": json.dumps(_storages(replica_store="unknown"))},
                       "storage replica-store on node pve2"),
    "storage-no-status": ({"FAKE_PVE_STORAGE": json.dumps(
        [{k: v for k, v in s.items() if k != "status"} for s in _storages()])}, "storage build-store on node pve"),
    "storage-no-node": ({"FAKE_PVE_STORAGE": json.dumps(
        [{k: v for k, v in s.items() if k != "node"} for s in _storages()])}, "storage build-store on node pve"),
    "storage-empty": ({"FAKE_PVE_STORAGE": "[]"}, "storage replica-store on node pve2"),
    "storage-odd": ({"FAKE_PVE_STORAGE": '{"data": 1}'}, "storage replica-store on node pve2"),
    "replica-node": ({"FAKE_PVE_UNREACHABLE": "pve2"}, "node pve2 (root@pve2-host.invalid)"),
    "bridge-read": ({"FAKE_PVE_FAIL": "pve2 ls -d /sys/class/net/vmbrtest"}, "bridge vmbrtest on node pve2"),
    "bridge-denied": ({"FAKE_PVE_BRIDGE_ERROR": "ls: cannot access '/sys/class/net/vmbrtest': Permission denied"},
                      "bridge vmbrtest on node pve2"),
    "bridge-other-file": ({"FAKE_PVE_BRIDGE_ERROR": "ls: error while loading libc.so: No such file or directory"},
                          "bridge vmbrtest on node pve2"),
}


@pytest.mark.parametrize("name", NO_ANSWER)
def test_check_without_an_answer_does_not_refuse(tmp_path, name):
    extra, about = NO_ANSWER[name]
    env, recipe = _pve_env(tmp_path, _cluster(), PROOF="boot")
    env.update(extra)
    result = _build(env, "--check", recipe, "proxmox")
    assert result.returncode == 0, result.stderr
    assert f"WARNING: could not check {about}" in result.stderr, result.stderr
    if "FAKE_PVE_UNREACHABLE" not in extra:
        result = _build(env, recipe, "proxmox")
        assert result.returncode == 0, result.stderr


def test_replica_bridge_is_checked_only_for_a_proof(tmp_path):
    # A build without a proof starts nothing on the replica node.
    env, recipe = _pve_env(tmp_path, _cluster())
    env["FAKE_PVE_NO_BRIDGE"] = "pve2"
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 0, result.stderr


def test_proxmox_save_replicates_to_plus_500(tmp_path):
    env, recipe = _pve_env(tmp_path, _cluster())
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 0, result.stderr
    image_id, image_name = _build_log(tmp_path).read_text().splitlines()[1].split("\t")[2:4]
    assert image_id == "pve:8000,pve2:8500"
    assert _yaml(result) == "template_locations: {pve: 8000, pve2: 8500}"
    pve2 = _pve_cmds(tmp_path, "pve2")
    restores = [c for c in pve2 if c.startswith("qmrestore ")]
    assert len(restores) == 1 and restores[0].endswith(
        "/vzdump-qemu-8000-2026_11_08-00_00_00.vma.zst 8500 --storage replica-store"), pve2
    assert not any("/cluster/nextid" in c for c in _pve_cmds(tmp_path))
    # The build VM became the template: the core destroys nothing.
    assert _destroys(tmp_path) == []
    state = _state(tmp_path)
    for vmid, node in (("8000", "pve"), ("8500", "pve2")):
        assert state[vmid]["node"] == node
        assert state[vmid]["template"] == 1
        assert state[vmid]["name"] == image_name
        assert state[vmid]["description"] == f"image={image_name}"
    assert state["8500"]["storage"] == "replica-store"
    # Shut down, then template, then replicate.
    pve = _pve_cmds(tmp_path, "pve")
    order = [next(i for i, c in enumerate(pve) if c.startswith(p))
             for p in ("qm shutdown 8000 --timeout 300", "qm template 8000", "vzdump 8000")]
    assert order == sorted(order), pve


def test_proxmox_save_falls_back_to_stop(tmp_path):
    env, recipe = _pve_env(tmp_path, _cluster())
    env["FAKE_PVE_SHUTDOWN_FAIL"] = "1"
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 0, result.stderr
    pve = _pve_cmds(tmp_path, "pve")
    assert pve.index("qm stop 8000") < pve.index("qm template 8000"), pve


def test_proxmox_template_reported_failure_keeps_template(tmp_path):
    # qm template converted the VM, but the call reported failure: the build
    # fails, naming V, and the template is neither destroyed nor replicated.
    env, recipe = _pve_env(tmp_path, _cluster())
    env["FAKE_PVE_TEMPLATE_RC"] = "255"
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1
    assert "VM 8000 is now a template" in result.stderr, result.stderr
    assert _destroys(tmp_path) == []
    assert _state(tmp_path)["8000"]["template"] == 1
    assert not any(c.startswith(("vzdump", "qmrestore")) for c in _pve_cmds(tmp_path))
    assert not _build_log(tmp_path).exists()

    # A conversion that did not happen leaves a build VM, which is destroyed.
    env, recipe = _pve_env(tmp_path / "nottemplate", _cluster())
    env["FAKE_PVE_TEMPLATE_FAIL"] = "1"
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1
    assert "8000" in result.stderr
    assert _destroys(tmp_path / "nottemplate") == ["qm stop 8000", "qm destroy 8000 --purge 1"]
    assert "8000" not in _state(tmp_path / "nottemplate")


# Another run's build VM, on the VMID this run's VM had.
OTHER_RUN = _guest("pve", "ib-209912310000-abcd", status="running", description=UNEXPIRED)
# The image that run went on to publish.
OTHER_IMAGE = _guest("pve", "docker-host-abc1234-209912310000", template=1,
                     description="image=docker-host-abc1234-209912310000")


@pytest.mark.parametrize("when", ["seal_linux.sh", "shutdown 8000", "set 8000 --name"],
                         ids=["before-shutdown", "before-rename", "before-template"])
@pytest.mark.parametrize("now", [OTHER_RUN, OTHER_IMAGE, None], ids=["other-run", "other-image", "gone"])
def test_proxmox_save_never_touches_a_vmid_that_changed_hands(tmp_path, when, now):
    # Past the build's expiry a reap destroyed its VM, and another build may
    # have taken the VMID since. Whatever holds it now must come through
    # unchanged, and nothing is published under this build's name.
    env, recipe = _pve_env(tmp_path, _cluster())
    env["FAKE_PVE_TAKEOVER"] = f"{when}|{json.dumps(now)}"
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1, result.stderr
    assert _state(tmp_path).get("8000") == now, result.stderr
    assert "not changed" in result.stderr, result.stderr
    # No advice to delete what may be another build's image.
    assert "qm destroy" not in result.stderr, result.stderr
    assert result.stdout == "" and not _build_log(tmp_path).exists()
    assert not any(c.startswith("vzdump") for c in _pve_cmds(tmp_path))


@pytest.mark.parametrize("when", ["clone 8100 8000", "set 8000 --memory", "start 8000"],
                         ids=["before-configure", "before-start", "before-guest-key"])
def test_proxmox_start_never_touches_a_vmid_that_changed_hands(tmp_path, when):
    # The same before the first SSH: a build that stalled past its expiry must
    # not configure or start another build's VM, nor put its key into it.
    env, recipe = _pve_env(tmp_path, _cluster())
    env["FAKE_PVE_TAKEOVER"] = f"{when}|{json.dumps(OTHER_RUN)}"
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1, result.stderr
    assert "VM 8000 is not tagged image-build=" in result.stderr and "not changed" in result.stderr, result.stderr
    assert _state(tmp_path)["8000"] == OTHER_RUN
    pve = _pve_cmds(tmp_path, "pve")
    taken = next(i for i, c in enumerate(pve) if c.startswith(f"qm {when}"))
    assert [c for c in pve[taken + 1:] if re.match(r"qm (set|start|stop|destroy|guest exec) 8000", c)] == []


def test_proxmox_node_ssh_is_bounded(tmp_path):
    # A node that cannot be reached, or stops answering, ends the call: the
    # backend's own calls and the copy to the replica node alike.
    env, recipe = _pve_env(tmp_path, _cluster())
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 0, result.stderr
    # Not the build VM's, which name the node only as their jump host.
    calls = [c for c in _ssh_calls(tmp_path) if " -J " not in c]
    assert any("root@pve2-host.invalid" in c for c in calls)
    for option in ("BatchMode=yes", "ConnectTimeout=", "ServerAliveInterval=", "ServerAliveCountMax="):
        assert [c for c in calls if f"-o {option}" not in c] == [], option


def test_proxmox_save_and_destroy_steps_hold_the_vmid_lock(tmp_path):
    # Every change a build, a cleanup or a reap makes to a VM is made with that
    # VMID's lock held on the node, so none can run inside another.
    start = ["set 8000 held", "start 8000 held", "exec 8000 held"]

    def changes(sub, env, *args):
        _build(env, *args)
        return (tmp_path / sub / "pve.log.locks").read_text().splitlines()

    env, recipe = _pve_env(tmp_path / "save", _cluster())
    env["FAKE_PVE_SHUTDOWN_FAIL"] = "1"
    # 8500 is the replica, which sync_template.sh makes on the other node.
    assert [c for c in changes("save", env, recipe, "proxmox") if " 8000 " in c] == start + [
        "shutdown 8000 held", "stop 8000 held", "set 8000 held", "template 8000 held"]

    env, recipe = _pve_env(tmp_path / "cleanup", _cluster())
    env["FAKE_SSH_FAIL_ON"] = "verify.sh"
    assert changes("cleanup", env, recipe, "proxmox") == start + ["stop 8000 held", "destroy 8000 held"]

    env, _recipe = _pve_env(tmp_path / "reap", _cluster(**{"8003": _guest("pve", "x", description=EXPIRED)}))
    assert changes("reap", env, "--reap", "proxmox") == ["stop 8003 held", "destroy 8003 held"]


def test_proxmox_leftovers_only_tagged_expired(tmp_path):
    guests = _cluster(**{
        "8003": _guest("pve", "expired", status="running", description=EXPIRED),
        "8004": _guest("pve", "unexpired", status="running", description=UNEXPIRED),
        "8005": _guest("pve", "untagged", description="image=example-old-abc1234-202601010000"),
        "8006": _guest("pve", "template", template=1, description=EXPIRED),
    })
    env, _recipe = _pve_env(tmp_path, guests)
    result = _build(env, "--reap", "proxmox", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["would destroy 8003"], result.stdout
    assert _destroys(tmp_path) == []

    result = _build(env, "--reap", "proxmox")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["destroyed 8003"], result.stdout
    assert _destroys(tmp_path) == ["qm stop 8003", "qm destroy 8003 --purge 1"]
    state = _state(tmp_path)
    assert "8003" not in state
    assert {"8004", "8005", "8006", "9997"} <= set(state)


def test_proxmox_destroy_rechecks_tag(tmp_path):
    # Control: a failed build destroys its own, still-tagged VM.
    env, recipe = _pve_env(tmp_path, _cluster())
    env["FAKE_SSH_FAIL_ON"] = "verify.sh"
    assert _build(env, recipe, "proxmox").returncode == 1
    assert _destroys(tmp_path) == ["qm stop 8000", "qm destroy 8000 --purge 1"]
    assert "8000" not in _state(tmp_path)

    # The description no longer names this run: the VM is left alone.
    env, recipe = _pve_env(tmp_path / "changed", _cluster())
    env.update(FAKE_SSH_FAIL_ON="verify.sh", FAKE_PVE_DESC_OVERRIDE="8000=owner=someone-else")
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1
    assert _destroys(tmp_path / "changed") == []
    assert "8000" in _state(tmp_path / "changed")
    assert "not destroyed" in result.stderr, result.stderr

    # The tag disappears between `qm stop` and `qm destroy` (the VMID was
    # freed and reused): the node-side re-check stops the destroy.
    env, recipe = _pve_env(tmp_path / "reused", _cluster())
    env.update(FAKE_SSH_FAIL_ON="verify.sh", FAKE_PVE_RETAG_ON_STOP="owner=someone-else")
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1
    assert _destroys(tmp_path / "reused") == ["qm stop 8000"]
    assert "8000" in _state(tmp_path / "reused")
    assert "not destroyed" in result.stderr, result.stderr

    # The same for a reap.
    env, _recipe = _pve_env(tmp_path / "reap", _cluster(**{"8003": _guest("pve", "x", description=EXPIRED)}))
    env["FAKE_PVE_RETAG_ON_STOP"] = UNEXPIRED
    result = _build(env, "--reap", "proxmox")
    assert result.returncode == 1
    assert _destroys(tmp_path / "reap") == ["qm stop 8003"]
    assert "8003" in _state(tmp_path / "reap")


# Expired, but the image-build value is not a RUN_ID the core could have made.
HAND_TAGGED = {
    "8007": "image-build=x image-build-expires=202601010400",
    "8008": "image-build=ib-202601010000-ABCD image-build-expires=202601010400",
    "8009": "image-build=ib-2026010100-abcd image-build-expires=202601010400",
    "8010": EXPIRED + " image-build=ib-202601010000-ffff",
    # Run IDs carry 4 hex (builds before 2026-11-14) or 16; no other width.
    "8011": "image-build=ib-202601010000-abcdabcd image-build-expires=202601010400",
    "8012": "image-build=ib-202601010000-abcdabcdabcdabcdabcd image-build-expires=202601010400",
}
# A current-format run ID (16 hex), expired.
EXPIRED_16 = "image-build=ib-202601010000-0123456789abcdef image-build-expires=202601010400"


def test_proxmox_reap_requires_run_id_format(tmp_path):
    guests = _cluster(**{v: _guest("pve", "hand", status="running", description=d)
                         for v, d in HAND_TAGGED.items()})
    guests["8003"] = _guest("pve", "expired", status="running", description=EXPIRED)
    guests["8004"] = _guest("pve", "expired16", status="running", description=EXPIRED_16)
    env, _recipe = _pve_env(tmp_path, guests)
    result = _build(env, "--reap", "proxmox")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["destroyed 8003", "destroyed 8004"], result.stdout
    assert _destroys(tmp_path) == ["qm stop 8003", "qm destroy 8003 --purge 1",
                                   "qm stop 8004", "qm destroy 8004 --purge 1"]
    assert set(HAND_TAGGED) <= set(_state(tmp_path))

    # The node-side check alone: the tag turns into a hand-made one between
    # `qm stop` and `qm destroy`.
    env, _recipe = _pve_env(tmp_path / "node", _cluster(**{"8003": _guest("pve", "x", status="running",
                                                                         description=EXPIRED)}))
    env["FAKE_PVE_RETAG_ON_STOP"] = HAND_TAGGED["8007"]
    result = _build(env, "--reap", "proxmox")
    assert result.returncode == 1
    assert _destroys(tmp_path / "node") == ["qm stop 8003"]
    assert "8003" in _state(tmp_path / "node")


def test_proxmox_clone_tagged_so_failed_set_is_destroyed(tmp_path):
    env, recipe = _pve_env(tmp_path, _cluster())
    env["FAKE_PVE_SET_FAIL"] = "1"
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1
    clone = shlex.split(_clones(tmp_path)[0])
    desc = clone[clone.index("--description") + 1]
    assert re.fullmatch(r"image-build=ib-\d{12}-[0-9a-f]{16} image-build-expires=\d{12}", desc), desc
    assert _destroys(tmp_path) == ["qm stop 8000", "qm destroy 8000 --purge 1"]
    assert "8000" not in _state(tmp_path)


def test_proxmox_start_tags_and_configures(tmp_path):
    env, recipe = _pve_env(tmp_path, _cluster())
    env["FAKE_SSH_FAIL_ON"] = "verify.sh"  # stop before save rewrites the description
    _build(env, recipe, "proxmox")
    pve = _pve_cmds(tmp_path, "pve")
    clone = shlex.split(_clones(tmp_path)[0])
    assert clone[:4] == ["qm", "clone", str(BASE_VMID), "8000"], clone
    opts = dict(zip(clone[4::2], clone[5::2]))
    run_id, expires = re.fullmatch(r"image-build=(ib-\d{12}-[0-9a-f]{16}) image-build-expires=(\d{12})",
                                   opts["--description"]).groups()
    assert opts == {"--name": run_id, "--full": "1", "--storage": "build-store",
                    "--description": f"image-build={run_id} image-build-expires={expires}"}
    assert "qm set 8000 --memory 2048 --cores 2 --net0 virtio,bridge=vmbrtest,tag=999" in pve, pve
    assert "lab-playground-site" not in "".join(pve)
    assert pve.index("qm start 8000") > pve.index("qm set 8000 --memory 2048 --cores 2 "
                                                  "--net0 virtio,bridge=vmbrtest,tag=999")


def _guest_exec(tmp_path: Path) -> list:
    return [shlex.split(c) for c in _pve_cmds(tmp_path) if c.startswith("qm guest exec 8000 ")]


def test_proxmox_linux_key_and_ssh(tmp_path):
    env, recipe = _pve_env(tmp_path, _cluster())
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 0, result.stderr
    execs = _guest_exec(tmp_path)
    assert len(execs) == 1, execs
    assert execs[0][-3:-1] == ["/bin/sh", "-c"], execs
    script = execs[0][-1]
    assert "printf '%s\\n' 'ssh-ed25519 AAAAC3FAKEPUBLIC image-build' >> /home/builder/.ssh/authorized_keys" in script
    vm_ssh = [l for l in _ssh_calls(tmp_path) if " builder@192.0.2.10 " in l]
    assert vm_ssh and all("-J root@pve-host.invalid" in l for l in vm_ssh), vm_ssh


def test_proxmox_windows_key_acl_and_ssh(tmp_path):
    env, recipe = _pve_env(tmp_path, _cluster(), "windows")
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 0, result.stderr
    execs = _guest_exec(tmp_path)
    assert len(execs) == 1, execs
    assert execs[0][-2] == "-EncodedCommand", execs
    script = base64.b64decode(execs[0][-1]).decode("utf-16-le")
    assert "Set-Content -Path $file -Value 'ssh-ed25519 AAAAC3FAKEPUBLIC image-build'" in script
    assert "$file = 'C:\\ProgramData\\ssh\\administrators_authorized_keys'" in script
    # Administrators and SYSTEM full control, inheritance removed.
    assert "icacls.exe $file /inheritance:r /grant '*S-1-5-32-544:F' /grant '*S-1-5-18:F'" in script
    vm_ssh = [l for l in _ssh_calls(tmp_path) if " Administrator@192.0.2.10 " in l]
    assert vm_ssh and all("-J root@pve-host.invalid" in l for l in vm_ssh), vm_ssh


def test_proxmox_failed_key_injection_fails_build(tmp_path):
    env, recipe = _pve_env(tmp_path, _cluster())
    env["FAKE_PVE_EXEC_EXITCODE"] = "1"
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1
    assert not any(" builder@192.0.2.10 " in l for l in _ssh_calls(tmp_path))
    assert "8000" not in _state(tmp_path)


def test_proxmox_dry_run_touches_nothing(tmp_path):
    env, recipe = _pve_env(tmp_path, _cluster())
    result = _build(env, "--dry-run", recipe, "proxmox")
    assert result.returncode == 0, result.stderr
    assert _pve_cmds(tmp_path) == []
    assert _ssh_calls(tmp_path) == []
    for printed in ("DRY-RUN: _pve_base_disk_gb ", "DRY-RUN: pve qm clone ",
                    "/run/lock/image-build-8000.lock sh -c ", "v=8000\n", "check\nqm template $v\n",
                    f"DRY-RUN: bash {ROOT / 'scripts' / 'sync_template.sh'} pve-host.invalid 8000 "
                    "pve2-host.invalid replica-store 8500"):
        assert printed in result.stderr, printed
    assert _yaml(result) == "template_locations: {pve: 8000, pve2: 8500}"


def test_proxmox_config_missing_refused(tmp_path):
    env, recipe = _pve_env(tmp_path, _cluster())
    Path(env["IMAGE_BUILD_CONFIG"]).write_text(PVE_CONFIG.replace("PVE_REPLICA_HOST=pve2-host.invalid\n", ""))
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 2
    assert "PVE_REPLICA_HOST" in result.stderr
    assert _ssh_calls(tmp_path) == []


def test_proxmox_config_unsafe_values_refused(tmp_path):
    # Every config value reaches a root shell on a node: shell syntax is refused
    # before any ssh call.
    for i, (key, value) in enumerate((("PVE_STORAGE", "local;id"), ("PVE_BUILD_BRIDGE", "vmbr0 x"),
                                      ("PVE_NODE", "pve$(id)"), ("PVE_REPLICA_STORAGE", "a'b"),
                                      ("PVE_HOST", "-oProxyCommand=x"),
                                      ("PVE_BUILD_VLAN", "4095"), ("PVE_BUILD_VLAN", "0"))):
        sub = tmp_path / str(i)
        env, recipe = _pve_env(sub, _cluster())
        config = re.sub(rf"^{key}=.*$", f"{key}={shlex.quote(value)}", PVE_CONFIG, flags=re.M)
        Path(env["IMAGE_BUILD_CONFIG"]).write_text(config)
        result = _build(env, recipe, "proxmox")
        assert result.returncode == 2, (key, value, result.stderr)
        assert key in result.stderr, (key, result.stderr)
        assert _ssh_calls(sub) == [], key


def test_proxmox_node_names_checked_at_config_time(tmp_path):
    # templates.yaml takes [a-z0-9-] node names: anything else is refused
    # before the build, not after the image is saved and logged.
    for i, (key, value) in enumerate((("PVE_NODE", "Pve"), ("PVE_NODE", "pve.lan"),
                                      ("PVE_REPLICA_NODE", "pve_2"))):
        sub = tmp_path / str(i)
        env, recipe = _pve_env(sub, _cluster())
        config = re.sub(rf"^{key}=.*$", f"{key}={value}", PVE_CONFIG, flags=re.M)
        Path(env["IMAGE_BUILD_CONFIG"]).write_text(config)
        result = _build(env, recipe, "proxmox")
        assert result.returncode == 2, (key, value, result.stderr)
        assert key in result.stderr, (key, result.stderr)
        assert _ssh_calls(sub) == [], key


def test_proxmox_failed_description_rewrite_names_the_template(tmp_path):
    env, recipe = _pve_env(tmp_path, _cluster())
    env["FAKE_PVE_DESC_FAIL"] = "1"
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1
    assert "template 8000" in result.stderr, result.stderr
    assert "build tags" in result.stderr, result.stderr
    state = _state(tmp_path)["8000"]
    assert state["template"] == 1 and state["description"].startswith("image-build=ib-")
    assert _destroys(tmp_path) == []
    assert not any(c.startswith(("vzdump", "qmrestore")) for c in _pve_cmds(tmp_path))
    assert not _build_log(tmp_path).exists()


def test_proxmox_node_destroy_absent_means_does_not_exist(tmp_path):
    def reap(sub, **extra):
        env, _recipe = _pve_env(tmp_path / sub, _cluster(**{"8003": _guest("pve", "x", description=EXPIRED)}))
        env.update(FAKE_PVE_VANISHED="8003", **extra)
        return _build(env, "--reap", "proxmox")

    # Really gone between the listing and the node-side destroy: nothing to do.
    result = reap("gone")
    assert result.returncode == 0, result.stderr
    assert "VM 8003 does not exist" in result.stderr
    assert _destroys(tmp_path / "gone") == []

    # qm config failed for another reason: not "absent", the destroy fails.
    result = reap("qmerror", FAKE_PVE_QM_CONFIG_ERROR="ipcc_send_rec[1] failed: Connection refused")
    assert result.returncode == 1, result.stderr
    assert "could not destroy 8003" in result.stderr
    assert "does not exist" not in result.stderr
    assert "Connection refused" in result.stderr
    assert _destroys(tmp_path / "qmerror") == []

    # "does not exist", but /etc/pve is not there to confirm it (pmxcfs down).
    result = reap("pmxcfs", FAKE_PVE_CLUSTERFS_DOWN="1")
    assert result.returncode == 1, result.stderr
    assert "could not destroy 8003" in result.stderr
    assert "/etc/pve" in result.stderr
    assert _destroys(tmp_path / "pmxcfs") == []


# --- a proof: candidates --------------------------------------------------------------

def _proof_env(tmp_path: Path, guests: dict = None, os_family: str = "linux", **recipe):
    return _pve_env(tmp_path, _cluster() if guests is None else guests, os_family,
                    **{"PROOF": "verify", **recipe})


def _rows(tmp_path: Path) -> list:
    """(node, words) of every node tool invocation, in order."""
    return [(n, shlex.split(c)) for n, c in
            (line.split("\t", 1) for line in (tmp_path / "pve.log").read_text().splitlines())]


def _image_name(result) -> str:
    return re.search(r"on proxmox -> (\S+) ", result.stderr).group(1)


def _build_run(result) -> str:
    return re.search(r"\] run (ib-\S+): ", result.stderr).group(1)


def _mark(result, state: str = "image") -> str:
    """The description of this build's image in one state: the image's name and
    the run that built it."""
    return f"{state}={_image_name(result)} image-run={_build_run(result)}"


def _delete_lines(result) -> list:
    """(address, VMID) of each delete command printed."""
    return re.findall(r"ssh root@(\S+) qm destroy (\d+) --purge$", result.stderr, re.M)


PROVEN = "docker-host-abc1234-202611010000"


@pytest.mark.parametrize("pattern", ["docker-host-*", "*"])
def test_candidate_is_never_a_base(tmp_path, pattern):
    # Newer than the proven one: a candidate whose build died, a failed one,
    # and one this builder has just failed itself. The run IDs planted here end
    # in digits only, so they would rank as the newest if they were not left out.
    guests = _cluster(**{
        "8110": _guest("pve", PROVEN, template=1, description=f"image={PROVEN}"),
        "8111": _guest("pve", "ib-209911080000-9123456789012345", template=1,
                       description="image-candidate=docker-host-abc1234-209911080000"),
        "8112": _guest("pve", "ib-209911090000-9234567890123456", template=1,
                       description="image-failed=docker-host-abc1234-209911090000"),
    })
    env, recipe = _proof_env(tmp_path, guests, IMAGE_PREFIX="docker-host", BASE_PROXMOX=pattern)
    failed = _build(dict(env, FAKE_PROOF_FAILS_ON="pve"), recipe, "proxmox")
    assert failed.returncode == 1, failed.stderr
    assert _state(tmp_path)["8000"]["template"] == 1

    result = _build(env, recipe, "proxmox")
    assert result.returncode == 0, result.stderr
    # Neither build started from anything but the proven template.
    assert [c.split()[2] for c in _clones(tmp_path) if c.split()[2] not in ("8000", "8001", "8501")] == ["8110"] * 2
    assert "[image-build] base: 8110" in failed.stderr and "[image-build] base: 8110" in result.stderr


def test_candidate_that_is_the_only_match_is_no_base(tmp_path):
    # Digits only, so that it ranks as the newest by its last field.
    guests = _cluster(**{"8111": _guest("pve", "ib-209911080000-9123456789012345", template=1,
                                        description="image-candidate=docker-host-abc1234-209911080000")})
    env, recipe = _pve_env(tmp_path, guests, BASE_PROXMOX="ib-*")
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1, result.stderr
    assert "no template on node pve matches 'ib-*'" in result.stderr
    assert _clones(tmp_path) == []


def test_accept_names_both_copies(tmp_path):
    env, recipe = _pve_env(tmp_path / "off", _cluster())
    plain = _build(env, recipe, "proxmox")
    assert plain.returncode == 0, plain.stderr
    env, recipe = _proof_env(tmp_path / "on")
    proven = _build(env, recipe, "proxmox")
    assert proven.returncode == 0, proven.stderr

    def published(sub, result):
        """Everything another tool sees of the image, without its minute."""
        name = _image_name(result)
        state = {v: {k: str(x).replace(name, "<name>") for k, x in g.items()}
                 for v, g in _state(tmp_path / sub).items()}
        row = _build_log(tmp_path / sub).read_text().splitlines()[1].split("\t")[1:]
        return state, result.stdout, [x.replace(name, "<name>") for x in row]
    on, off = published("on", proven), published("off", plain)
    # The one difference: a proven image also names the run that built it.
    for vmid in ("8000", "8500"):
        assert on[0][vmid].pop("description") == f"image=<name> image-run={_build_run(proven)}"
        assert off[0][vmid].pop("description") == "image=<name>"
    assert on == off

    # The name on the build node, which a base selection reads, comes last, and
    # only after both copies have been proven.
    rows = _rows(tmp_path / "on")
    named = [(i, n, w[2]) for i, (n, w) in enumerate(rows) if w[:2] == ["qm", "set"] and "--name" in w]
    assert [(n, v) for _, n, v in named] == [("pve2", "8500"), ("pve", "8000")]
    assert named[0][0] > max(i for i, (_, w) in enumerate(rows) if w[:2] == ["qm", "destroy"])


def test_reject_keeps_and_names_both_copies(tmp_path):
    env, recipe = _proof_env(tmp_path)
    env["FAKE_PROOF_FAILS_ON"] = "pve2"
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1 and result.stdout == "", result.stderr
    assert "FAILED during proof of pve2:8500: leftovers" in result.stderr, result.stderr
    state = _state(tmp_path)
    for vmid in ("8000", "8500"):
        assert state[vmid]["template"] == 1
        assert state[vmid]["name"] == _build_run(result)
        assert state[vmid]["description"] == _mark(result, "image-failed")
    assert set(state) == {*_cluster(), "8000", "8500"}
    assert _delete_lines(result) == [("pve-host.invalid", "8000"), ("pve2-host.invalid", "8500")]
    assert not _build_log(tmp_path).exists()


def test_reject_before_the_copy_names_one(tmp_path):
    env, recipe = _proof_env(tmp_path)
    env["FAKE_PROOF_FAILS_ON"] = "pve"
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1 and result.stdout == "", result.stderr
    assert "FAILED during proof of pve:8000: leftovers" in result.stderr, result.stderr
    assert "build key present" in result.stderr
    state = _state(tmp_path)
    assert set(state) == {*_cluster(), "8000"}
    assert state["8000"]["description"] == _mark(result, "image-failed")
    assert _delete_lines(result) == [("pve-host.invalid", "8000")]
    # Past the checks before the build, the replica node was not asked for
    # anything, so it need not answer.
    assert [c for c in _pve_cmds(tmp_path, "pve2") if not c.startswith(("pvesh get ", "ls -d "))] == []


def test_reject_after_a_failed_copy_names_what_there_is(tmp_path):
    env, recipe = _proof_env(tmp_path)
    env["FAKE_PVE_RESTORE_FAIL"] = "1"
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1, result.stderr
    assert "FAILED during copy image" in result.stderr
    assert _delete_lines(result) == [("pve-host.invalid", "8000")]
    assert f"a guest 8500 there with image-run={_build_run(result)} in its description" in result.stderr, result.stderr
    assert _state(tmp_path)["8000"]["description"] == _mark(result, "image-failed")


def test_reject_takes_the_name_back_after_half_an_accept(tmp_path):
    # The replica has its final name when naming the build node's copy fails.
    env, recipe = _proof_env(tmp_path)
    env["FAKE_PVE_FAIL"] = "pve qm set 8000 --name example-"
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1 and result.stdout == "", result.stderr
    assert "FAILED during accept image" in result.stderr
    state = _state(tmp_path)
    for vmid in ("8000", "8500"):
        assert state[vmid]["name"] == _build_run(result), vmid
        assert state[vmid]["description"] == _mark(result, "image-failed"), vmid


# Another run of the same recipe and commit, started in the same minute, gives
# its image the same name.
OTHER_IMAGE_RUN = "ib-209912310000-0123456789abcdef"
SAME_NAME = {
    "candidate": _guest("pve", OTHER_IMAGE_RUN, template=1,
                        description=f"image-candidate=<image> image-run={OTHER_IMAGE_RUN}"),
    "accepted": _guest("pve", "<image>", template=1, description=f"image=<image> image-run={OTHER_IMAGE_RUN}"),
}


@pytest.mark.parametrize("fails_on", ["pve", ""], ids=["reject", "accept"])
@pytest.mark.parametrize("other", sorted(SAME_NAME))
def test_another_runs_image_of_the_same_name_is_left_alone(tmp_path, other, fails_on):
    # It took this build's VMID while the proof ran. A proof that fails must
    # not reject it, and one that passes must not accept it.
    env, recipe = _proof_env(tmp_path)
    env.update(FAKE_PVE_TAKEOVER=f"image-proof|{json.dumps(SAME_NAME[other])}", FAKE_PROOF_FAILS_ON=fails_on)
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1 and result.stdout == "", result.stderr
    theirs = json.loads(json.dumps(SAME_NAME[other]).replace("<image>", _image_name(result)))
    assert _state(tmp_path)["8000"] == theirs
    # No advice to delete another build's image.
    assert _delete_lines(result) == []
    assert "could not mark image" in result.stderr


@pytest.mark.parametrize("other", sorted(SAME_NAME))
def test_another_runs_image_at_the_replica_vmid_is_left_alone(tmp_path, other):
    env, recipe = _proof_env(tmp_path)
    guest = json.dumps(dict(SAME_NAME[other], node="pve2"))
    env.update(FAKE_PVE_TAKEOVER=f"image-proof|{guest}", FAKE_PVE_TAKEOVER_VMID="8500")
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1 and result.stdout == "", result.stderr
    assert "FAILED during copy image" in result.stderr
    assert _state(tmp_path)["8500"] == json.loads(guest.replace("<image>", _image_name(result)))
    # This build's own copy is still marked.
    assert _state(tmp_path)["8000"]["description"] == _mark(result, "image-failed")
    assert _delete_lines(result) == [("pve-host.invalid", "8000")]


@pytest.mark.parametrize("node, vmid", [("pve2", "8500"), ("pve", "8000")])
def test_accept_that_lost_its_reply_is_rejected_on_both_nodes(tmp_path, node, vmid):
    # The node gave the copy its final name, but the connection dropped before
    # the build heard of it. The build fails, so the name has to go again.
    env, recipe = _proof_env(tmp_path)
    env["FAKE_PVE_LOST_REPLY"] = f"{node} qm set {vmid} --name example-"
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1 and result.stdout == "", result.stderr
    assert "FAILED during accept image" in result.stderr
    renamed = [(n, w[2]) for n, w in _rows(tmp_path) if w[:2] == ["qm", "set"] and _image_name(result) in w]
    assert renamed[-1] == (node, vmid)
    state = _state(tmp_path)
    for v in ("8000", "8500"):
        assert state[v]["name"] == _build_run(result), v
        assert state[v]["description"] == _mark(result, "image-failed"), v
    assert _delete_lines(result) == [("pve-host.invalid", "8000"), ("pve2-host.invalid", "8500")]
    assert not _build_log(tmp_path).exists()


@pytest.mark.parametrize("extra", [
    {"FAKE_PVE_TEMPLATE_RC": "255"},                                      # converted, but reported as failed
    {"FAKE_PVE_FAIL": "pve qm set 8000 --description 'image-candidate="},  # converted, not marked yet
], ids=["reported-failure", "unmarked"])
def test_reject_marks_a_template_that_still_has_its_build_tags(tmp_path, extra):
    env, recipe = _proof_env(tmp_path)
    env.update(extra)
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1, result.stderr
    assert "FAILED during save image" in result.stderr
    assert _state(tmp_path)["8000"]["description"] == _mark(result, "image-failed")
    assert _delete_lines(result) == [("pve-host.invalid", "8000")]


def test_unproven_copy_is_not_offered(tmp_path):
    # The copy exists before its own proof has run: neither the copy's script
    # nor the build may tell anyone to use it.
    offer = "Update your templates.yaml"
    env, recipe = _proof_env(tmp_path)
    env["FAKE_PROOF_FAILS_ON"] = "pve2"
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1, result.stderr
    assert "Sync Complete!" in result.stderr
    assert offer not in result.stderr and "template_locations" not in result.stderr, result.stderr
    assert "[image-build] candidate: pve:8000\n" in result.stderr and "[image-build] image: " not in result.stderr

    # Without a proof, both are as they were.
    env, recipe = _pve_env(tmp_path / "off", _cluster())
    result = _build(env, recipe, "proxmox")
    assert offer in result.stderr and "[image-build] image: pve:8000,pve2:8500\n" in result.stderr


def test_unclear_conversion_of_a_candidate_is_not_to_be_finished_by_hand(tmp_path):
    env, recipe = _proof_env(tmp_path)
    env["FAKE_PVE_TEMPLATE_RC"] = "255"
    result = _build(env, recipe, "proxmox")
    assert "VM 8000 is now a template" in result.stderr, result.stderr
    assert "by hand" not in result.stderr, result.stderr


def test_reject_without_a_template(tmp_path):
    # Nothing was saved, and the build VM is gone: nothing to name.
    env, recipe = _proof_env(tmp_path)
    env["FAKE_PVE_TEMPLATE_FAIL"] = "1"
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1, result.stderr
    assert set(_state(tmp_path)) == set(_cluster())
    assert _delete_lines(result) == []
    assert "could not mark" not in result.stderr, result.stderr

    # The build VM could not be destroyed either: it keeps the tags by which
    # --reap finds it.
    env, recipe = _proof_env(tmp_path / "kept")
    env.update(FAKE_PVE_TEMPLATE_FAIL="1", FAKE_PVE_FAIL="pve qm destroy 8000")
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1, result.stderr
    assert _state(tmp_path / "kept")["8000"]["description"].startswith(f"image-build={_build_run(result)} ")


def test_template_changes_hold_the_vmid_lock(tmp_path):
    env, recipe = _proof_env(tmp_path / "accept")
    assert _build(env, recipe, "proxmox").returncode == 0
    env, recipe = _proof_env(tmp_path / "reject")
    env["FAKE_PROOF_FAILS_ON"] = "pve"
    assert _build(env, recipe, "proxmox").returncode == 1
    for sub, sets in (("accept", 5), ("reject", 4)):
        locks = (tmp_path / sub / "pve.log.locks").read_text().splitlines()
        assert [c for c in locks if not c.endswith(" held")] == [], sub
        # Two or three VMs configured; the candidate mark; the final marks.
        assert len([c for c in locks if c.startswith("set ")]) == sets + (sub == "accept"), locks


def _proof_exec(tmp_path: Path, vmid: str) -> list:
    # One for each copy proven, each in a VM with the lowest free VMID.
    execs = [w for _, w in _rows(tmp_path) if w[:4] == ["qm", "guest", "exec", vmid]]
    assert len(execs) == 2, execs
    return execs[0][execs[0].index("--") + 1:]


def test_proof_opens_through_the_agent(tmp_path):
    env, recipe = _proof_env(tmp_path)
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 0, result.stderr
    # The script, whole, as one word no shell on the way reads.
    shell, flag, command = _proof_exec(tmp_path, "8001")
    assert (shell, flag) == ("/bin/bash", "-c")
    script = base64.b64decode(re.search(r"echo ([A-Za-z0-9+/=]+) \| base64 -d", command).group(1)).decode()
    assert script.startswith("#!/usr/bin/env bash\nset -- 'AAAAC3FAKEPUBLIC' no 'ssh-ed25519 ")
    assert script.endswith((IMAGE_BUILD / "proof_open_linux.sh").read_text())
    # Nobody logs in to the copy before it has run.
    calls = (tmp_path / "calls.log").read_text()
    cloned = calls.index("qm clone 8000 8001 ")
    assert calls.index(" /bin/bash -c ", cloned) < calls.index(" builder@", cloned)


def test_proof_opens_through_the_agent_on_windows(tmp_path):
    env, recipe = _proof_env(tmp_path, os_family="windows")
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 0, result.stderr
    *powershell, encoded = _proof_exec(tmp_path, "8001")
    assert powershell[0] == "powershell.exe" and powershell[-1] == "-EncodedCommand"
    script = base64.b64decode(encoded).decode("utf-16-le")
    assert script.startswith("& {\n") and "-BuildKey 'AAAAC3FAKEPUBLIC'" in script
    # A Windows command line ends at 32767 characters.
    assert len(encoded) < 30000


def test_failed_open_script_fails_the_proof(tmp_path):
    env, recipe = _proof_env(tmp_path)
    env["FAKE_PVE_FAIL"] = "pve qm guest exec 8001"
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 1, result.stderr
    assert "FAILED during proof of pve:8000: start VM" in result.stderr
    assert set(_state(tmp_path)) == {*_cluster(), "8000"}


def test_proof_dry_run_touches_nothing(tmp_path):
    env, recipe = _proof_env(tmp_path)
    result = _build(env, "--dry-run", recipe, "proxmox")
    assert result.returncode == 0, result.stderr
    assert _pve_cmds(tmp_path) == [] and _ssh_calls(tmp_path) == []
    for printed in ("--description 'image-candidate=example-lab-linux-", "proof (verify) of pve:8000",
                    "proof (boot) of pve2:8500", "--description 'image=example-lab-linux-"):
        assert printed in result.stderr, printed
    assert _yaml(result) == "template_locations: {pve: 8000, pve2: 8500}"


# --- a proof: the replica node -----------------------------------------------------------

def test_replica_proof_runs_on_the_replica_node(tmp_path):
    env, recipe = _proof_env(tmp_path)
    result = _build(env, recipe, "proxmox")
    assert result.returncode == 0, result.stderr
    rows = _rows(tmp_path)
    clones = [(n, w) for n, w in rows if w[:2] == ["qm", "clone"]]
    assert [(n, w[2], w[3]) for n, w in clones] == [
        ("pve", str(BASE_VMID), "8000"), ("pve", "8000", "8001"), ("pve2", "8500", "8001")]
    storage = [w[w.index("--storage") + 1] for _, w in clones]
    assert storage == ["build-store", "build-store", "replica-store"]
    # From its clone on, everything done to that VM is done on pve2.
    after = rows[rows.index(clones[2]) + 1:]
    touched = [(n, w[1]) for n, w in after if w[0] == "qm" and "8001" in w and w[1] != "config"]
    assert touched == [("pve2", "set"), ("pve2", "start"), ("pve2", "guest"), ("pve2", "guest"), ("pve2", "guest"),
                       ("pve2", "stop"), ("pve2", "destroy")]
    assert [n for n, w in after if w[0] == "flock" and "/run/lock/image-build-8001.lock" in w] == ["pve2"] * 3
    # SSH to every VM, on either node, goes through the build node: the other
    # one needs no address in the build network.
    jumps = {re.search(r"-J (\S+) ", c).group(1) for c in _ssh_calls(tmp_path) if " builder@" in c}
    assert jumps == {"root@pve-host.invalid"}
    assert set(_state(tmp_path)) == {*_cluster(), "8000", "8500"}


@pytest.mark.parametrize("node, hung", [("pve", "8001"), ("pve2", "8001")])
def test_signal_during_a_proof_leaves_no_vm_on_either_node(tmp_path, node, hung):
    env, recipe = _proof_env(tmp_path)
    # The address read of the proof VM on `node` hangs.
    bin_dir = tmp_path / "hang"
    bin_dir.mkdir()
    fake = bin_dir / "ssh"
    host = {v: k for k, v in HOSTS.items()}[node]
    fake.write_text(f"""#!/bin/sh
case "$*" in *"root@{host} qm guest cmd {hung} network-get-interfaces"*)
  : > "{tmp_path}/hung"; PATH=/usr/bin:/bin exec sleep 30 ;;
esac
exec "{tmp_path}/bin/ssh" "$@"
""")
    fake.chmod(0o755)
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    err = (tmp_path / "stderr.txt").open("w")
    proc = subprocess.Popen(["bash", str(IMAGE_BUILD / "build_image.sh"), str(recipe), "proxmox"], env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err, start_new_session=True)
    try:
        deadline = time.time() + 30
        while not (tmp_path / "hung").exists():
            assert proc.poll() is None and time.time() < deadline, "the proof VM never started"
            time.sleep(0.05)
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=30) == 143
    finally:
        err.close()
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
    copies = {"8000"} if node == "pve" else {"8000", "8500"}
    state = _state(tmp_path)
    assert set(state) == {*_cluster(), *copies}, (tmp_path / "stderr.txt").read_text()
    assert all(state[v]["description"].startswith("image-failed=") for v in copies)


BOTH_NODES = {
    "8003": _guest("pve", "build", status="running", description=EXPIRED),
    "8004": _guest("pve2", "proof", status="running", description=EXPIRED_16),
    "8005": _guest("pve2", "live-proof", status="running", description=UNEXPIRED),
    "8501": _guest("pve2", "replica", template=1, description=EXPIRED),
    "8502": _guest("pve2", "untagged", description="image-candidate=example-lab-linux-abc1234-202601010000"),
}


def test_reap_covers_both_nodes(tmp_path):
    env, _recipe = _pve_env(tmp_path, _cluster(**BOTH_NODES))
    result = _build(env, "--reap", "proxmox", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["would destroy 8003", "would destroy 8004"]
    assert _destroys(tmp_path) == []

    result = _build(env, "--reap", "proxmox")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["destroyed 8003", "destroyed 8004"]
    assert [(n, w[1], w[2]) for n, w in _rows(tmp_path) if w[:2] in (["qm", "stop"], ["qm", "destroy"])] == [
        ("pve", "stop", "8003"), ("pve", "destroy", "8003"), ("pve2", "stop", "8004"), ("pve2", "destroy", "8004")]
    assert set(_state(tmp_path)) == {*_cluster(), "8005", "8501", "8502"}


@pytest.mark.parametrize("node, vmid, images", [("pve", "8000", {}), ("pve2", "8001", {"8000", "8500"})],
                         ids=["build-vm", "proof-vm-on-the-replica-node"])
def test_kept_vm_is_reaped_after_expiry(tmp_path, node, vmid, images):
    env, recipe = _pve_env(tmp_path, _cluster(), PROOF="verify")
    env["HOME"] = str(tmp_path)
    if images:
        env["FAKE_PROOF_FAILS_ON"] = "pve2"
    else:
        env["FAKE_SSH_FAIL_ON"] = "verify.sh"
    result = _build(env, "--keep-on-failure", recipe, "proxmox")
    assert result.returncode == 1, result.stderr
    guests = _state(tmp_path)
    assert set(guests) == {*_cluster(), vmid, *images}
    assert (guests[vmid]["node"], guests[vmid]["status"]) == (node, "running")
    run_id = re.fullmatch(r"image-build=(ib-\d{12}-[0-9a-f]{16}) image-build-expires=\d{12}",
                          guests[vmid]["description"]).group(1)
    # Both copies are marked as failed all the same.
    assert all(guests[v]["description"].startswith("image-failed=") for v in images)
    # On either node, the way in leads through the build node.
    login = _printed_command(result.stderr, "ssh -i")
    assert f"/{run_id}/key " in login and login.endswith(" -J root@pve-host.invalid builder@192.0.2.10"), login

    reap = ["bash", "-c", _printed_command(result.stderr, "--reap")]
    env.pop("FAKE_SSH_FAIL_ON", None)
    early = subprocess.run(reap, env=env, capture_output=True, text=True, timeout=30)
    assert early.returncode == 0 and early.stdout == "", early.stderr
    assert vmid in _state(tmp_path)
    # Five hours later: a build lives for four.
    _tool(tmp_path / "bin", "date", 'PATH=/usr/bin:/bin exec date -d "+5 hours" "$@"\n')
    late = subprocess.run(reap, env=env, capture_output=True, text=True, timeout=30)
    assert late.returncode == 0, late.stderr
    assert late.stdout == f"destroyed {vmid}\n"
    assert set(_state(tmp_path)) == {*_cluster(), *images}


def test_reap_reports_an_unreachable_replica_node(tmp_path):
    env, _recipe = _pve_env(tmp_path, _cluster(**BOTH_NODES))
    env["FAKE_PVE_UNREACHABLE"] = "pve2"
    result = _build(env, "--reap", "proxmox")
    assert result.returncode == 1, result.stderr
    assert result.stdout.splitlines() == ["destroyed 8003"]
    assert "pve2" in result.stderr
    assert set(_state(tmp_path)) == {*_cluster(), "8004", "8005", "8501", "8502"}


@pytest.mark.parametrize("fail", ["pve pvesh get /nodes/pve/qemu/8003/config",
                                  "pve2 pvesh get /nodes/pve2/qemu/8004/config"], ids=["build", "replica"])
def test_reap_skips_a_vm_whose_config_is_unreadable(tmp_path, fail):
    # A VM that is gone when its turn comes (another reap took it) must not
    # hide those listed after it, on its node or on the other one. The exit
    # code says that the list was not complete.
    guests = dict(BOTH_NODES, **{"8006": _guest("pve", "later", status="running", description=EXPIRED),
                                 "8007": _guest("pve2", "later", status="running", description=EXPIRED)})
    env, _recipe = _pve_env(tmp_path, _cluster(**guests))
    env["FAKE_PVE_FAIL"] = fail
    result = _build(env, "--reap", "proxmox")
    assert result.returncode == 1, result.stderr
    skipped = fail.split("/")[-2]
    assert result.stdout.splitlines() == [f"destroyed {v}" for v in ("8003", "8006", "8004", "8007") if v != skipped]
    assert f"cannot read the config of VM {skipped} on {fail.split()[0]}; skipping it" in result.stderr


def test_reap_with_one_node_for_both_roles(tmp_path):
    env, _recipe = _pve_env(tmp_path, _cluster(**{"8003": BOTH_NODES["8003"]}))
    Path(env["IMAGE_BUILD_CONFIG"]).write_text(
        PVE_CONFIG.replace("NODE=pve2", "NODE=pve").replace("pve2-host.invalid", "pve-host.invalid"))
    result = _build(env, "--reap", "proxmox")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["destroyed 8003"]


# --- sync_template.sh -------------------------------------------------------------


def _sync(tmp_path: Path, *args, **extra_env):
    env = _fake_pve(tmp_path, dict(os.environ), {"8002": _guest("pve", "tmpl", template=1),
                                                 "8502": _guest("pve2", "other")})
    env.update(extra_env)
    result = subprocess.run(["bash", str(SYNC), *args], env=env, capture_output=True, text=True,
                            timeout=60, stdin=subprocess.DEVNULL)
    return result, _pve_cmds(tmp_path, "pve2")


SYNC_ARGS = ("pve-host.invalid", "8002", "pve2-host.invalid", "replica-store")


def test_sync_template_fixed_target_vmid(tmp_path):
    for vmid in ("8500", "8999"):
        result, pve2 = _sync(tmp_path / vmid, *SYNC_ARGS, vmid, FAKE_PVE_NEXTID="8124")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not any("/cluster/nextid" in c for c in pve2), pve2
        restores = [c for c in pve2 if c.startswith("qmrestore ")]
        assert len(restores) == 1 and restores[0].endswith(
            f"/vzdump-qemu-8002-2026_11_08-00_00_00.vma.zst {vmid} --storage replica-store"), pve2
        assert f"pve2-host.invalid: {vmid}" in result.stdout
        assert _state(tmp_path / vmid)[vmid]["template"] == 1

    # Without the argument, the next free VMID is asked for, as before.
    result, pve2 = _sync(tmp_path / "next", *SYNC_ARGS, FAKE_PVE_NEXTID="8124")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "pvesh get /cluster/nextid" in pve2
    assert [c for c in pve2 if c.startswith("qmrestore ")][0].endswith(" 8124 --storage replica-store")
    assert "Next available VMID: 8124" in result.stdout

    # Outside 8500-8999, not a number, or a sixth argument: refused before any ssh.
    for sub, extra in (("v9000", ["9000"]), ("v8499", ["8499"]), ("v99999", ["99999"]),
                       ("bad", ["85x2"]), ("empty", [""]), ("six", ["8501", "x"])):
        result, _pve2 = _sync(tmp_path / sub, *SYNC_ARGS, *extra)
        assert result.returncode == 1, (sub, result.stdout)
        assert _ssh_calls(tmp_path / sub) == [], sub
    assert "8500-8999" in _sync(tmp_path / "msg", *SYNC_ARGS, "9000")[0].stdout

    # A target VMID already in use is refused before anything is dumped.
    result, _pve2 = _sync(tmp_path / "used", *SYNC_ARGS, "8502")
    assert result.returncode == 1, result.stdout
    assert "already in use" in result.stdout
    assert not any(c.startswith(("vzdump", "qmrestore")) for c in _pve_cmds(tmp_path / "used"))


def test_sync_template_of_a_candidate_offers_nothing(tmp_path):
    result, _pve2 = _sync(tmp_path / "candidate", *SYNC_ARGS, "8501", SYNC_TEMPLATE_CANDIDATE="1")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "New template:  VMID 8501" in result.stdout
    assert "templates.yaml" not in result.stdout and "template_locations" not in result.stdout, result.stdout
    result, _pve2 = _sync(tmp_path / "plain", *SYNC_ARGS, "8501")
    assert "Update your templates.yaml with:" in result.stdout


# A dump of 8002 that another run left behind: in the shared dump directory,
# where a run by hand that failed puts it, or in that run's own, where only a
# killed run leaves one.
LEFTOVERS = ("/var/lib/vz/dump/vzdump-qemu-8002-2026_01_01-00_00_00.vma.zst",
             "/var/lib/vz/dump/sync-template-8002-0123456789abcdef/vzdump-qemu-8002-2026_01_01-00_00_00.vma.zst")


def _sync_env(tmp_path: Path, dumps: dict, **extra_env) -> dict:
    env = _fake_pve(tmp_path, dict(os.environ), {"8002": _guest("pve", "tmpl", template=1)})
    state = json.loads((tmp_path / "pve-state.json").read_text())
    (tmp_path / "pve-state.json").write_text(json.dumps(dict(state, dumps=dumps)))
    env.update(extra_env)
    return env


def _dumps(tmp_path: Path) -> dict:
    """The dumps on each node now."""
    dumps = json.loads((tmp_path / "pve-state.json").read_text())["dumps"]
    return {node: found for node, found in dumps.items() if found}


@pytest.mark.parametrize("leftover", LEFTOVERS, ids=["shared-dir", "run-dir"])
def test_sync_template_automated_ignores_a_leftover_backup(tmp_path, leftover):
    # The image builder runs it with stdin closed. A dump left by an
    # interrupted copy, on either node, neither stops it nor is used or
    # deleted; its own dumps are gone.
    left = {"pve": [leftover], "pve2": [leftover]}
    env = _sync_env(tmp_path, left)
    result = subprocess.run(["bash", str(SYNC), *SYNC_ARGS, "8502"], env=env, capture_output=True, text=True,
                            timeout=60, stdin=subprocess.DEVNULL)
    assert result.returncode == 0, result.stdout + result.stderr
    restores = [c for c in _pve_cmds(tmp_path, "pve2") if c.startswith("qmrestore ")]
    assert len(restores) == 1 and leftover not in restores[0], restores
    assert _state(tmp_path)["8502"]["template"] == 1
    assert _dumps(tmp_path) == left


def test_sync_template_automated_removes_its_backup_when_it_fails(tmp_path):
    left = {"pve": [LEFTOVERS[0]], "pve2": [LEFTOVERS[0]]}
    env = _sync_env(tmp_path / "fails", left, FAKE_PVE_RESTORE_FAIL="1")
    result = subprocess.run(["bash", str(SYNC), *SYNC_ARGS, "8502"], env=env, capture_output=True, text=True,
                            timeout=60, stdin=subprocess.DEVNULL)
    assert result.returncode == 255, result.stdout + result.stderr
    assert _dumps(tmp_path / "fails") == left

    # The same when the build is stopped during the copy.
    env = _sync_env(tmp_path / "stopped", left, FAKE_PVE_RESTORE_HANG="1")
    proc = subprocess.Popen(["bash", str(SYNC), *SYNC_ARGS, "8502"], env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        deadline = time.time() + 30
        while not (tmp_path / "stopped" / "pve.log.hung").exists():
            assert proc.poll() is None and time.time() < deadline, "qmrestore never ran"
            time.sleep(0.05)
        os.killpg(proc.pid, signal.SIGTERM)
        assert proc.wait(timeout=20) == 143
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
    assert _dumps(tmp_path / "stopped") == left


def _sync_by_hand(env: dict, answers: str):
    """Run the copy with a terminal as stdin, on which `answers` are typed."""
    master, slave = pty.openpty()
    try:
        os.write(master, answers.encode())
        return subprocess.run(["bash", str(SYNC), *SYNC_ARGS, "8502"], env=env, capture_output=True, text=True,
                              timeout=60, stdin=slave)
    finally:
        os.close(slave)
        os.close(master)


@pytest.mark.parametrize("node", ["pve", "pve2"], ids=["source", "target"])
def test_sync_template_by_hand_reuses_a_backup_and_keeps_it(tmp_path, node):
    left = {node: [LEFTOVERS[0]]}
    result = _sync_by_hand(_sync_env(tmp_path, left), "y\n")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Sync Complete!" in result.stdout
    assert not any(c.startswith("vzdump") for c in _pve_cmds(tmp_path))
    assert _state(tmp_path)["8502"]["template"] == 1
    assert _dumps(tmp_path) == left


@pytest.mark.parametrize("hang", ["FAKE_PVE_SCP", "FAKE_PVE_RESTORE_HANG"], ids=["transfer", "restore"])
def test_sync_template_by_hand_never_offers_a_running_copys_backup(tmp_path, hang):
    # An automated copy of the same template is under way: its backup on the
    # target node is still growing, or is complete and about to be removed.
    env = _sync_env(tmp_path, {})
    proc = subprocess.Popen(["bash", str(SYNC), *SYNC_ARGS, "8501"], env=dict(env, **{hang: "hang"}),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                            start_new_session=True)
    try:
        deadline = time.time() + 30
        while not (tmp_path / "pve.log.hung").exists():
            assert proc.poll() is None and time.time() < deadline, "the copy never got there"
            time.sleep(0.05)
        running = _dumps(tmp_path)
        assert len(running["pve2"]) == 1, running
        # Any backup it offered would be accepted.
        result = _sync_by_hand(env, "y\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Found existing backup" not in result.stdout, result.stdout
        assert sum(c.startswith("vzdump") for c in _pve_cmds(tmp_path)) == 2
        assert _dumps(tmp_path) == running
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


def test_sync_template_by_hand_leaves_only_complete_backups_to_the_next_run(tmp_path):
    shared = "/var/lib/vz/dump/vzdump-qemu-8002-2026_11_08-00_00_00.vma.zst"
    # The transfer is cut: the source's backup is complete, the target's not.
    env = _sync_env(tmp_path / "transfer", {})
    result = _sync_by_hand(dict(env, FAKE_PVE_SCP="fail"), "")
    assert result.returncode != 0
    assert _dumps(tmp_path / "transfer") == {"pve": [shared]}

    # The restore fails: both are complete, and the next run uses one.
    env = _sync_env(tmp_path / "restore", {})
    result = _sync_by_hand(dict(env, FAKE_PVE_RESTORE_FAIL="1"), "")
    assert result.returncode != 0
    assert _dumps(tmp_path / "restore") == {"pve": [shared], "pve2": [shared]}
    result = _sync_by_hand(env, "y\n")
    assert result.returncode == 0, result.stdout + result.stderr
    assert sum(c.startswith("vzdump") for c in _pve_cmds(tmp_path / "restore")) == 1
    assert _state(tmp_path / "restore")["8502"]["template"] == 1


def test_sync_template_by_hand_declined_backups_are_kept(tmp_path):
    left = {"pve": [LEFTOVERS[0]], "pve2": [LEFTOVERS[0]]}
    result = _sync_by_hand(_sync_env(tmp_path, left), "n\nn\n")
    assert result.returncode == 0, result.stdout + result.stderr
    assert sum(c.startswith("vzdump") for c in _pve_cmds(tmp_path)) == 1
    assert _dumps(tmp_path) == left
