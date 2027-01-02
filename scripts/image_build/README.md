# Image builder

`build_image.sh` builds a VM image from a recipe on one backend: Proxmox, AWS,
GCP or Azure. It is plain bash plus each platform's own CLI. There is no
Packer, Vagrant, Ansible or Terraform, and no disk conversion (no
`import-image`, no Google image import). Each backend builds from its own
base, so one recipe yields one native image per platform.

This directory is in a public repo. It holds no hosts, account or project IDs,
image IDs or keys. Those go in `config.env`, which is untracked.

## What it does

```
build_image.sh [--dry-run] [--allow-dirty] [--catalog-dir DIR] [--keep-on-failure]
               [--inputs DIR] [--outputs DIR] <recipe.env> <backend>
build_image.sh --check [--catalog-dir DIR] [--inputs DIR] [--outputs DIR] <recipe.env> <backend>
build_image.sh --reap <backend> [--dry-run]
```

`<backend>` is `proxmox`, `aws`, `gcp` or `azure`. A build runs these steps in order:

1. Read the recipe and the config, and check them. Name the image.
2. Resolve the base image or template for the backend, and look for what would
   fail the build later. See "Check a recipe before you build it".
3. Start a build VM from it, with a fresh SSH key made for this run, and wait
   until SSH answers three times in a row, 10 seconds apart (a failed answer
   starts the count again).
4. Upload the recipe's payload to the VM, over SSH. Each upload step (create
   the payload directory, copy `payload.tgz`, extract it, remove it) is
   idempotent, so one whose SSH or SCP connection fails with exit 255 is run
   again every 10 seconds, until `IMAGE_BUILD_SSH_WAIT_SECONDS` runs out or
   the build expires (`IMAGE_BUILD_TTL_MINUTES`), whichever comes first; any
   other failure stops the build at once. Setup, verify and seal are never
   retried. See "SSH at first boot".
5. Run the setup script, `SETUP_PASSES` times. After each pass, wait for SSH;
   if the setup asked for a reboot (exit 100), reboot the VM, wait for a new
   boot and then for three answers in a row. See "Rules for setup scripts".
6. Run the verify script. A failure stops the build; nothing is saved.
7. Seal the VM (`seal_linux.sh` or `seal_windows.ps1`). A failure stops the
   build; nothing is saved.
8. Save the image on the backend.
9. Append a line to the build log.
10. If requested, write a pending catalog image entry.
11. Destroy the build VM and print the `templates.yaml` lines.

With `PROOF=verify` or `PROOF=boot` in the recipe, the build VM is destroyed
right after the save, and a copy of the saved image must boot and pass before
steps 9 to 11: see "Proof: boot the saved image". A build can also take files
from an earlier build and hand files to a later one: see "Pass files between
builds".

A trap destroys the build VM on every exit, including an error, Ctrl-C,
SIGTERM and SIGHUP, in any phase (start, SSH wait, upload, setup, verify,
seal, save), and then removes the run's temporary directory (the build key
and `payload.tgz`). If the destroy itself fails, the script says so and tells
you to run `--reap`. Only a build that passed verify and seal is saved, logged
and printed. The one exception is `--keep-on-failure`: see "Diagnose a build
that fails".

The trap holds up when the signal also killed the processes around the
builder:

- It sends TERM to the in-flight child (the setup `ssh`, an upload `scp`, a
  read from the platform that never answers)
  and everything under it (found with `pgrep -P`), waits up to
  `IMAGE_BUILD_CHILD_STOP_SECONDS` (default 20), then KILLs whatever is
  left. The destroy's process tree is killed the same way at its bound.
- It removes the run's temporary directory (the build key and
  `payload.tgz`) next, before the destroy: no backend's destroy needs them,
  so they are gone even if the destroy hangs.
- It ignores SIGPIPE, and its first log line tells it whether stderr still
  has a reader. If the signal also killed the reader (a `tee`, or the pipe
  into a log file), stderr moves to `/dev/null`, so neither the trap nor the
  destroy it runs dies writing to the dead pipe. Its messages are then lost;
  the exit code still says the build was stopped.
- It ignores every further HUP, INT and TERM, and so do the tools the destroy
  runs, so a second signal (another Ctrl-C, a signal to the whole process
  group) cannot cut the destroy short. The trap runs once, and tries the
  destroy once.
- Because it cannot be interrupted, the destroy is bounded instead: after
  `IMAGE_BUILD_DESTROY_TIMEOUT_SECONDS` (default 900) it is KILLed, and the
  trap prints one line starting `ERROR: the destroy did not finish` that
  names the backend and the build VM to destroy by hand. The exit code stays
  the signal's (or 1 on a failure). Some destroys wait for the deletion to
  finish (an Azure resource-group delete; on AWS, `aws ec2 wait
  instance-terminated`, which gives up after 10 minutes), so do not set the
  bound much lower on those backends.

The destroy at the end of a successful save (step 11) has the same bound. If
it fails or runs out of time, the trap tries once more; the build then exits 1
even if that worked, because the image was saved and logged but the
`templates.yaml` lines were not printed.

To stop a build, signal the `build_image.sh` process itself
(`kill -TERM <pid>`). Whether it shares a process group with whatever launched
it depends on the launcher, so a signal to the launcher's group may not reach
it. `kill -9` cannot be trapped: a build stopped that way leaves its build VM
for `--reap`.

**It does not:** edit `templates.yaml` (it prints lines for you to paste),
push anything, touch the portal's database, or copy an image between clouds.
It never overwrites an existing image.

**Output for the portal.** The printed lines are fragments of a machine
entry in the portal's `templates.yaml`. Proxmox prints
`template_locations: {<node>: <vmid>, <replica node>: <vmid+500>}`; AWS
`aws: {image_id, instance_type, disk_gb}`; GCP
`gcp: {image, machine_type, disk_gb}` (`backend_templates_yaml` in each
`backends/<name>.sh`). Azure prints `azure: {image, vm_size, disk_gb}`, but
the portal has no Azure backend: it knows `proxmox`, `aws` and `gcp`
(`KNOWN_BACKENDS` in its `app/backends/base.py`) and refuses a group that
names any other backend as an unknown backend. An Azure image built here is
for use outside the portal.

### Check a recipe before you build it

```bash
build_image.sh --check /path/to/recipe.env proxmox
```

`--check` does steps 1 and 2 above and stops. It reads the platform for real
and changes nothing there or in the recipe's repo: no VM, no key, no log. It
prints every problem the backend finds, not only the first. Exit 0 means that it
found none, 1 that the build would fail (or that the base cannot be found), and
2 that the recipe, the config or the options are refused, as in a build. A dirty
repo is only a warning. `--check` does not go with `--dry-run`, which is the
opposite: it prints every command and asks the platform nothing.

Every build runs the same checks before it starts a VM.

| Backend | What is checked |
|---|---|
| Proxmox | `DISK_GB` equals the base template's disk; a VMID pair is free; `PVE_NODE` has `PVE_STORAGE` and `PVE_REPLICA_NODE` has `PVE_REPLICA_STORAGE`, both enabled there; for a recipe with `PROOF`, `PVE_BUILD_BRIDGE` exists on `PVE_REPLICA_NODE`. Only a warning: a storage that the cluster does not record as `available`, and a `PVE_REPLICA_NODE` that does not answer over SSH. |
| AWS | The subnet and the security group exist; the subnet's zone offers `AWS_INSTANCE_TYPE`; the root disk is not smaller than the snapshot of the base's root volume. |
| GCP | The subnet exists in the zone's region; `GCP_MACHINE_TYPE` exists in the zone; the boot disk is not smaller than the base image. |
| Azure | Nothing more than the base. |

Only a definite answer stops a build. A check that gets none, because the
account may not make that read for example, prints `WARNING: could not check
...` and the build goes on. Two cases always end that way: a custom GCP machine
type, and a disk smaller than what a public AMI maps, whose owner lets nobody
read its snapshot (EC2 most likely refuses that disk). On Proxmox there is no
check of free space: thin storage does not say what a build will need. On AWS,
`--check` does not tell whether the builder may stop its VM for the save: a build
asks that as soon as the VM runs, and ends there if the answer is no.

### Diagnose a build that fails

**The step and the times.** A build ends with a table of how long each step
took, on stderr, whether it passed or not. The step that failed is marked, and
the last line names it again with the exit code:

```
[image-build] time per step (h:mm:ss):
[image-build]   0:00:02  resolve base
[image-build]   0:00:03  check recipe
[image-build]   0:01:10  start build VM
[image-build]   0:00:04  upload payload
[image-build]   0:12:31  setup pass 1/1
[image-build]   0:00:08  verify (failed)
[image-build]   0:00:05  cleanup
[image-build]   0:14:03  total
[image-build] FAILED during verify (exit 1); no image was recorded
```

**A saved log.** Set `IMAGE_BUILD_LOG_DIR` to an existing directory, and every
build also writes its stderr to `<run ID>.log` in it. The run ID is the build's,
which its first line shows. The log is complete when the build has ended, also
when a signal ended it or when whatever read stderr is gone. Two exceptions: a
log that cannot be written (a full disk, a file system that does not answer)
stays short, which holds up neither the build nor its cleanup, and is reported;
and what the platform's tools print during the cleanup, such as the command that
deletes a rejected image, goes to stderr only. The log is off by default, and
only its owner can read the file, because it holds whatever the recipe's scripts
print. Choose a directory outside the recipe's repo: a log in
it makes the repo dirty, and the next build refuses that. Nothing deletes old
logs. `--dry-run`, `--check` and `--reap` write none.

**Keep the VM.** With `--keep-on-failure`, a build that fails while its VM can be
reached leaves the VM running:

- the build VM, from its first SSH answers until the seal starts;
- a proof VM, from its first SSH answers until its proof has passed. The image is
  rejected and marked as failed all the same, and kept as always.

The build then prints the `ssh` command to log in, jump host included, the time
at which the VM expires, and the `--reap` command that destroys it from then on.
Run that one with the same config and credentials as the build. If the VM no
longer answers over SSH, for example because it never came back from a reboot,
it is kept all the same: the build says so, and the platform's console is the
way in. The exit code is still 1. On Linux, `builder` has passwordless `sudo`; on Windows
you are `Administrator`.

- The VM's key moves to `~/.image-build/kept/<run ID>/key` (directory 0700, file
  0600). `--reap` does not delete it: use the `rm` command the build prints. The
  key opens that one VM and nothing else.
- The VM keeps the tags and the expiry it was started with, so it lives for
  `IMAGE_BUILD_TTL_MINUTES` from its start, not from the failure. On a cloud it
  costs money until it is deleted, and `--reap` has to be run: nothing runs it by
  itself. On AWS (Linux) and GCP the VM also ends by itself, with all that is on
  it, `IMAGE_BUILD_MAX_RUN_MINUTES` after its start: see "How long a build VM can
  live". To be rid of the VM sooner, delete it on the platform.
- A kept VM still holds the files the build took with `--inputs`, and those it
  would have handed over.
- In every other case the VM is destroyed as without the option: after a signal
  (Ctrl-C included), when the seal or the save fails, when no VM answered over
  SSH, when the key cannot be stored, and when nobody reads stderr any more, so
  that nobody would learn of the VM.

### Output and exit codes

Stdout carries only the `templates.yaml` lines (for `--reap`, the IDs it
reaped). Everything else, including every `DRY-RUN:` line, goes to stderr.

| Exit | Meaning |
|---|---|
| 0 | Success |
| 1 | A build or reap failed while running. This includes errors a backend raises after the config passed: a malformed `BASE_AWS`, `BASE_GCP` or `BASE_AZURE`, no image matching the base, a base of the other OS family (Azure), a problem that the checks before the build found (see "Check a recipe before you build it"), a bad public key, a VMID outside the Proxmox block, a failed setup, verify or seal, an output that is missing or cannot be read, outputs that could not be written to the `--outputs` directory (the image is good and logged then), no SSH (or no new boot after a reboot) within `IMAGE_BUILD_SSH_WAIT_SECONDS`, a destroy that was refused, a failed proof. Once the build has begun (base resolution onwards), every failure is 1, even one where a backend or a tool it ran exited 2. |
| 2 | The core rejected the input before any VM started: bad usage or option, no `pgrep` (except in a dry run), unknown backend, unreadable recipe, a missing or invalid recipe key (`OS_FAMILY`, `KEEP_SSH`, `PROOF`, the integer keys including a set `*_DISK_GB` override, `PAYLOAD_DIR`, `SETUP`/`VERIFY`/`PROOF_SCRIPT`), `PROOF` on a backend that cannot prove an image, a missing `BASE_<BACKEND>` key, a recipe key the backend requires (`AZURE_VM_SIZE` on Azure), a recipe outside a git repo, a dirty repo, an invalid `IMAGE_BUILD_TTL_MINUTES`, `IMAGE_BUILD_SSH_WAIT_SECONDS`, `IMAGE_BUILD_CHILD_STOP_SECONDS` or `IMAGE_BUILD_DESTROY_TIMEOUT_SECONDS`, an `IMAGE_BUILD_MAX_RUN_MINUTES` that is invalid or too short (AWS and GCP), an `IMAGE_BUILD_LOG_DIR` that is no writable directory, an invalid image name, a config that sets a recipe key, an `--inputs` or `--outputs` directory that is refused (see "Pass files between builds"), or a config the backend's `backend_check_config` rejects. |
| 129, 130, 143 | Hung up (HUP), interrupted (INT) or terminated (TERM); the trap still ran |

### Image names and the build log

The image is named `<IMAGE_PREFIX>-<sha7>-<yyyymmddhhmm>` (UTC). `sha7` is the
first seven characters of the HEAD commit of the git repo that holds the
recipe. The name may contain only `a-z`, `0-9` and `-`, must start with a
letter, and is at most 63 characters, so `IMAGE_PREFIX` is at most 42.

The recipe's repo must be clean, or the build stops with exit 2. The one
exception is the build log itself (`coursework/deploy/image-build/BUILD-LOG.tsv`,
new or modified), so you can build one recipe on several backends and commit
the log once at the end. Any other change, even next to the log, still
refuses the build. `--allow-dirty` overrides that for a self-test; the commit
is then recorded as `<sha7>-dirty`. Do not use it for a real build.

Each saved image adds one tab-separated line to
`coursework/deploy/image-build/BUILD-LOG.tsv` in the recipe's repo:
`date, backend, image_id, image_name, base_id, recipe, commit, verify`.
A dry run only prints the line. The path is fixed in `build_image.sh`
(`BUILD_LOG_REL`, relative to the recipe repo's root); the builder creates
the directory and writes the header on the first saved image.

### Catalog image entries

To prepare an image for a version 2 catalog, create a pending directory
outside the catalog, then pass it to the builder:

```bash
mkdir -p catalog-pending
build_image.sh --catalog-dir catalog-pending /path/to/recipe.env proxmox
```

The directory must already exist, must not be included by a live catalog,
and requires `python3` on the build host. The builder refuses `images.d/`
as a destination. A successful save writes `<IMAGE_PREFIX>.json` under the
pending directory. This is a catalog fragment with only an `images` mapping.
It records the Proxmox build and replica VMIDs and template names, or the
saved cloud image ID. Several backends can update the same entry without
losing each other's results. A dry run previews the entry on stderr and
does not change the directory. The version 1 snippet still goes to stdout.

If the pending write fails after the image was saved and logged, the build
exits 1 and prints the image ID and a command to retry **only** the pending
write after fixing its error. There is no need to build another image.

After approving the pending result, run the portal's catalog CLI against the
catalog you intend to update:

```bash
python -m app.catalog promote /path/to/catalog.next catalog-pending/example-lab.json
```

Only the portal's promotion command validates and writes the live catalog
fragment. The builder never promotes it. Promotion replaces the whole live
`images.d/<name>.yaml` with the pending file, so keep one pending directory
per image and let every backend's build write into it: a backend that is
only in the live file is lost when the pending file is promoted.

## Config keys

Copy `config.env.example` to `config.env` (untracked) and fill in the section
for your backend. Set `IMAGE_BUILD_CONFIG=/path/to/file` to use another file.
The backend checks its own keys and names any that are missing or malformed.

The file is sourced in a subshell, and only the keys of the backend you build
on come back: names starting `PVE_` (Proxmox), `AWS_`, `GCP_` or `AZ_`
(Azure). Anything else it sets is ignored, so it cannot change the builder's
own state (for example `DRY_RUN`). A config that sets a recipe key
(`DISK_GB`, `AWS_INSTANCE_TYPE`, `GCP_MACHINE_TYPE`, `AZURE_VM_SIZE`,
`PVE_CORES`, a `BASE_*` key, ...) stops the build with exit 2: only the
recipe sets those.

| Backend | Key | Meaning |
|---|---|---|
| Proxmox | `PVE_HOST` | Address of the build node. Reached as root over SSH, key auth. Also the jump host to every build and proof VM, on either node, so it needs an address in the build network. |
| Proxmox | `PVE_NODE` | Node that runs the build VM: your cluster's node name. Lowercase letters, digits and `-` only, as `templates.yaml` takes it; checked before the build. Set it explicitly: `build_image.sh` has built-in fallbacks (`pve`, `pve2`) that match no real cluster. |
| Proxmox | `PVE_REPLICA_NODE` | Node that receives the template copy: your cluster's second node name. Same rule as `PVE_NODE`; set it explicitly. |
| Proxmox | `PVE_REPLICA_HOST` | Address of the replica node. |
| Proxmox | `PVE_STORAGE` | Storage for the build VM's disk on `PVE_NODE`. |
| Proxmox | `PVE_REPLICA_STORAGE` | Storage for the replica template. |
| Proxmox | `PVE_BUILD_BRIDGE` | Bridge of the provisioning network (has internet). For a recipe with `PROOF`, it must exist on `PVE_REPLICA_NODE` too. |
| Proxmox | `PVE_BUILD_VLAN` | VLAN tag of that network, 1-4094. For a recipe with `PROOF`, the network between the nodes must carry it to both, so that a VM on `PVE_REPLICA_NODE` gets an address and `PVE_HOST` reaches it. `PVE_REPLICA_NODE` itself needs no address on it. |
| AWS | `AWS_BUILD_REGION` | Region. Every call names it; a profile default never decides. |
| AWS | `AWS_BUILD_SUBNET_ID` | A public subnet in the build VPC, not the lab VPC. |
| AWS | `AWS_BUILD_SG_ID` | Security group that admits SSH from the build host only. |
| GCP | `GCP_BUILD_PROJECT` | Project ID. |
| GCP | `GCP_BUILD_ZONE` | Zone, for example `us-east1-b`. |
| GCP | `GCP_BUILD_SUBNET` | Subnet of the build network, separate from the lab network. The builder creates no firewall rule: the network must allow `tcp/22` from the build host to the build instance's external IP (and egress for what the recipe installs). |
| Azure | `AZ_SUBSCRIPTION_ID` | Subscription ID (a GUID). Every call names it; the CLI's default subscription never decides. |
| Azure | `AZ_BUILD_LOCATION` | Location, for example `eastus`. The build subnet and the gallery must be in it. |
| Azure | `AZ_BUILD_SUBNET_ID` | Resource ID of the build subnet, `/subscriptions/<id>/resourceGroups/<rg>/providers/Microsoft.Network/virtualNetworks/<vnet>/subnets/<subnet>`, in `AZ_SUBSCRIPTION_ID`. Its NSG admits `tcp/22` from the build host only. |
| Azure | `AZ_GALLERY_RG` | Resource group of the Azure Compute Gallery. |
| Azure | `AZ_GALLERY` | Name of the gallery (letters, digits, `.` and `_`). |

Every build and every `--reap` needs `pgrep` (procps on Linux; macOS ships
it). The exit trap uses `pgrep -P` to find everything a stopped command
started, so the builder refuses to start without it (exit 2); a dry run does
not need it.

The Proxmox backend needs `python3` on the machine running the build. The AWS
backend needs the AWS CLI v2 on `PATH`, the GCP backend `gcloud`, and the
Azure backend `az`, logged in (none is checked in a dry run). On AWS, the identity
that builds must be allowed `ec2:StopInstances` on the build VM, besides starting
and terminating it and making the image: the VM is stopped for the save.

`IMAGE_BUILD_TTL_MINUTES` (environment, default 240) sets how long a build's
resources live before `--reap` may remove them, and
`IMAGE_BUILD_MAX_RUN_MINUTES` (environment, default 315) after how long a build
VM on AWS (Linux) or GCP ends by itself: see "How long a build VM can live".
`IMAGE_BUILD_SSH_WAIT_SECONDS` (environment, default 900) bounds each wait for
the build VM: for SSH after it starts and after each setup pass, for a Linux VM
on AWS to arm the timer that ends it, for a new boot after a reboot, and for the
payload upload's retries.
`IMAGE_BUILD_BACKENDS_DIR` (environment) changes where `<backend>.sh` is read
from.
`IMAGE_BUILD_CHILD_STOP_SECONDS` (environment, default 20) and
`IMAGE_BUILD_DESTROY_TIMEOUT_SECONDS` (environment, default 900) bound the
end of a build: how long the exit trap gives the running command after TERM
before KILL, and how long one destroy of the build VM may run, in the trap or
as the build's last step (see "What it does").
`IMAGE_BUILD_LOG_DIR` (environment, default unset) names a directory in which
every build saves its log (see "Diagnose a build that fails").

## Recipe keys

A recipe is a sourced `.env` file inside a git repo. Only the recipe may set
these keys; values in your shell environment are ignored. It is sourced in a
subshell and only these keys are taken from it: anything else it sets or
defines (a variable such as `DRY_RUN`, a function) has no effect on the build.
Values arrive exactly as written, spaces, quotes and globs included.

| Key | Required | Meaning |
|---|---|---|
| `IMAGE_PREFIX` | yes | Start of the image name. At most 42 characters. |
| `OS_FAMILY` | yes | `linux` or `windows`. |
| `PAYLOAD_DIR` | yes | Directory to upload, relative to the recipe file. |
| `SETUP` | yes | Setup script, relative to `PAYLOAD_DIR`. |
| `VERIFY` | yes | Verify script, relative to `PAYLOAD_DIR`. |
| `BASE_PROXMOX` | yes | Proxmox: a template name glob. The newest match on `PVE_NODE` is used. |
| `BASE_AWS` | yes | AWS: `<owner>:<AMI name glob>`. Owner is `self`, `amazon` or an account ID. The newest available AMI wins. |
| `BASE_GCP` | yes | GCP: `<image project>/<image family>`. |
| `BASE_AZURE` | Azure only | Azure: a marketplace URN `<publisher>:<offer>:<sku>:<version>` (`latest` resolves to the newest version, which the build log records), or a gallery image-version resource ID `/subscriptions/.../galleries/<gallery>/images/<definition>/versions/<X.Y.Z>`. |
| `DISK_GB` | yes | Root disk size in GB. On Proxmox it must equal the base template's disk size: the build checks it and stops otherwise (see "Proxmox"). |
| `AWS_INSTANCE_TYPE` | yes | For example `t3.small`. |
| `GCP_MACHINE_TYPE` | yes | For example `e2-standard-2`. |
| `AZURE_VM_SIZE` | Azure only | For example `Standard_B2s`. |
| `PVE_MEMORY_MB` | yes | Build VM memory on Proxmox. |
| `PVE_CORES` | yes | Build VM cores on Proxmox. |
| `AWS_DISK_GB` | no | Root disk size on AWS only, instead of `DISK_GB`. |
| `GCP_DISK_GB` | no | Boot disk size on GCP only, instead of `DISK_GB`. `windows-cloud/windows-2022` is a 50 GB image, so GCE refuses a smaller disk. |
| `AZURE_DISK_GB` | no | OS disk size on Azure only, instead of `DISK_GB`. Azure's Windows marketplace images are 127 GB. |
| `SETUP_PASSES` | no | How many times to run `SETUP` (default 1). |
| `KEEP_SSH` | no | `yes` or `no` (default `no`). See "Host SSH". |
| `GCP_IMAGE_FAMILY` | no | Family the new GCP image joins (default `IMAGE_PREFIX`). |
| `PAYLOAD_EXCLUDE` | no | Space-separated `tar --exclude` globs applied to the payload. |
| `LAB_VALUES` | no | `yes` or `no` (default `no`). `yes` installs the per-deployment values receiver before setup and has the seal check it; see "Per-deployment values" in the top-level `README.md`. |
| `PROOF` | no | `verify`, `boot` or `off` (default `off`). Boots a copy of the saved image before the build counts as done. Proxmox only so far. See "Proof: boot the saved image". |
| `PROOF_SCRIPT` | no | Script that `PROOF=verify` runs in the copy, relative to `PAYLOAD_DIR` (default: the `VERIFY` script). Allowed only with `PROOF=verify`. |
| `OUTPUTS` | no | Names of the files this build hands to a later one. Needs `--outputs DIR`. See "Pass files between builds". |
| `INPUTS` | no | Names of the files this build takes from an earlier one. Needs `INPUTS_FROM` and `--inputs DIR`. |
| `INPUTS_FROM` | no | `IMAGE_PREFIX` of the recipe that `INPUTS` come from. |

All of the keys marked "yes" must be set for every backend, even one you are
not building on; the unused keys are just not read. The recipe must set the
`BASE_*` key of the backend you name, or the build stops with exit 2; so must
a recipe built on Azure set `AZURE_VM_SIZE`, which no other backend needs.
The `*_DISK_GB` overrides exist because one disk size cannot fit every
platform's base: Proxmox requires `DISK_GB` to equal its template
(`base-ws2022` is 40 GB) while GCP and Azure refuse a disk smaller than their
image. Proxmox ignores all three.
`SETUP`, `VERIFY` and `PROOF_SCRIPT` may use only letters, digits, space and
`._+-/`, with no `..` component, and the files must exist. `SETUP_PASSES`,
`DISK_GB`, `PVE_MEMORY_MB`, `PVE_CORES` and any `*_DISK_GB` that is set must
be positive integers.

The payload is uploaded to `/tmp/image-build` on Linux and `C:\image-build` on
Windows. Setup and verify run as root (Linux, through `sudo`) or in PowerShell
(Windows), with the payload directory as the working directory on Linux.

### Rules for setup scripts

- **Never reboot from a setup script. Exit 100 instead.** Exit 0 means done.
  Exit 100 means done, but the VM needs a reboot: the core reboots it
  (`sudo systemctl reboot` on Linux, `Restart-Computer -Force` on Windows,
  started in the background so the SSH call returns; on Azure the backend's
  `backend_reboot` runs `az vm restart` instead), then waits until SSH
  answers with a boot ID other than the one it recorded before the setup ran
  (Linux `/proc/sys/kernel/random/boot_id`; Windows the creation time of the
  System process, PID 4, which no clock change moves). Only then does the
  next pass or verify run, so nothing runs against a VM that is still on its
  way down. No new boot within
  `IMAGE_BUILD_SSH_WAIT_SECONDS` fails the build. Any other exit code fails
  the build.
- **A dropped session must have been a reboot.** If the setup's SSH session
  ends with exit 255, the core waits the same way and goes on only if the boot
  ID changed; otherwise the build fails ("SSH dropped during setup but the VM
  did not reboot").
- **The VM must come back at the same address.** The core does not re-resolve
  it after a reboot.
- A dry run prints the boot-ID read and the reboot command an exit 100 would
  run, and runs neither.
- **Ubuntu clears `/tmp` at boot.** If `/tmp/image-build` has vanished, the
  core uploads the payload again before the next setup pass and before verify.
  Do not depend on state written under `/tmp` surviving a reboot. That includes
  `build-outputs`: write outputs after the last reboot, or in the verify script.
- **The payload never ships.** Setup, verify (which holds solve steps) and any
  tarballs are deleted by the seal. The seal exits 1 if it finds them still
  present, and the build then saves nothing.

### SSH at first boot

One SSH answer does not mean SSH is up. On Proxmox clones of `base-ws2022`,
`sshd` (started by `SetupComplete.cmd`) answered the builder's first probe
and then failed the next connection, with exit 255 or a timeout during the
banner exchange, two or three times in each build, all within the first
seconds after boot; probes from 28 seconds after boot onwards all succeeded.
So every wait for SSH needs three answers in a row: after start, after a
setup pass that exits 0, and after a reboot (once the new boot ID shows up,
within the same `IMAGE_BUILD_SSH_WAIT_SECONDS`). The upload, which runs first,
retries only an exit 255, only for its own idempotent steps, and only until
`IMAGE_BUILD_SSH_WAIT_SECONDS` runs out or the build's expiry
(`BUILD_EXPIRES_UTC`, the start of that minute) arrives, whichever is first:
past the expiry `--reap` may destroy the build VM. No attempt starts after
that deadline, the sleep before a retry is cut short to end at it, and each
attempt's SSH `ConnectTimeout` (10 s) is cut to the time left. The retries are
logged (`payload upload: ... lost its SSH connection (exit 255); retrying in
10s`). An exit 255 during setup still means "the VM rebooted, or the build
fails"; verify and seal fail on any non-zero exit. Linux builds take the same
path: it costs them two extra probes (20 seconds) per wait and nothing else.

## Proof: boot the saved image

Verify runs in the build VM, before the seal, the save and the first boot of
a copy. An image can pass it and still not work: a service that was started
but never enabled, a file under `/tmp`, a disk that does not boot. A recipe
that sets `PROOF` has a copy of the saved image tested as well.

| `PROOF` | What is tested in the copy |
|---|---|
| `off` (default) | Nothing; the build is exactly what it was without the key. |
| `boot` | It boots, carries nothing left over from the build, and has SSH host keys of its own. |
| `verify` | The same, and then the payload is uploaded again and `PROOF_SCRIPT` (by default the `VERIFY` script) must exit 0. |

Setup never runs in a proof: it would repair what the proof is there to find.

**The order.** After the save, the build:

1. destroys the build VM (on Proxmox, it became the template), so only one VM
   exists at a time;
2. starts a proof VM from the saved image, with a run ID, an expiry and an SSH
   key of its own;
3. has a guest script (`proof_open_linux.sh` or `proof_open_windows.ps1`) run
   in it before anyone can log in. The script first writes down what the image
   should not have carried, then lets the proof's key in, and turns SSH on
   unless the recipe set `KEEP_SSH=yes`;
4. waits for SSH, and fails the proof on any finding of the script:
   - `build payload present`: `/tmp/image-build` or `C:\image-build`;
   - `build key present`: the build's SSH key, whatever its comment, in an
     `authorized_keys` file of root or any user, or in Windows'
     `administrators_authorized_keys`;
   - `deployment values present`: a `deployment.json` of the per-deployment
     values receiver;
   - `ssh is on`: SSH running or enabled, unless `KEEP_SSH=yes`;
5. fails the proof if the copy has an SSH host key that the build VM or an
   earlier copy had;
6. with `PROOF=verify`, uploads the payload and runs the script;
7. destroys the proof VM. On Proxmox it then copies the template to the replica
   node and does steps 2 to 5 and 7 there with that copy, because it was made
   by a backup and a restore and may fail on its own;
8. accepts the image. Only now is it logged, offered as a catalog entry and
   printed.

With `KEEP_SSH=yes` the image has to bring SSH up by itself; the proof does
not start it, so an image whose sshd is broken fails with `no stable SSH`.

**A saved image is a candidate until then.** No build picks a candidate, or an
image that failed, as its base. On Proxmox it keeps its run ID (`ib-...`) as
its name, which `BASE_PROXMOX` never matches, and its description is
`image-candidate=<image-name> image-run=<run-id>`. The run ID is that of the
build. The proof's outcome is written only to a template of the same run, not
to one that merely has the same image name.

**What a failed proof leaves.** The build exits 1 and names the step, for
example `FAILED during proof of pve:8000: leftovers`. The proof VM is
destroyed, or kept with `--keep-on-failure`. Nothing is logged, written to the catalog directory or printed on
stdout. The image is kept so that you can look at it: each copy is marked as
failed (`image-failed=<image-name> image-run=<run-id>` in the description on
Proxmox), and the command that deletes it is printed. Delete it when you are
done with it: on Proxmox it holds its VMIDs until then. The same happens when
a signal stops the build at any point from the save to the acceptance. After a
`kill -9`, `--reap` removes an expired proof VM as it does a build VM, on
either node, and a candidate stays behind to be deleted by hand.

**When to set `PROOF_SCRIPT`.** The proof script runs in a sealed image that
has just booted. Give it a script of its own when `VERIFY`

- can only run once, or changes what it checks;
- needs something the seal removes, or something setup left in `/tmp`;
- expects services to be up already. The builder waits for SSH only, so a
  proof script must itself wait, with a limit, for what the lab starts at
  boot.

**When to leave `PROOF=off`.** An image that gives itself a fixed address at
its first boot cannot be proven: the proof VM runs on the shared build
network, where the builder would not find it and the address may be taken. The
build network has internet access, so a proof does not show that a lab works
without it either.

A proof adds one start of the image, and on Proxmox one per node, each a full
clone, to the build's time. `IMAGE_BUILD_SSH_WAIT_SECONDS` bounds each wait
for SSH, and every VM has the whole `IMAGE_BUILD_TTL_MINUTES` before it
expires.

A backend must know how to prove an image. Proxmox does; AWS, GCP and Azure
refuse a recipe with `PROOF=verify` or `boot` (exit 2, before anything
starts).

## Pass files between builds

Some images only work together: a server that joins the domain of another
image's domain controller needs a secret that exists only once that controller
has been built. One build can hand such files to a later one, without a person
copying them and without git. Nothing prints what is in them.

The first recipe names the files, and one of its scripts writes them to
`build-outputs`, a directory that the builder makes in the payload directory:

```bash
# dc/recipe.env (the other keys as usual)
IMAGE_PREFIX=example-dc
OUTPUTS='join.env ca.crt'
```

```bash
# dc/payload/verify.sh, which runs in the payload directory
printf 'JOIN_SECRET=%s\n' "$secret" > build-outputs/join.env
cp /etc/ssl/example/ca.crt build-outputs/
```

The second recipe names the files it needs and the `IMAGE_PREFIX` they must come
from. Its scripts find them in `build-inputs`:

```bash
# server/recipe.env
IMAGE_PREFIX=example-server
INPUTS=join.env
INPUTS_FROM=example-dc
```

```bash
# server/payload/setup.sh
. build-inputs/join.env
```

One command then builds both, unattended:

```bash
build_image.sh --outputs ~/handover/example-1 dc/recipe.env proxmox \
  && build_image.sh --inputs ~/handover/example-1 server/recipe.env proxmox
```

Both recipes can be in one repo: the build log that the first build writes does
not make the repo dirty for the second.

**Keep the directory.** It is needed again to rebuild only the second image, for
as long as the first image is in use: a new build of the first image makes new
files. Any number of builds may use one directory, of the same recipe or of
several, each with the files it names; a build changes nothing in it. The
directory is as secret as the files in it: only its owner can read it, and nothing
deletes it for you.

| | Linux | Windows |
|---|---|---|
| Write outputs to | `/tmp/image-build/build-outputs/` | `C:\image-build\build-outputs\` |
| Read inputs from | `/tmp/image-build/build-inputs/` | `C:\image-build\build-inputs\` |

Both are in the payload directory, so the seal deletes them with it, and a proof
looks for them in the image. The seal deletes files, as for any payload; it does
not overwrite the disk blocks they were in. On a Linux build VM, only the build's
user and root can read the two directories. On a Windows build VM, the payload
directory is not private from other accounts of that VM, whatever is in it.

**Names.** `OUTPUTS` and `INPUTS` hold file names, separated by spaces: letters,
digits, `.`, `_` and `-`, starting with a letter or digit and not ending with a
dot. No paths, no name twice (upper and lower case count as the same), and not
`IMAGE`. A payload of a recipe with one of these keys may not have a
`build-inputs` or `build-outputs` of its own.

**`--outputs DIR`.** `DIR` must not exist, the directory it goes in must, and it
may not be inside the recipe's repo; the build checks this before it starts a VM.
After verify, and before the seal, it reads the files as root or Administrator.
Each must be there, be a regular file (no link), and have 1 byte to 1 MiB, or the
build fails, before anything is saved. In a proof the script may write the files
again; those are not read.

The build creates `DIR` only when the image is saved and, with `PROOF`, accepted,
and the build VM is destroyed. It writes the files, and then a file `IMAGE`:

```
image=example-dc-abc1234-202601311200
backend=proxmox
commit=abc1234
```

`IMAGE` says that the files are whole and that this image was saved and accepted.
It does not say that the build passed to the end: its row in the build log comes
later. A build that fails or is stopped earlier, even with `kill -9`, makes no
`DIR`. The files are then only in the build's temporary directory
(`image-build.*` in `$TMPDIR` or `/tmp`), which every end but a `kill -9` removes.

Two things can go wrong when the image is already good. The image is then logged
and printed as usual, and the build exits 1, so that a command after `&&` does not
run:

- `DIR` exists by now. The files go to `DIR.<run ID>`, which the build names. It is
  as good as `DIR` for `--inputs`.
- The files cannot be written, for example because the disk is full, or not within
  15 seconds. The image then has no usable outputs: build it again to get them. If
  the file system stopped answering, a `DIR` without `IMAGE` may be left; delete it.

**`--inputs DIR`.** The build copies the files when it starts and does not look at
`DIR` again. It uploads them with every upload of the payload, so they are there
after a reboot that cleared `/tmp`, and in a proof with `PROOF=verify`.
`PAYLOAD_EXCLUDE` does not apply to them. The build refuses to start (exit 2) if
`DIR` has no `IMAGE`, if that names an image of another prefix than `INPUTS_FROM`
or another backend, or if a file is missing, empty, larger than 1 MiB or not a
regular file.

A recipe with one of the keys needs the option that goes with it, and the option
needs the key; anything else is refused with exit 2. `--check` and `--dry-run`
want them too, check the same things, and create nothing. One recipe may have both
`INPUTS` and `OUTPUTS`.

## Host SSH: `KEEP_SSH`

| Image is | Set | Effect |
|---|---|---|
| Shipped to students | `KEEP_SSH=no` (default) | Host SSH ships off. |
| Used as the BASE of a later build (for example a Docker-host image built upon) | `KEEP_SSH=yes` | Host SSH stays on, so the next build can log in. |

On Linux, `seal_linux.sh <yes|no>` always removes the payload, empties
`/home/builder/.ssh/authorized_keys`, runs `passwd -l builder`, runs
`cloud-init clean --logs` when cloud-init is present, empties
`/etc/machine-id` (and deletes a `/var/lib/dbus/machine-id` that is a file of
its own, from which systemd would fill it again; the usual symlink stays),
deletes the host keys, and empties shell history. Locking
`builder`'s password does not stop the next build on a `KEEP_SSH=yes` base:
with `UsePAM yes` (Ubuntu's and Rocky's default) sshd still accepts a public
key for a password-locked account.

The seal first tells the OpenSSH packaging apart by the unit file it ships
(under `/usr/lib/systemd/system` or `/lib/systemd/system`): `ssh.service` on
Debian and Ubuntu, `sshd.service` on the RHEL family (Rocky). An image with
neither stops the seal (exit 1) before it changes anything.

With `keep_ssh=no` it also turns host SSH off. Since Ubuntu 22.10 `ssh.socket`
owns port 22 and starts `ssh.service` on demand, so on Debian and Ubuntu the
seal disables and masks both units (a unit that does not exist, such as
`ssh.socket` on an older base, is skipped; any other `systemctl` failure fails
the seal) and writes `/etc/ssh/sshd_not_to_be_run`, which both units also
honour. On the RHEL family it disables and masks `sshd.service` and
`sshd.socket` the same way; those units honour no such file.

Whenever it deletes the host keys on Debian or Ubuntu it installs a systemd
drop-in (`ssh.service.d/10-regen-hostkeys.conf`) that resets `ExecStartPre=`
and runs `ssh-keygen -A` and then `sshd -t`. The reset matters: the unit's own
`ExecStartPre=/usr/sbin/sshd -t` would otherwise run first and fail with no
host keys. A clone therefore gets new host keys on a base without cloud-init.
The RHEL family needs no drop-in: `sshd.service` wants `sshd-keygen.target`,
whose `sshd-keygen@` units make every missing host key before sshd starts.

On Windows, `seal_windows.ps1` disables the `sshd` service unless `-KeepSsh`
is passed (which the core does for `KEEP_SSH=yes`). In both modes it deletes
sshd's host keys (`C:\ProgramData\ssh\ssh_host_*`) and fails the seal if one
survives; sshd writes any missing host key when it starts (the Windows base
proves it in `prepare.ps1`). Without `-KeepSsh` that is all a clone needs:
sshd is disabled, and writes its own keys if it is ever enabled.

With `-KeepSsh`, deleting them is not enough. sshd keeps running until the
save shuts the build VM down, and Win32-OpenSSH 10.0 (the Server 2016 base)
registers sshd with "restart on failure": sshd exits uncleanly at the
shutdown, the service manager restarts it, and it writes new keys into the
image (measured on a two-node Proxmox cluster: two clones of such an image shared them). So the
seal also leaves sshd `Manual` and installs a first-boot step that runs as
SYSTEM:

- **What SYSTEM runs, only administrators can change.** The script is
  `C:\ProgramData\image-build-first-boot\first-boot-host-keys.ps1`. The
  directory and the script are owned by Administrators with a protected DACL
  (SYSTEM and Administrators full control, nothing inherited, no one else).
  The startup task `image-build-ssh-host-keys` runs it as SYSTEM, highest
  privileges, and its security descriptor is set to SYSTEM and Administrators
  only. The seal reads all of it back and fails if any other principal holds a
  write right: on the directory, the script, the task (through the Task
  Scheduler API) and the task's file under `System32\Tasks`, plus the right to
  delete a child of the directory's parent. The check reads each security
  descriptor with generic rights mapped and does not subtract deny ACEs, so
  it is stricter than Windows' effective access: it can refuse a grant that a
  deny cancels, never pass one that holds.
- **Keys first, sshd second.** On a clone's first boot the script records the
  fingerprints of whatever keys the image holds, deletes them, runs
  `ssh-keygen -A` with sshd stopped, and checks that an RSA, ECDSA and Ed25519
  pair exist and differ from the image's. Only then does it set sshd
  `Automatic` and start it. Any failure up to that point leaves sshd `Manual`
  and stopped, goes to `first-boot.log` beside the script, and the task runs
  again at the next boot, up to 5 attempts at the keys. Once keys have been
  made they are never deleted again: a later run only starts sshd and cleans
  up.
- **Cleanup never stops sshd.** Once sshd runs on the clone's own keys, the
  script unregisters the task, then deletes itself, then logs; each step is
  best effort. If the task cannot be unregistered, the script stays and the
  next boot runs it again (it only cleans up). A script whose task is gone but
  which cannot be deleted is inert in its administrators-only directory. A
  line that cannot be written to `first-boot.log` goes to the Application
  event log (source `image-build-first-boot`).

## Windows recipes

- Windows images differ in size per platform, so set the disk per backend:
  `DISK_GB=40` for Proxmox (`base-ws2022`), `GCP_DISK_GB=50`
  (`windows-cloud/windows-2022`), `AZURE_DISK_GB=127` (the Windows Server
  marketplace images). EC2 refuses a root volume smaller than the AMI's
  snapshot, so set `AWS_DISK_GB` when `DISK_GB` is smaller than the Windows
  AMI's root volume. For an AMI of another owner the checks can only warn.
- The payload reaches `C:\image-build` as `payload.tgz`, with
  `expand_payload.ps1` beside it. It is extracted with `tar.exe` where
  Windows has it (Server 2019 and later); where it does not (Server 2016 and
  older), `expand_payload.ps1` extracts it with .NET: regular files and
  directories in GNU tar, pax or ustar form, with long names. Before it
  writes anything it decompresses the whole archive once and checks it
  against the gzip trailer (CRC-32 and length), so a truncated or damaged
  archive extracts nothing. It refuses links, devices, absolute paths, paths
  that leave `C:\image-build` or are not valid Windows paths, a tar header
  whose checksum does not match and a tar stream that ends early: such a
  payload fails the build at the upload.
  Both files are deleted after the extract, so a payload may not hold either
  name at its root.
- `seal_windows.ps1` deletes `C:\image-build`,
  `C:\ProgramData\ssh\administrators_authorized_keys` and sshd's host keys
  (see "Host SSH" above), then sets the local
  `Administrator` password to a random 32-character value generated in the
  guest. The value is held in a `SecureString` and is never printed or stored.
- It also deletes the cached DHCP lease values under
  `HKLM\SYSTEM\CurrentControlSet\Services\Tcpip\Parameters\Interfaces\*`
  (`DhcpIPAddress`, `Lease*`, `T1`, `T2` and the rest). No save boots the VM
  again, so the image's clones then start with `DHCPDISCOVER` and each takes its
  own address. Without this, a clone (new MAC, same adapter) asks to renew the
  build VM's address; the DHCP server on Proxmox (dnsmasq, not authoritative)
  ignores that, Windows keeps the unexpired lease, and every clone on one VLAN
  shares one address. The address in use is untouched, so the seal's SSH session
  survives (`ipconfig /release` would cut it). The seal exits 1 if a lease is
  still cached.
- **Sysprep is not run.** Whether and how to run it is to be decided per cloud
  during the first Windows build. On Azure the image is therefore published
  as a *specialized* gallery image (see "Azure").
- The seal does not touch the firewall. The `tcp/22` allow rule that the build
  created stays enabled, even when `sshd` is disabled.
- A Windows command given to the core's remote runner may not contain a double
  quote character.

## The backend contract

Each `backends/<name>.sh` is sourced into the core. It sets
`BACKEND_CONFIG_PREFIX` (for example `AWS_`), the prefix of every config key
it reads (only those come back from `config.env`), and must define these
functions. The full text is in the header of `build_image.sh`.

| Function | Job |
|---|---|
| `backend_check_config` | Exit non-zero, naming the missing key, if the config lacks what the backend needs. Runs in a subshell. |
| `backend_resolve_base <pattern>` | Print exactly one base ID, from the recipe's `BASE_<BACKEND>`. |
| `backend_start <run_id> <base_id> <pubkey_file>` | Start the build VM with the key. Set `BUILD_VM_ID` as soon as anything exists, then `BUILD_SSH_HOST`, `BUILD_SSH_USER`, `BUILD_SSH_JUMP`. |
| `backend_save <image_name>` | Save the image and set `IMAGE_ID`. Clear `BUILD_VM_ID` if the build VM itself became the image. |
| `backend_destroy` | Idempotent. Destroys only this run's build VM: `BUILD_VM_ID`, or (AWS) what carries this run's tag if the create call failed before the ID was recorded. |
| `backend_leftovers` | Print one ID per line: tagged, expired build VMs only. Reads through `query`. |
| `backend_destroy_id <id>` | Re-check the tag through `query`, then destroy through `mutate`. |
| `backend_templates_yaml <image_id>` | Print the `templates.yaml` lines. |

Five optional parts. Azure has the first two, the other backends the third, AWS
and GCP the fourth, AWS the fifth:

| Optional | Job |
|---|---|
| `BACKEND_RECIPE_KEYS` | Space-separated recipe keys (each one of the core's optional keys) this backend requires. A build whose recipe lacks one stops with exit 2. Azure sets `AZURE_VM_SIZE`. |
| `backend_reboot` | Reboot the build VM when a setup pass exits 100, instead of the core's in-guest reboot command. The core then waits for a new boot ID over SSH as always. |
| `backend_check_recipe <base_id>` | Look for what would fail this build later. Read-only, through `query`. Print every problem and return non-zero if there is one; for a read that got no answer, warn and go on. `check_read` does both for a read whose error says whether the thing exists, `check_warning` prints the warning. |
| `BACKEND_SAVE_MINUTES` | How much of the VM's time limit is kept for `backend_save`. Set only by a backend whose build VM ends by itself after `MAX_RUN_MINUTES`, which the core then sets. |
| `backend_check_max_run` | Called once SSH answers, before anything is uploaded. Stops the build if the VM should end by itself and would not. |

Four more make a proof possible. A backend without the first three refuses a
recipe that sets `PROOF`:

| For a proof | Job |
|---|---|
| `backend_prove_start <run_id> <image_ref> <pubkey_file> <open_script_file>` | Start a VM from the saved image, have the open script run in it as root or SYSTEM, and set what `backend_start` sets. The script's arguments are already filled in. |
| `backend_accept <image_name>` | Make the candidate an image that other builds may use, and set the final `IMAGE_ID`. |
| `backend_reject <image_name> <step>` | Mark it as failed and print the command that deletes it on stderr. Runs in the exit trap; must succeed when nothing was saved. |
| `backend_replicate` | Optional: copy the candidate and set `REPLICA_REF`. The copy then gets a boot proof. |

`CANDIDATE` is `1` before `backend_save` when the recipe sets `PROOF`: the
image must then be saved in a form no `backend_resolve_base` picks.

Every function runs with `errexit` in force. A step that may fail must be
guarded inside the backend. Backends reach a platform only through two
helpers: `mutate` for anything that creates, changes or deletes, and `query`
for reads. That is what makes `--dry-run` safe. `backend_start`,
`backend_save`, `backend_reboot` and the proof functions store a read's output
with `capture <name> query ...`, not `name="$(query ...)"`: bash handles a
signal only after a `$(...)` has finished, so a read that hangs would keep the
build VM alive.

A backend may read these variables the core sets: `RUN_ID`,
`BUILD_EXPIRES_UTC` (`yyyymmddhhmm`, UTC), `IMAGE_NAME`,
`IMAGE_BUILD_COMMIT`, `IMAGE_BUILD_RECIPE` (the recipe's path within its
repo), `DRY_RUN` (`0` or `1`) and every recipe and config key. The ownership
unit it creates carries the two tags below ("Tags and labels" says which resource
that is per backend; Azure adds two more) and never `lab-playground-site`.

## Tags and labels

The ownership unit of a build carries two tags (labels on GCP):

| Key | Value |
|---|---|
| `image-build` | The run ID, `ib-<yyyymmddhhmm>-<16 hex>` (64 random bits; builds started before 2026-11-14 used 4 hex, which the Proxmox, AWS and GCP reaps still accept) |
| `image-build-expires` | UTC `yyyymmddhhmm`, `IMAGE_BUILD_TTL_MINUTES` after the build started (default 4 hours) |

Where they go, per backend; everything else a build creates is removed with that unit and is not tagged separately:

| Backend | Tagged ownership unit |
|---|---|
| Proxmox | The build or proof VM's description, as two space-separated words. |
| AWS | The instance and its volumes. |
| GCP | The instance (labels); its boot disk is deleted with it and carries none. |
| Azure | The build's own resource group (which holds the VM, NIC, public IP and disk). The group carries four tags, see "Azure"; the VM in it carries `image-build` and `image-build-expires`. |

What the saved image carries depends on the backend:

| Backend | The saved image carries |
|---|---|
| Proxmox | The description is replaced by `image=<image-name>` and nothing else: no build tags, no recipe or commit tag. The replica copy has the same description. With `PROOF`, it is `image-candidate=<image-name>` until the proof passes, then `image=<image-name>`, or `image-failed=<image-name>` if it fails, and always a second word, `image-run=<run-id>`, with the ID of the build's run. |
| AWS | The AMI and its snapshots carry `image-build-recipe` and `image-build-commit` tags. |
| GCP | The image carries `image-build-recipe` and `image-build-commit` labels, and a description naming the recipe, commit and run ID. |
| Azure | The gallery image version carries `image-build-recipe` and `image-build-commit` tags. |

The image has no expiry tag, because the product does not expire.

**Build resources never carry `lab-playground-site`.** The portal's AWS and
GCP backends (`app/backends/aws.py` and `gcp.py` in Ragnar-Lab-Playground; see
"Safety model and ownership" in its
`docs/CLOUD_BACKENDS.md`) tag the instances and other taggable resources
they create with `lab-playground-site=<LAB_SITE_ID>`, and filter inventory,
reuse and deletes by it. Its GCP networks carry no labels; they are
identified by their `lp-<site-id>-...` names instead. A build resource never
carries the tag, so the portal never lists or deletes a build instance. The
builder, for its part, selects only `image-build`-tagged build VMs when it
cleans up or reaps; it never deletes a saved image. On Proxmox the portal's
sweeper (`app/orphan_reaper.py`) reaps untracked guests whose description has
an `Expires:` line past its grace period; a build description holds
`image-build=` and `image-build-expires=` words and no `Expires:` line, so
the sweeper keeps it.

### What a destroy or a reap will delete

A resource is deleted only after the backend re-reads its tag immediately
before the delete.

- **Cleanup of the current build** (the trap, and `backend_destroy`) requires
  the `image-build` value to equal this run's `RUN_ID`. Otherwise it refuses.
  On AWS, if `run-instances` failed or was interrupted before the instance ID
  was recorded, the cleanup lists the instances in `AWS_BUILD_REGION` tagged
  `image-build=<RUN_ID>` (pending, running, stopping or stopped) and
  terminates each through the same check, so another run's instance is never
  touched. On Azure the unit is the build's resource group, and the build
  owns it only if Azure answered its group PUT with `201 Created` (see
  "Azure"); the cleanup deletes it only while its name, `image-build`,
  `image-build-expires`, `image-build-owner` and `image-build-creating` all
  still match this run (the last two must both be the run's 128-bit nonce).
- **`--reap`** requires all of these:
  - the `image-build` value matches `ib-<12 digits>-<16 hex>` (or the older
    `<4 hex>`; Azure accepts 16 only) exactly;
  - the resource has one `image-build` tag (AWS tags and GCP labels hold one
    value per key; on Proxmox the description may hold only one
    `image-build=` word);
  - `image-build-expires` is 12 digits and earlier than now (UTC);
  - on GCP, the label also equals the instance's own name;
  - on Azure, the resource is a resource group whose name equals the tag,
    whose `image-build-owner` and `image-build-creating` are one and the same
    32-hex nonce (the creation token, below), and whose `image-build-expires`
    is a real UTC calendar minute (`000000000000`, `202613010000` and
    `202602300000` are refused, not read as long expired);
  - on Proxmox, also: the VM is on `PVE_NODE` or `PVE_REPLICA_NODE`, its VMID
    is in `8000`-`8999`, and it is not a template.

A resource that has the tag but fails these checks is never deleted. On AWS
and Azure, one whose `image-build-expires` is missing or malformed is reported
and left out of the list (on Azure, so is one without a valid nonce). One that
is listed but whose tag is not a run ID is refused at the delete, and
`--reap` reports it and exits 1. On Azure, a read counts as "the group does
not exist" only when `az` exits 3 with exactly `ResourceGroupNotFound`;
`SubscriptionNotFound`, an authorization or tenant error, an unknown code or
an empty successful answer fails the destroy instead.

**Deleting an Azure resource group deletes everything in it.** The builder
only ever deletes a group it tagged with its own run ID, whose name is that
run ID; never put anything else in an `ib-...` group.

## Backends

### Proxmox

The build full-clones the newest template matching `BASE_PROXMOX` on
`PVE_NODE` (by the date or timestamp in the last hyphen-separated field of its
name, VMID below 9000). It starts the clone, injects a per-run SSH key through
the guest agent, and reaches it over SSH through `root@PVE_HOST`. After seal,
it shuts the VM down, renames it to the image name, turns the build VM itself
into the template, and copies that to `PVE_REPLICA_NODE` with
`scripts/sync_template.sh`. With `PROOF` in the recipe the rename comes last:
a clone of the template is started and tested on `PVE_NODE`, then a clone of
the copy on `PVE_REPLICA_NODE`, stored on `PVE_REPLICA_STORAGE`, and only then
do both get the image's name. SSH to both goes through `root@PVE_HOST`.

**Disk size.** The backend does not resize, so every Proxmox image has the
base template's disk size. `DISK_GB` must equal it: before cloning, the build
(and `--check`) reads the base's `scsi0` size and stops (exit 1, nothing cloned)
if it differs from `DISK_GB` or cannot be read. Set `DISK_GB` to the base's size, or build a base of
the wanted size: `proxmox_base_ubuntu.sh --disk` sets it. The size may be
written in K, M, G or T (`20480M` is 20 GiB); it matches `DISK_GB` only when
it is exactly that many GiB, so `20.5G` never does.

**VMIDs.**

| Role | Node | VMID |
|---|---|---|
| Build VM and template | `PVE_NODE` | `8000`-`8499` (the lowest value whose replica ID is also free) |
| Replica | `PVE_REPLICA_NODE` | build VMID + 500, so `8500`-`8999` |
| Proof VM | the node of the copy it is made from | as for a build VM |

**Never create or clone a guest at VMID 9000 or above.** The portal's VMID
allocator takes the cluster's highest VMID as a permanent high-water mark
(`app/proxmox_service.py`): it allocates above the larger of the cluster's
current highest VMID and the highest value it has stored before. One guest at
9000+ therefore moves every later portal VMID above it, and once the portal has
allocated above it, deleting the guest does not undo that. The backend refuses any
VMID outside its block, and `sync_template.sh`'s optional fifth argument
(`target_vmid`) accepts only `8500`-`8999`.

`--reap proxmox` lists only non-template VMs on `PVE_NODE` and
`PVE_REPLICA_NODE` in `8000`-`8999` that meet the criteria in "What a destroy
or a reap will delete". A VM whose config cannot be read, because it is gone
by then or its node does not answer, is reported and skipped; the others are
still reaped, and the exit code is 1. The
node-side destroy repeats the tag check before `qm stop` and again before
`qm destroy`, and refuses a template. It treats a VM as already gone only
when `qm config` says exactly that its config file does not exist,
`/etc/pve/nodes` is readable, and no node holds the VMID. Any other failure
to read the config (the cluster filesystem down, say) fails the destroy.

**A build past its expiry.** On Proxmox, nothing stops a build that outlives
`IMAGE_BUILD_TTL_MINUTES`; if no `--reap` ran meanwhile, it saves its image as
usual. If a reap destroyed its VM, another build may have been given the same
VMID, so the build checks the run's tag on the node, in the same remote command,
before each step that changes the VM after the clone: its settings, the start,
the guest key, the shutdown (or stop), the rename and
`qm template`. A VM that is gone or not this run's is left alone, and the
build fails (exit 1) with nothing saved or logged. Raise
`IMAGE_BUILD_TTL_MINUTES` for a build that takes longer than 4 hours.

**The VMID lock.** Each of those steps and each node-side destroy (a cleanup's
or a reap's, from any build host) runs under `flock` on
`/run/lock/image-build-<vmid>.lock` on the VM's node, so a reap cannot run
inside a build step. One waits up to 10 minutes for the other, then fails and
changes nothing. The lock files are empty; leave them in place. Builder
versions without this lock do not take part in it, so do not mix versions on
one cluster. A `qm` command an operator types does not take it either.

**When `qm template` or `qm destroy` hangs on the node.** The command that
holds the lock has no time limit: stopped halfway, either one can leave a VM
that is neither whole nor gone. A storage that does not answer is the usual
reason. What you see:

- the build whose command it is prints nothing more after `seal (KEEP_SSH=...)`
  when its save hangs; its cleanup prints `ERROR: the destroy did not finish
  within 900s and was killed` when its destroy hangs, and only the builder's
  side was killed: the command goes on at the node. A `--reap` just stops
  printing;
- any other step or destroy for that VMID fails after 10 minutes with
  `another build step or destroy held /run/lock/image-build-<vmid>.lock`.

Find the holder on the node the message names, then what it runs:

```
lslocks -o COMMAND,PID,PATH | grep image-build-<vmid>
ps -e -o pid,etime,stat,args --forest | grep -A 4 '^ *<pid> '
```

Then repair what it waits for (`pvesm status` and the kernel log name a
storage that hangs). The command finishes by itself, and the lock is free
again. Do not kill it, do not kill the `flock` above it (the command would go
on without the lock), and do not delete the lock file (the next step would lock
a new one and run at the same time). If the storage cannot be repaired without
a restart of the node, restart it; that clears the lock. Afterwards read
`qm config <vmid>`: remove a template by hand, as below; a VM that still
carries the build tags goes with `--reap proxmox` once it has expired; one
that shows a `lock:` line needs `qm unlock <vmid>` first.

**SSH to the nodes.** Every call gives up connecting after 10 seconds, and
ends when the node has not answered for 2 minutes. A long command that prints
nothing (a clone, a dump) is not cut.

The clone command itself writes the build tags. While a clone is still
running the new guest may not carry them yet (Proxmox holds it locked, as
`lock: clone`); a destroy that finds no tag refuses, so an interrupted clone
can need a hand cleanup and is never destroyed blindly.

**A template left by a failed save must be removed by hand.** If the build VM
became a template but the conversion call reported failure, setting its
`image=<name>` description failed (it then still carries the build tags), or
the copy to the replica failed, the build is not logged. The error message
names the VMID: delete it with `qm destroy <vmid> --purge` on the node, or
finish the save with the commands the error prints. A build with `PROOF` marks
such a template as failed instead, and prints the command that deletes it.

**Base-template contract.** The template named by `BASE_PROXMOX` must have:

- a user `builder` with passwordless `sudo`;
- OpenSSH server running;
- `qemu-guest-agent` running (the build waits up to 5 minutes for it);
- DHCP on its network interface;
- **no SSH key baked in.** The build writes a per-run key into
  `/home/builder/.ssh/authorized_keys` through the guest agent, and the seal
  empties that file.

For a Windows base, the user is `Administrator` and the guest agent must run.
OpenSSH Server must be installed, and the `sshd` service must be running and
set to start automatically by the time SSH answers. The backend only injects
the key, through the guest agent, into
`C:\ProgramData\ssh\administrators_authorized_keys`; it never installs or
starts `sshd`. `proxmox_base_windows.sh` builds such a base (below).

#### Building the Linux base: `proxmox_base_ubuntu.sh`

`scripts/image_build/proxmox_base_ubuntu.sh` builds a Linux base that meets
this contract, `base-ubuntu-<release>-<yyyymmdd>`, from the official Ubuntu
cloud image of that release: `--release 2404` (24.04, the default), `2204`
(22.04) or `2004` (20.04), for a lab whose packages exist only on an older
release (PHP 7.4 is in 20.04's archive and in no later one). It runs on the
build host, reads the same `config.env`
(`IMAGE_BUILD_CONFIG` overrides the path), and reaches `root@PVE_HOST` over
SSH as the builder does. It uses five keys: `PVE_HOST`, `PVE_NODE`,
`PVE_STORAGE` (the template's disk), `PVE_BUILD_BRIDGE` and `PVE_BUILD_VLAN`.

```
scripts/image_build/proxmox_base_ubuntu.sh [--release R] [--snippets STORE]   # dry run
scripts/image_build/proxmox_base_ubuntu.sh --apply [--release R] [--snippets STORE]
```

**It is a dry run by default.** Without `--apply` it runs only the read-only
checks and prints every command that would change the cluster, the user-data
and the in-guest finalize script. Options: `--release` (`2004`, `2204` or
`2404`, default `2404`), `--image-url` and `--sha256` (another pinned image,
below), `--image` (a file already on `PVE_NODE` to use instead; it must hash
to `--sha256` or the release's pin), `--snippets` (a
storage with the `snippets` content type, default `local`), `--vmid`,
`--date` (default today, UTC) and `--disk` (default `20G`; the backend does
not resize, so this is every image's disk size).

**The cloud image is pinned.** Each release has one pinned image: a URL in a
dated release directory (never `current/`, whose file changes under the same
name) and the SHA-256 Ubuntu publishes for it in that directory's
`SHA256SUMS`:

| `--release` | Pinned image | SHA-256 |
|---|---|---|
| `2004` | `https://cloud-images.ubuntu.com/releases/focal/release-20250624/ubuntu-20.04-server-cloudimg-amd64.img` (20.04's last) | `18f2977d77dfea1b74aee14533bd21c34f789139e949c57023b7364894b7e5e9` |
| `2204` | `https://cloud-images.ubuntu.com/releases/jammy/release-20261109/ubuntu-22.04-server-cloudimg-amd64.img` | `77d19e53656f87c95f1f6c6be59c789083b3f77fa08f9d88011ee04085c61f87` |
| `2404` | `https://cloud-images.ubuntu.com/releases/noble/release-20260911/ubuntu-24.04-server-cloudimg-amd64.img` (what `base-ubuntu-2404-20261113` was built from) | `612b2c0cc1bc413a6cb8c38fd611794caf0f2b436c50013d8b3794db12ad7354` |

On the node the image lives at
`/var/lib/vz/template/iso/<codename>-server-cloudimg-amd64-<serial>.img`;
with `--apply` the script fetches it there when it is absent (to a `.part`
file, moved into place only once its SHA-256 is the pinned one). **The check
fails closed:** a file on the node or a download whose SHA-256 is not the
pinned one stops the run before anything is created, so a rebuild cannot
silently start from different bytes. The packages the first boot installs
still come from the release's live archive (and are upgraded there), so a
rebuild pins the image, not every package.

**VMID.** The lowest `V` in `8000`-`8499` with both `V` and `V+500` free
anywhere in the cluster, so the replica can sit at `V+500`. `--vmid` is
accepted only in `8000`-`8499` and only when both IDs are free. The script
refuses a VMID in use, a name already taken (one base per day), and a
`PVE_NODE` with less than 16 GiB of available memory. It never touches an
existing guest.

**Build network.** The VM's `net0` is on `PVE_BUILD_BRIDGE` tagged
`PVE_BUILD_VLAN`, the builder's provisioning network (a dedicated VLAN,
never a student lab VLAN). It needs DHCP and internet
access there: the first boot upgrades the image and installs packages.

**What it does.** It writes a first-boot user-data snippet (no key, no
password) to the snippets storage, creates the VM, imports the cloud image as
its disk and boots it with a cloud-init drive pointing at the snippet.
cloud-init creates `builder`, installs `qemu-guest-agent` and
`openssh-server`, and enables the unit that owns port 22 on that release
(`ssh.socket` on 24.04; `ssh.service` on 20.04 and 22.04, where enabling
`ssh.socket` too makes the two conflict). The rest runs as root through the
guest agent: a netplan
file that gives DHCP to any `en*`/`eth*` interface, matched by name rather
than MAC (a clone has a new MAC), with cloud-init's own network config
disabled; no SSH host keys (a drop-in runs `ssh-keygen -A` when `ssh.service`
starts); every `authorized_keys` file deleted and every password locked;
`cloud-init clean --logs` and an empty `/etc/machine-id`. It then shuts the
VM down, **removes the cloud-init drive** (`ide2`, `cicustom`, `ipconfig0`;
a clone that kept it would replay its config), turns the VM into a template
and **deletes the snippet**. The template's description records the image
file name and its SHA-256.

**Failure.** `qm create` writes a construction marker into the VM's
description (`proxmox-base-build=<time>-<random>`, unique to the run), and
the marker stays there until the VM is a template. If the run fails, or is
interrupted with `INT`, `TERM` or `HUP`, after it began to create the VM, it
asks the node for that VMID and destroys the VM only when the node shows it
is not a template, carries the base's name and carries this run's marker,
checked again between `qm stop` and `qm destroy`. Any other guest at that
VMID is reported and left alone; the error names the VMID and the marker, so
a VM the run could not destroy (a lost connection, say) can be identified
and removed by hand. The snippet is deleted on every exit; if the node cannot
confirm it is gone, the run exits non-zero with an error naming its path. Its
name carries the run's `<time>-<random>` too, so two runs for one release and
date never write or delete the same file. A run stopped with `kill -9` leaves
its snippet and its VM; delete both by hand.

Before `qm template`, the run reads the VM's config back and stops if a
cloud-init drive or an unused volume is left, or if the config cannot be read.

**Rebuilding for a new point release.** Ubuntu publishes a new dated image
for each point release and between them for security updates. To move a
release to one, pick its `release-<serial>/` directory under
`https://cloud-images.ubuntu.com/releases/<codename>/`, take the image's
line from that directory's `SHA256SUMS`, and pass both:

```
scripts/image_build/proxmox_base_ubuntu.sh --release 2404 \
  --image-url https://cloud-images.ubuntu.com/releases/noble/release-<serial>/ubuntu-24.04-server-cloudimg-amd64.img \
  --sha256 <its SHA-256 from SHA256SUMS>
```

A URL without a dated serial directory, or naming `current` or `latest`, is
refused, as is `--image-url` without `--sha256`. When the new image should
be the default, change the release's `PIN_URL` and `PIN_SHA256` in the script
(and the table above) in the same commit.

20.04's standard support ended in May 2025; `release-20250624` is its last
image, and the 20.04 archive still installs packages, but neither gets
updates now.

Then run the script, dry run first, then with `--apply`. The new base gets
today's date in its name and the next free VMID pair. Prove it before any
build uses it: full-clone it to a test VMID in the block, boot it, check the
contract (guest agent reports an address, `builder` has passwordless `sudo`,
`sshd` runs, no `authorized_keys`, a new machine ID), and destroy the clone.
Copy it to the replica node with
`scripts/sync_template.sh <PVE_HOST> <vmid> <PVE_REPLICA_HOST> <PVE_REPLICA_STORAGE> <vmid+500>`.
Builds whose `BASE_PROXMOX` glob matches the new name use it from then on,
since the newest match wins. Delete the old base (both copies) by hand once
nothing needs it, as in "Deleting an old image".

#### Building the Rocky Linux base: `proxmox_base_rocky.sh`

`scripts/image_build/proxmox_base_rocky.sh` builds `base-rocky-9-<yyyymmdd>`,
a RHEL-family base meeting the same contract, from the official Rocky Linux 9
GenericCloud image. It runs on the same engine as `proxmox_base_ubuntu.sh`
(`proxmox_base_lib.sh`): the same options except `--release`, the same keys,
dry run, VMID rule, memory floor and marker-checked cleanup. Its image is
pinned the same way, fails closed the same way, and is fetched the same way
when absent:

| Pinned image | SHA-256 |
|---|---|
| `https://dl.rockylinux.org/pub/rocky/9.9/images/x86_64/Rocky-9-GenericCloud-Base-9.9-20261112.0.x86_64.qcow2` (what `base-rocky-9-20261121` was built from) | `4f88f4209de50813d8054ab97309e7169a580206a0c4ea04f375d36c4846d50e` (Rocky's `.CHECKSUM` for it) |

It is kept on the node under its own dated name in
`/var/lib/vz/template/iso`. The moving `Rocky-9-GenericCloud-Base.latest`
name is refused as an `--image-url`; another image is
`--image-url .../Rocky-9-GenericCloud-Base-9.<minor>-<yyyymmdd>.<n>.x86_64.qcow2 --sha256 <hash from its .CHECKSUM>`.
When Rocky 9.10 ships, Rocky moves the `9.9/` directory to
`https://dl.rockylinux.org/vault/rocky/9.9/`: pass the vault URL with the
same hash.

What differs from the Ubuntu base:

- **CPU type.** RHEL 9 is built for x86-64-v2. On `qm create`'s default CPU
  (`kvm64`) its glibc stops init ("Fatal glibc error: CPU does not support
  x86-64-v2") and the kernel panics, so no agent ever answers. The template
  is created with `--cpu x86-64-v2-AES`; clones, and every image built on
  it, inherit the type.
- **guest-exec.** Rocky's `qemu-guest-agent` allows only a list of RPCs
  (`FILTER_RPC_ARGS` in `/etc/sysconfig/qemu-ga`) that leaves `guest-exec`
  out, and the builder injects its key, and this script runs its finalize,
  through `guest-exec`. The first boot adds a second environment file
  (`/etc/qemu-ga/image-build.env`, `FILTER_RPC_ARGS=--block-rpcs=`) through a
  drop-in, so every RPC is allowed, as on Ubuntu, and makes the agent's
  SELinux domain `virt_qemu_ga_t` permissive (`semanage permissive`), so what
  it runs is not denied. SELinux stays enforcing for everything else.
- **SSH.** `sshd.service` is enabled; `sshd-keygen@` units make the host keys
  when it starts. `/home/builder/.ssh` exists, empty, mode 700 and labelled
  `ssh_home_t`, so the key the builder writes there inherits a label sshd may
  read.
- **Network.** One NetworkManager profile (`image-build-dhcp`) matches
  `en*` and `eth*` by name with `multi-connect=3`, so it brings up DHCP
  (client ID from the MAC) on every interface at once; cloud-init's own
  profile is removed.
- **cloud-init** runs on the base's first boot only: the finalize cleans it
  and writes `/etc/cloud/cloud-init.disabled`, since a clone has no
  datasource.

Prove and replicate it as for the Ubuntu base. `seal_linux.sh` handles it:
see "Host SSH".

#### Building the Windows base: `proxmox_base_windows.sh`

`scripts/image_build/proxmox_base_windows.sh` builds `base-<os>-<yyyymmdd>`:
Windows Server 2022, 2019 or 2016 Standard Evaluation (Desktop Experience),
installed unattended from the evaluation ISO onto a 40 G virtio-scsi `scsi0`
(so Windows recipes set `DISK_GB=40`). It runs where `proxmox_base_ubuntu.sh`
runs, reads the same five `PVE_` keys, and is a dry run unless given
`--apply`. The guest-side files are in `scripts/image_build/windows_base/`.

```
scripts/image_build/proxmox_base_windows.sh [--os ws2022|ws2019|ws2016] [--iso VOLID] [--virtio-iso VOLID]   # dry run
scripts/image_build/proxmox_base_windows.sh --apply [--os OS] [--vmid N] [--skip-updates]
```

Options: `--os` (default `ws2022`), `--iso` (default
`local:iso/Windows_Server_<year>_EVAL.iso` for the `--os` release),
`--virtio-iso` (default `local:iso/virtio-win-0.1.302.iso`; pass both when
the ISOs sit on another storage), `--iso-store` (a storage with the `iso`
content type for the run's own answer-file ISO, default `local`), `--vmid`,
`--date`, `--disk` (default `40G`) and `--skip-updates`. VMID choice, the
16 GiB memory floor, the construction marker, the per-run name of the answer
ISO, the last config read (here for CD drives) and the cleanup on failure
work as for the Linux base. The answer ISO holds the install password, so
delete one left by a run stopped with `kill -9`
(`base-<os>-<date>-<time>-<random>-answer.iso`).

**`--os`.** The release selects four things, and nothing else changes:

| `--os` | image installed from the ISO | virtio-win drivers | Proxmox `ostype` | OpenSSH Server |
|---|---|---|---|---|
| `ws2022` | `Windows Server 2022 SERVERSTANDARD` | `2k22` | `win11` | `OpenSSH.Server` capability |
| `ws2019` | `Windows Server 2019 SERVERSTANDARD` | `2k19` | `win10` | `OpenSSH.Server` capability |
| `ws2016` | `Windows Server 2016 SERVERSTANDARD` | `2k16` | `win10` | pinned Win32-OpenSSH MSI |

The image name is the evaluation ISO's `install.wim` name for Standard with
Desktop Experience; each of the three evaluation ISOs holds Standard and
Datacenter, Core and Desktop Experience. `--os ws2022` prints and does
exactly what the script did before `--os` existed, except for the names of
the run's own files (a test holds its dry run to a recorded copy).

Windows Server 2016 differs in three ways that matter here, and the base
closes each:

- **No OpenSSH capability.** `prepare.ps1` runs `install-openssh.ps1`
  instead, which downloads one pinned Win32-OpenSSH release
  (`OpenSSH-Win64-v10.0.0.0.msi` from the `10.0.0.0p2-Preview` release on
  GitHub) over the build network, installs it only if its SHA-256 equals the
  pin, and otherwise stops the build with no installer left behind. The MSI
  installs to `C:\Program Files\OpenSSH`; the rest of `prepare.ps1`
  configures it exactly as it configures the capability (it finds `sshd.exe`
  from the service). To move the pin, change the URL and the hash together;
  `IMAGE_BUILD_NETWORK_TESTS=1 python -m pytest tests/test_image_build_powershell.py`
  checks the pin against the published file.
- **TLS 1.2 is not a .NET default.** Windows PowerShell 5.1 on Server 2016
  offers SSL 3 and TLS 1.0 only, which GitHub and most download sites refuse.
  `prepare.ps1` sets `SchUseStrongCrypto` and `SystemDefaultTlsVersions` for
  .NET 4 (64- and 32-bit), and fails unless a new PowerShell then offers
  TLS 1.2. Where a new PowerShell already offers it, it changes nothing.
- **No `tar.exe`.** The core's payload extract uses `tar.exe` where Windows
  has it and otherwise `expand_payload.ps1` (see "Windows recipes").

**What it does.** It writes a per-run ISO holding `autounattend.xml` (with a
random install password) and the guest scripts, creates the VM (SeaBIOS,
`virtio-scsi-single`, the RTC in UTC because Windows runs in UTC, the
installation, virtio-win and answer ISOs as CD drives) and boots it. Setup
loads the virtio-scsi and NetKVM drivers from the virtio-win ISO, installs,
and logs on once automatically; that logon installs the virtio drivers and
the QEMU guest agent. Everything else runs as SYSTEM through the agent, each
long step as a scheduled task (`windows_base/step.ps1`) so the agent's
command timeout does not apply:

1. `prepare.ps1`: turns TLS 1.2 on for .NET where it is off, installs
   OpenSSH Server (`Add-WindowsCapability`, which needs internet, or on
   Server 2016 the pinned MSI), turns password login off, leaves the default
   shell as `cmd.exe` (the core's Windows commands expect it), opens `tcp/22`
   on every firewall profile, and proves that `sshd` writes new host keys
   when they are missing.
2. `windows_update.ps1`, in rounds until no update is left, rebooting when
   one asks (`--skip-updates` skips this; the description then says so).
   After every reboot the script waits for the guest to settle: Windows
   servicing restarts it once more on its own about 40 s after a
   cumulative-update reboot, and a step started before that would be killed.
   A step that a reboot kills anyway is detected (the boot identity changed)
   and run again.
3. `cleanup.ps1`: DISM component cleanup with `/ResetBase`, the update cache
   emptied, a retrim attempted (Windows answers "Not Supported" on this
   disk; the step goes on). Then reboots until none is pending.
4. `finalize.ps1`: no reboot pending and a licence rearm left (sysprep needs
   both); every app installed for a user but not provisioned removed (the
   cumulative update installs Microsoft Edge that way, and sysprep then fails
   with `0x80073CF2`); `sshd` stopped and **disabled**, host keys and
   authorized keys deleted; `SetupComplete.cmd` and `randomize-admin.ps1`
   installed; the sysprep answer file written, with **no password in it**;
   setup's copies of the install answer file deleted; automatic logon off;
   event logs cleared.
5. `ipconfig /release`, then `sysprep /generalize /oobe /shutdown /mode:vm`.
   Without the release every clone boots with the template's cached DHCP
   lease: the DHCP server (dnsmasq, not authoritative) ignores a request for an
   address leased to another MAC, and Windows keeps an unexpired lease when
   the gateway answers, so all clones on one VLAN shared one address. A
   sysprep that ends without shutting the VM down fails the run with
   `setuperr.log`. The script then removes the CD drives, sets 2 cores and
   4096 MB (the Windows recipe's values), makes it a template and deletes the
   answer-file ISO.

**Why `sshd` is disabled in the template.** A clone's first boot runs
Windows setup's specialize pass, reboots once, then runs OOBE unattended.
If `sshd` answered before that reboot, the core could start the setup script
and have it cut by setup's own reboot, and an exit 255 followed by a new boot
ID reads as a setup that rebooted on purpose. `SetupComplete.cmd` runs once,
as SYSTEM, after that reboot and after OOBE: it enables and starts `sshd`
(which writes the clone's own host keys), deletes the sysprep answer file,
`randomize-admin.ps1` and itself. So the first SSH answer comes from a clone
that has finished setup.

**Administrator password.** No answer file holds one. In the specialize
pass the answer file runs `C:\Windows\Setup\Scripts\randomize-admin.ps1` as
SYSTEM, which gives that clone's Administrator a 32-character password from
the cryptographic RNG, held in a `SecureString` and never output. Every
clone therefore has its own unrecorded password; the builder logs in with a
key, and the seal sets yet another.

**Licence.** Evaluation edition. The base is activated (180 days) before
sysprep, which resets that: a fresh clone starts in a 10-day initial grace
period (`slmgr /dlv`). On the updated `ws2022` base of 2026-11-14,
`slmgr /ato` on a clone returned `0x80041008`, so online activation of that
lineage is not proven. On the un-updated `ws2016` base, `slmgr /ato` on a
fresh clone activates it for 180 days, provided the activation host
resolves: run straight after first boot it failed with `0x80072EE7` (name
not resolved), so a recipe that activates should first wait until
`activation-v2.sls.microsoft.com` resolves and retry `/ato` a few times on
`0x80072EE7`, `0x80072EFD`, `0x80072EE2` or `0x8007232B`. Built images are
not sysprepped and keep their build VM's licence state; check `slmgr /dlv`
on a built image before relying on it for a term.

Prove it as for the Linux base: full-clone it to a test VMID, boot it on
the build VLAN, inject a key as the backend does, log in as `Administrator`
over SSH through `root@PVE_HOST`, read `LastBootUpTime`, destroy the clone;
then copy it to the replica node with `sync_template.sh`.

### AWS

The build runs one instance from the newest available AMI matching `BASE_AWS`,
in `AWS_BUILD_SUBNET_ID`, with a public IPv4 address, IMDSv2 required, and a
`DISK_GB` (or `AWS_DISK_GB`) gp3 root volume. Every EBS volume of the build
instance is deleted on termination: the root, and any other volume the base AMI
maps, whatever the AMI says. The image keeps those other volumes with the base
AMI's own setting. The
builder never looks for volumes to delete. The key goes in as
user data: on Linux, cloud-init creates `builder` with passwordless sudo and the
key; on Windows, EC2Launch runs a script that installs OpenSSH Server, writes
`administrators_authorized_keys`, starts `sshd` and opens `tcp/22`. After the
seal the instance is stopped. The image is made with `create-image --no-reboot`
from the stopped instance, which does not boot again, and is waited on until it is
`available`. The builder's AWS identity needs `ec2:StopInstances` for this; a build
asks AWS about it right after the launch, before any setup.

**A Linux build VM ends by itself** `IMAGE_BUILD_MAX_RUN_MINUTES` after its start
(see "How long a build VM can live"). A timer in the VM, `image-build-max-run`,
checks every minute and shuts the VM down at its deadline; the instance is
launched so that a shutdown terminates it. Nothing is uploaded before the timer
is armed: otherwise the build stops. The deadline is part of the launch data, so
a reboot does not move it. Neither does a step of the VM's clock: once in every
boot the timer asks the metadata service for the time, and then counts the uptime.
A setup that blocks the metadata service and then reboots leaves the timer without
effect from that reboot on.

The seal removes the timer, and fails if any of it is left. The VM does not boot
again before its disk is copied, which would run the launch data once more and put
the timer back, so no image has it. In a VM made from an image that was made by
hand, of a build VM that was kept, the timer does nothing: it belongs to the
instance it was armed on.

**A Windows build VM has no such timer.** The build and `--check` say so. If its
builder is killed, it runs until `--reap aws`.

The instance and its volumes carry the two build tags. The AMI and its
snapshots carry `image-build-recipe` and `image-build-commit`.
`--reap aws` scans `AWS_BUILD_REGION` only. `templates.yaml` gets
`aws: {image_id, instance_type, disk_gb}`.

### GCP

The build runs one instance, named after the run ID, from the newest
non-deprecated image in the `BASE_GCP` family. It has an external IP, no
service account and no scopes. On Linux the key goes in as `ssh-keys` metadata
for `builder`, with OS Login and project-wide keys turned off for the instance.
Every build VM, Linux or Windows, has a maximum run duration of
`IMAGE_BUILD_MAX_RUN_MINUTES` with the termination action `DELETE`: Compute Engine
deletes it then, with its boot disk (see "How long a build VM can live").
On Windows a startup script installs OpenSSH Server, writes the key, enables
the built-in `Administrator` with a random password generated in the guest,
starts `sshd` and opens `tcp/22`. The instance is stopped, then the image is
made from its boot disk and joins the `GCP_IMAGE_FAMILY` family. The build
labels are on the instance; the image carries `image-build-recipe` and
`image-build-commit` labels.

**`--reap gcp` scans all zones of the project**, not only `GCP_BUILD_ZONE`. See
"What a destroy or a reap will delete" for the criteria. IDs are printed as
`<zone>/<instance>`.
`templates.yaml` gets `gcp: {image, machine_type, disk_gb}`. The boot disk is
`GCP_DISK_GB` when set, else `DISK_GB`.

### Azure

**Tested against a fake `az`, and run live once** (2026-11-15, `eastus`,
`az` 2.92.0): Linux builds, the reboot protocol, a failed verify, a killed
build plus `--reap`, and a build from a specialized gallery base all passed
with the fixes that run found (below). No Windows image has been produced on
Azure yet; see "Open questions" below before relying on one.

Each build gets its own resource group, named after the run ID
(`ib-<yyyymmddhhmm>-<16 hex>`), in `AZ_BUILD_LOCATION` and tagged
`image-build`, `image-build-expires`, `image-build-owner` and
`image-build-creating`; the last two hold the same 128-bit nonce made for
the run.

**There is no create-only primitive for a resource group.** `az group
create` is a create-or-update, and Azure ignores `If-None-Match: *` (and
`If-Match`) on a resource-group PUT: a PUT on an existing group answers
`200` and replaces all its tags (seen live; a resource group has no etag).
So the backend:

1. Reads the group first, fail-closed: only `az` exit 3 with exactly
   `ResourceGroupNotFound` lets the build go on. A group that exists is
   refused and left unchanged; any other error stops the build.
2. Sends `az rest --method put` on the group's URI with `--debug` (and still
   `If-None-Match: *`, in case Azure ever honours it), reads the HTTP status
   from the debug log (kept in the run's temp directory and deleted at once:
   it holds a prefix of the access token), and owns the group only on
   `201 Created`. The status counts only if it is the one `Response status:`
   line that follows a `Request URL:` line naming exactly this group's URI
   with method `PUT`; a status from any other request (a token fetch, say)
   is ignored, and none or more than one such line reads as unknown.

**The residual race** is a group created under the same name between the
read and the PUT, a second or two. The name carries 64 random bits and is
not published before the PUT, so that takes a 2⁻⁶⁴ coincidence, or someone
who can read the build host and already holds `resourceGroups/write` in the
subscription (and could retag anything anyway). If it happens, that group's
tags are replaced by the creation token, the PUT answers `200`, and the
build stops: the group is never owned, deleted or reaped; its other tags
are lost, its resources untouched.

**The PUT is non-reapable by construction.** Its only tag is the creation
token `image-build-creating=<nonce>`: no `image-build`, no expiry, no owner
tag, so nothing it leaves behind can ever be listed or deleted by `--reap`,
whatever Azure or `az` did. No outcome needs a second, compensating write to
be safe.

**The creation token proves continuity.** A `201` proves the group was
created, not that it is still the same group a moment later: Azure group IDs
are names, so a group deleted and recreated under the same name before the
tag Merge would receive the Merge, owner nonce included. Only this run's PUT
ever writes the token, and the Merge leaves it in place, so ownership, the
cleanup and the reap all require `image-build-creating == image-build-owner
== nonce`. A replacement that received only the Merge lacks the token and is
never owned, deleted or reaped.

| PUT answer | Result |
|---|---|
| `201` | Created by this run. Only now does the build merge on `image-build`, `image-build-expires` and `image-build-owner` (`az tag update --operation Merge`), read all four tags back, and, if they are exactly this run's with the creation token intact, own the group (deleted at the end). If the tag write fails or the read-back does not show this run's four tags, **nothing is deleted**: a parsed `201` is history (the group could have been replaced since, or the status misread), so the build stops and names the group with the `az group delete` command for a hand cleanup. An empty resource group costs nothing; a group without both nonces is invisible to `--reap`. |
| `200` | The race above: an existing group's tags were replaced with `image-build-creating`. Nothing owned, written again or deleted; the build stops and names the group; check it by hand. |
| `412` | Not seen live (Azure ignores the header); kept as a defence. The group exists; nothing was changed; the build stops. |
| Another error, or no readable status | Nothing owned, written again or deleted; the build stops and names the group. A group Azure created while `az` reported an error is empty and carries only `image-build-creating`; delete it by hand. |

Every tag read uses a list-of-lists query (`--query '[[a, b]]'`): with
`-o tsv`, `az` prints a flat list `[a, b]` one value per line, and a list of
lists as one tab-separated row. A missing tag prints `None`, which the
backend reads as empty.

The VM (same name) is created in it from `BASE_AZURE`, size `AZURE_VM_SIZE`,
OS disk `AZURE_DISK_GB` or `DISK_GB`, security type `Standard`, with its NIC
in `AZ_BUILD_SUBNET_ID`, **no NIC-level NSG** (`--nsg ""`; `az vm create`
would otherwise open `tcp/22` to the internet) and a Standard static public
IP in the same group. Every `az` call names `--subscription`, except the
group PUT, whose URI names it. A static public IP is kept across
`az vm restart`.

- **Linux:** Azure creates the admin user `builder` with the run's public key
  (`--ssh-key-values`, a file) and passwordless sudo.
- **Windows:** Azure injects no SSH key into Windows. The admin user `builder`
  gets a random password generated on the build host, written to the run's
  temp directory (mode 600) and passed as `--admin-password @<file>`, so it
  is never on a command line, printed, logged or kept (the temp directory is
  deleted on exit). Azure gives that name to the built-in Administrator
  (RID 500): there is no separate `builder` account, and no account called
  `Administrator`. Then `az vm run-command invoke --command-id
  RunPowerShellScript` runs the GCP backend's OpenSSH script: it installs
  OpenSSH Server, writes the key to `administrators_authorized_keys`, finds
  the RID-500 account by its SID, renames it back to `Administrator` (the
  seal and the payloads use that name) and gives it a fresh random password
  generated in the guest and never output, starts `sshd` and opens
  `tcp/22`. The build logs in as `Administrator`. Azure Windows images
  therefore contain no `builder` account.
- **run-command reports success even when the script failed**, so each
  script prints `image-build-ssh-ready` as its last step and the build fails
  without it.
- **A specialized gallery base** (an image this backend built, with
  `KEEP_SSH=yes`) is created with `--specialized`. `az` 2.92 still demands
  a credential then (an SSH key, or a password on Windows) and leaves it out
  of the VM, so the build passes the run's key or generated password anyway,
  and run-command writes the key: `RunShellScript` into `builder`'s
  `authorized_keys` on Linux, the same OpenSSH script on Windows. Such a
  base must have been built with `KEEP_SSH=yes`, or `sshd` is off.

A setup that exits 100 is rebooted with `az vm restart`. **Save:** the
backend refuses an existing version of the same name (it never overwrites),
checks the image definition `IMAGE_PREFIX` in the gallery (it must be
`Specialized`, of the recipe's OS type and the base's Hyper-V generation) or
creates it (`--publisher image-build --offer <IMAGE_PREFIX> --sku
<IMAGE_PREFIX> --features SecurityType=Standard`: without it `az` 2.92
marks a V2 definition `TrustedLaunchSupported`), **deallocates the VM**, then publishes a **specialized**
image version from it (`az sig image-version create --virtual-machine`): no
generalize, no sysprep, as on AWS and Proxmox. The version is
`<yyyy>.<mmdd>.<hhmm>` of the build timestamp as integers (a build at
`202611140905` is `2026.1114.905`), because a gallery version must be three
integers; two builds of one prefix in the same minute collide, and the
second is refused. It carries `image-build-recipe` and `image-build-commit`
tags. `IMAGE_ID` is the version's resource ID. A version whose create failed
or did not reach `Succeeded` is left in place and not logged, and the error
prints the `az sig image-version delete` command for it. The two existence
reads before the save fail closed: a version or definition counts as absent
only when `az` exits 3 with exactly `ResourceNotFound` (the only code `az`
2.92 returns for a missing gallery, definition or version); any other error,
and a successful answer that is empty or malformed (a version ID that is
not this version's, a definition without a valid OS type, state and
generation), stops the build before the VM is deallocated. Publishing a
version takes about 8 to 10 minutes of a 12-minute Linux build.

**What a sealed Azure image keeps.**

- **The Azure VM agent** (`walinuxagent` on Linux, the guest agent on
  Windows) stays installed and running. Anyone with
  `Microsoft.Compute/virtualMachines/runCommand/action` on a VM made from
  the image runs code in it as root or SYSTEM. This is the same class as
  the SSM agent on AWS and the guest agent on GCP: decide whether the
  portal's Azure identity ever holds that right on lab VMs.
- **The build VM's hostname.** A specialized image is never re-provisioned,
  so every clone keeps it (`ib-<yyyymmddhhmm>-<16 hex>` on Linux, the
  15-character `ib-<ddhhmm>-<4 hex>` computer name on Windows).

`--reap azure` lists the subscription's resource groups that carry an
`image-build` tag. IDs are group names. `templates.yaml` gets
`azure: {image, vm_size, disk_gb}`.

**One-time setup** (by an operator, once per subscription). What the builder
does and does not touch:

- It creates the per-build resource group, and in it the VM, NIC, public IP
  and OS disk. A destroy or a reap deletes that group and everything in it,
  nothing else.
- In the gallery you name it creates an image definition (when missing) and
  one image version per build. It never deletes either; see "Deleting an old
  image".
- It reads a gallery image-version `BASE_AZURE` before the build starts, so a
  wrong base or no access to it fails early.
- It never creates the gallery, its resource group, the network or the role
  assignments below, and it does not check the gallery or the access to write
  to it before the save step. A missing gallery, or no access to write to it,
  fails after setup, verify and seal have run (the build VM is still
  destroyed).

1. A resource group for the gallery, and an Azure Compute Gallery in it, both
   in `AZ_BUILD_LOCATION`: `az group create`, then `az sig create
   --resource-group <AZ_GALLERY_RG> --gallery-name <AZ_GALLERY>`.
2. A build VNet and subnet in `AZ_BUILD_LOCATION`, separate from any lab
   network, with an NSG on the subnet whose only inbound allow beyond the
   defaults is `tcp/22` from the build host's public address. The subnet
   needs outbound internet (setup installs packages).
3. The build identity's RBAC: **Contributor on `AZ_GALLERY_RG`** (definitions
   and versions); on the subscription, the right to create resource groups
   and to manage what is in them (Contributor on the subscription is the
   simple form; a custom role with `Microsoft.Resources/subscriptions/
   resourceGroups/write|read|delete` plus compute and network write on
   `ib-*` groups is tighter). Do **not** add an Azure Policy that requires the
   `image-build` tag when a group is created: the builder's first request
   creates the group with only the creation token `image-build-creating`, and
   adds `image-build` and the other tags after Azure confirms the group is new
   (see "There is no create-only primitive"), so such a policy fails every
   build at creation; and **`Microsoft.
   Network/virtualNetworks/subnets/join/action`** on the build subnet
   (Network Contributor on the subnet, or a custom role with that action).
4. `az login` (or a service principal) on the build host, and the
   subscription ID in `config.env`.
5. **vCPU quota.** Each build creates one VM of `AZURE_VM_SIZE` in
   `AZ_BUILD_LOCATION`. The builder does not read quota; when the
   subscription's regional or VM-family vCPU quota there cannot hold the size,
   Azure refuses the create and the build fails at start. Check it with `az
   vm list-usage --subscription <AZ_SUBSCRIPTION_ID> --location <AZ_BUILD_LOCATION>` and request an increase
   first.

**What the live run proved** (2026-11-15): `latest` resolves and the base's
Hyper-V generation reads correctly; `az` accepts `--security-type Standard`,
`--nsg ""` and `@file` values; the Linux `builder` has passwordless sudo;
the subnet NSG alone admits SSH to the Standard public IP; run-command
installs OpenSSH and its output carries the marker in `value[].message`; a
deallocated VM publishes as a specialized version through
`--virtual-machine`, and a VM from it boots with SSH and the same
`builder`; `az vm restart` gives a new boot ID; a missing group answers exit
3 `ResourceGroupNotFound`, a missing gallery item exit 3 `ResourceNotFound`,
an unknown subscription or an authorization failure exit 1 (fail closed);
`az rest --debug` logs `Request URL:`, `Request method: 'PUT'` and
`Response status:` as the backend parses them; `az tag update --operation
Merge` works; `az group list --tag image-build` filters on the key alone.

**Open questions:**

- a Windows image built and booted end to end on Azure (the live Windows
  builds reached verify; none was kept), including what a clone's
  Administrator password and hostname are;
- the fixes found by the live run (see above), re-checked live;
- marketplace images that need plan terms accepted: not handled;
- Trusted Launch: VMs are created `Standard` and definitions with
  `SecurityType=Standard`; a subscription that forbids Standard VMs would
  need both changed.

## Dry run and reaping

**Always run `--dry-run` first.** It prints every command that would reach a VM
or a cloud as a `DRY-RUN:` line on stderr and runs none of them. Reads print
their command and return a placeholder, so IDs in a dry run are placeholders.
It still validates the recipe, the config and the repo state, and names the
image.

```
scripts/image_build/build_image.sh --dry-run path/to/recipe.env aws
scripts/image_build/build_image.sh path/to/recipe.env aws
```

**`--reap <backend>`** removes build VMs that a killed build left behind
(`kill -9`, a lost laptop, a power cut). It lists the backend's leftovers:
expired build VMs that meet the criteria in "What a destroy or a reap will
delete". For each one the backend re-checks the tag, then
destroys it. It prints `destroyed <id>` for each, and exits 1 if any could not
be destroyed or the list was not complete. With `--dry-run`, `--reap` still
runs the read-only queries for real, because the plan needs the real list, and
prints `would destroy <id>` and the destroy commands instead of running them.
Run `--reap <backend> --dry-run` first, as for a build. `--reap` takes no
recipe and no `--allow-dirty`.

A VM stays safe from `--reap` until its expiry (default 4 hours after the
build started), so do not reap a build you are still running.

### How long a build VM can live

A build destroys its VM on every exit. Two limits, both counted from the start,
are there for a VM whose builder could not, or that was kept with
`--keep-on-failure`:

| Setting | Default | After that |
|---|---|---|
| `IMAGE_BUILD_TTL_MINUTES` | 240 | The VM has expired. `--reap` deletes it, but only when somebody runs it: nothing does that by itself. |
| `IMAGE_BUILD_MAX_RUN_MINUTES` | 315 | The VM ends by itself and is deleted with its disks, whether or not there is a builder. Only on AWS (Linux) and GCP; elsewhere the setting has no effect. |

`IMAGE_BUILD_TTL_MINUTES` is also the time a build has for everything before its
save. The default of `IMAGE_BUILD_MAX_RUN_MINUTES` is that time, plus 60 minutes
for the save, plus the 15 minutes that the destroy of the VM may take
(`IMAGE_BUILD_DESTROY_TIMEOUT_SECONDS`), so it grows with both
settings. A build and `--check` refuse a value below the first two together
(exit 2), because the VM could then end before its image is saved. A build that is
still running at the limit loses its VM and fails: for one that takes longer than
4 hours before the save, raise `IMAGE_BUILD_TTL_MINUTES`.

**What only `--reap` cleans up.** In these cases a VM stays, and on a cloud costs
money, until you run `--reap <backend>` after its expiry. Do that whenever a builder
was killed or lost its machine:

- **AWS, Linux:** the builder was killed before the timer was armed, and the VM's
  first boot never got to arm it; or the builder was killed after the seal removed
  the timer. Once the save has stopped the VM, only its disk costs money.
- **AWS, Windows:** the builder was killed at any time.
- **GCP:** the builder was killed between the stop of the VM and its delete. A
  stopped VM has no run limit any more, and its disk still costs money.
- **Azure and Proxmox:** the builder was killed at any time.

`--reap aws` goes by the instance's tags and needs no timer in it. `--reap gcp`
lists stopped VMs too, and deletes the boot disk with the VM.

## Deleting an old image

The builder never deletes images. Keep one previous image per machine (one
recipe on one backend), and delete the older ones by hand once
`templates.yaml` no longer points at them. Check the ID before you run
anything; deletion is not reversible.

**Proxmox.** A build makes two templates. Destroy both:

```
ssh root@<PVE_HOST> qm destroy <vmid> --purge
ssh root@<PVE_REPLICA_HOST> qm destroy <vmid+500> --purge
```

The image ID the build printed is `<node>:<vmid>,<replica node>:<vmid+500>`.
Templates named `ib-...` are images that did not pass their proof, or whose
build is still running; `qm config <vmid>` shows `image-failed=<image-name>` or
`image-candidate=<image-name>`. Delete a candidate only when no build is
running.

**AWS.** List the snapshots first, then deregister the AMI and delete each
snapshot:

```
aws ec2 describe-images --region <region> --image-ids <ami-id> \
  --query 'Images[0].BlockDeviceMappings[].Ebs.SnapshotId' --output text
aws ec2 deregister-image --region <region> --image-id <ami-id>
aws ec2 delete-snapshot --region <region> --snapshot-id <snap-id>
```

**GCP.**

```
gcloud compute images delete <image-name> --project <project>
```

**Azure.** The image ID the build printed is the version's resource ID:

```
az sig image-version delete --ids <image-version-id>
```

The image definition stays; delete it with `az sig image-definition delete`
once it holds no version.
