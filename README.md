# lab-image-builder

Builds VM images for lab environments from a recipe, on Proxmox, AWS, GCP or
Azure (the Azure backend has run live for Linux; no Windows image has been
built on Azure yet).
It is plain bash plus each platform's own CLI: no Packer, Vagrant, Ansible or
Terraform, and no disk conversion. Each backend builds from its own base, so
one recipe yields one native image per platform.

A build starts a build VM from the backend's base, uploads the recipe's
payload, runs the recipe's setup and verify scripts, seals the VM, saves the
image, destroys the build VM and prints the `templates.yaml` lines for the
new image. Only a build that passed verify and seal is saved. With `PROOF` in
the recipe (Proxmox so far), it also boots and tests a copy of the saved image
before it reports the image as good.

The full runbook (config keys, recipe keys, the backend contract, tags,
reaping, building the Proxmox base templates for Ubuntu, Rocky Linux and
Windows Server) is
[`scripts/image_build/README.md`](scripts/image_build/README.md).

## Recipes live in the repos that use them

This repo holds the builder only. No recipe, payload, host, account, project
or image ID is in it. A recipe is a `.env` file inside the git repository
whose content it builds, next to the payload it uploads: a consuming
repository keeps its own recipes and bases next to its content. The image
name carries the short commit of that repository, so a recipe must be
committed before it is built.

## Quick start

Requirements on the machine that runs a build: bash, git, tar, OpenSSH,
`pgrep` (procps; a build or `--reap` refuses to start without it, a dry run
does not need it), and, per backend, `python3` for Proxmox, the AWS CLI v2
for AWS, `gcloud` for GCP, `az` for Azure.

```bash
cp scripts/image_build/config.env.example scripts/image_build/config.env
# Fill in only the section for your backend. config.env is untracked.

# Finds what would fail a build on the platform. Reads only, starts nothing.
scripts/image_build/build_image.sh --check path/to/recipe.env aws

# Always dry-run first: prints every command a build would run, runs none.
scripts/image_build/build_image.sh --dry-run path/to/recipe.env aws

scripts/image_build/build_image.sh path/to/recipe.env aws
# If it fails, --keep-on-failure leaves the VM up for you to look at.

# One build can hand files, such as a join secret, to the next: "Pass files
# between builds" in the runbook.
scripts/image_build/build_image.sh --outputs ~/handover/1 path/to/first.env aws \
  && scripts/image_build/build_image.sh --inputs ~/handover/1 path/to/second.env aws

# Remove expired build VMs a killed build left behind.
scripts/image_build/build_image.sh --reap aws --dry-run
scripts/image_build/build_image.sh --reap aws
```

The backend is `proxmox`, `aws`, `gcp` or `azure`.

## Per-deployment values

A recipe that sets `LAB_VALUES=yes` (the default is `no`) gets a small
receiver installed right after its payload upload and before its setup runs.
The receiver travels as the input of the one SSH command that installs it,
never through a file at a known path. A lab portal then hands each
deployment of the image its own values (flags, passwords, tokens) after the
VM starts, through the QEMU guest agent's `exec` with the values as its
input. The image needs the guest agent running with `guest-exec` allowed,
as the Proxmox bases have it.

| | Linux | Windows |
|---|---|---|
| Receiver | `/usr/local/sbin/lab-values`, root, 0755 | `C:\ProgramData\LabPlayground\lab-values.ps1`, protected DACL: SYSTEM and Administrators full control |
| Directory | `/etc/lab-playground/`, root, 0700 | `C:\ProgramData\LabPlayground\`, owner Administrators, protected DACL: SYSTEM and Administrators full control, inherited by what it holds |
| Values file | `deployment.json`, root, 0600 | `deployment.json`, SYSTEM and Administrators only, UTF-8 without BOM |
| Hook (optional) | `on-values`: executable, root's, not group- or world-writable | `on-values.ps1`: no ACE for anyone but SYSTEM and Administrators |
| Command | `/usr/local/sbin/lab-values receive`, as root | `powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File C:\ProgramData\LabPlayground\lab-values.ps1 -Receive`, as SYSTEM |

The input is one JSON document on stdin, accepted in this profile only:

- 1-4096 bytes of ASCII with no control characters but tab, LF, CR and DEL
  (anything else as a `\u` escape);
- strict JSON (RFC 8259), one top-level object, nested at most 64 levels
  deep (the top-level object counts as one);
- each top-level key written without escapes and only once;
- `"schema": 1` (the number), a string `deployment_id` and an object
  `values`; other members are kept.

The file holds exactly those bytes. The receiver prints nothing on any path,
and exits 0 only after it has read its input to the end, checked it, put the
file in place in one step (a failed replace leaves the previous file), run
the hook, if there is one, to success, and found the file still in place
with the same bytes and protection. The hook gets the file's path as its
only argument, and its output is discarded. A setup installs it next to the
receiver. On Windows the hook runs with `$ErrorActionPreference = 'Stop'`:
any error it lets through fails the delivery, even one written with
`-ErrorAction Continue`, while one it catches or silences with
`-ErrorAction SilentlyContinue` does not. Windows PowerShell 5.1 turns a
native command's stderr into such an error, so send that output to `$null`
or a file.

| Exit | Meaning |
|---|---|
| 0 | Delivered. |
| 64 | Empty or oversize input, outside the profile above, or a usage error. |
| 65 | The hook failed, or moved, changed or replaced the file. |
| 66 | An unsafe path: a directory on the way, the receiver, the file or the hook is a link, has another owner, or can be changed by anyone else (Linux, where the values directory must also be exactly 0700); or carries an ACE for anyone else, a deny ACE, no full control for SYSTEM, or (directory and receiver) an unprotected DACL (Windows). Nothing was read or written. |
| 73 | The file could not be written or put into place. |

`lab-values check` (`-Check` on Windows) runs the path checks alone.

The seal of every Linux and Windows build, with or without `LAB_VALUES`,
removes a leftover `deployment.json` and its temporary files and fails if
one survives; this is the one change for builds that do not set the key. It
removes nothing through a symlink, junction or (Linux) a directory others
can change, and never removes a directory. With `LAB_VALUES=yes` the seal
also checks the whole installation itself, from the root down, and only
then runs the receiver's `check`, so a bad installation stops the build
instead of every deployment of the image.

## `scripts/sync_template.sh`

The Proxmox backend calls `scripts/sync_template.sh` to copy each built
template to the replica node. This is a copy of the same script in
Ragnar-Lab-Playground, which keeps its own for operators who sync templates by
hand. A change to one must be made to the other.

Each run dumps the template into a directory of its own on both nodes,
`/var/lib/vz/dump/sync-template-<vmid>-<random>`, and removes only that. No
run looks into another's directory, which may still be in use. A `kill -9` or
a lost node can leave one: delete it by hand once its run is over.

- **Run by a program** (stdin is not a terminal, as in a build), it never asks
  and never uses a backup that is already there, and it removes its own
  directory on every exit.
- **Run by hand**, it offers a backup of the same VMID it finds in
  `/var/lib/vz/dump` itself, first on the target node, then on the source
  node. A backup it did not make is kept; delete it when you no longer need
  it. If the run fails, it moves its own backup there if that is complete, and
  the next run offers it.

It ends with the `templates.yaml` lines for the two templates.
`SYNC_TEMPLATE_CANDIDATE=1` in the environment leaves them out: the builder
sets it while an image with `PROOF` has not passed yet.

## Tests

The tests run every backend against fake CLIs; they reach no host or cloud.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install pytest==9.0.3
python -m pytest
```

They need Linux (or another POSIX system) with bash, git, tar, pgrep, flock
and python3. A few tests in `tests/test_image_build_powershell.py` need native
Windows APIs (SDDL parsing and NTFS ACLs) and are skipped elsewhere; CI runs
that file on Windows in its own job. The test that checks the pinned
Win32-OpenSSH download against the published release runs only with
`IMAGE_BUILD_NETWORK_TESTS=1`.

## History

The builder moved out of
[Ragnar-Lab-Playground](https://github.com/Ragnar-Security/Ragnar-Lab-Playground)
at commit `070daad`. Its history up to the move is in that repo.

## License

Apache License 2.0; see [LICENSE](LICENSE).
