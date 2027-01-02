# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- `build_image.sh --catalog-dir DIR` writes a pending version 2 catalog image
  entry after saving an image. It preserves results from other backends and
  leaves promotion to the portal CLI. The version 1 snippet is unchanged.
- An image builder, `scripts/image_build/build_image.sh`. It builds a VM image
  from a recipe on Proxmox, AWS or GCP: it starts a build VM from the
  backend's base, uploads the recipe's payload, runs setup and verify, seals
  the VM, saves the image, destroys the build VM and prints the
  `templates.yaml` lines. `--dry-run` prints the commands a build would run
  without running them (with `--reap` it still runs the read-only queries
  and prints the deletes); `--reap <backend>` removes expired build VMs a
  killed build left behind.
  Build resources are tagged `image-build` and `image-build-expires`. Operator values go in the
  untracked `scripts/image_build/config.env`, created from
  `config.env.example`. See `scripts/image_build/README.md`.
  - A setup script that needs a reboot exits 100; the builder reboots the VM
    itself and runs the next step only once the VM's boot ID has changed. An
    SSH session that drops during setup passes only if the boot ID changed.
    `IMAGE_BUILD_SSH_WAIT_SECONDS` (default 900) bounds every wait for SSH.
  - The recipe and `config.env` are sourced in a subshell. Only the recipe
    keys, and only the backend's own config keys (`PVE_`, `AWS_`, `GCP_`),
    are taken from them, so neither can switch off `--dry-run` or change the
    builder's state. A `config.env` that sets a recipe key is refused.
  - `BUILD-LOG.tsv` does not count as a change in the recipe repo's dirty
    check, so one recipe can be built on several backends before the log is
    committed.
  - Exit 2 only means the input was refused before the build began; any
    later failure exits 1.
  - The Linux seal disables and masks both `ssh.service` and `ssh.socket`
    (Ubuntu 22.10+ starts sshd from the socket) and writes
    `/etc/ssh/sshd_not_to_be_run`. It always locks `builder`'s password, and
    its host-key drop-in runs `ssh-keygen -A` before `sshd -t`.
  - On AWS, if `run-instances` fails or is interrupted before the instance ID
    is recorded, the cleanup finds the instance by this run's `image-build`
    tag and terminates it.
  - `scripts/image_build/proxmox_base_ubuntu.sh` builds the Proxmox Linux
    base, `base-ubuntu-<release>-<yyyymmdd>`, from the official Ubuntu cloud
    image of the release picked by `--release` (`2404`, the default, `2204` or
    `2004`), to the README's base-template contract: `builder` with
    passwordless sudo and no key, guest agent and OpenSSH installed, DHCP
    matched by interface name, no host keys, empty machine ID. It is a dry run
    unless given `--apply`, reads `PVE_HOST`, `PVE_NODE`, `PVE_STORAGE`,
    `PVE_BUILD_BRIDGE` and `PVE_BUILD_VLAN` from `config.env`, and builds at
    the lowest free VMID pair in 8000-8499 (+500) on the build network. It
    removes the cloud-init drive before templating and deletes its first-boot
    user-data snippet on every exit, failing loudly if it cannot. A failed or
    interrupted run destroys its half-made VM only when the VM carries the
    run's construction marker. The README explains how to rebuild the base for
    a new point release.
  - `scripts/image_build/proxmox_base_rocky.sh` builds a Rocky Linux 9 base,
    `base-rocky-9-<yyyymmdd>`, to the same contract on the shared engine
    `proxmox_base_lib.sh`. The template is created with the `x86-64-v2-AES`
    CPU type (RHEL 9 does not boot on the default `kvm64`), the guest agent's
    RPC filter is opened so `guest-exec` works, and DHCP comes from one
    NetworkManager profile matched by interface name.
  - The Linux base cloud images are pinned: each release has one dated URL
    and its SHA-256, kept on the node under a dated file name and fetched only
    when absent. A file or download that does not hash to the pin stops the run
    before anything is created. `--image-url` needs `--sha256` and a dated URL;
    moving names (`current`, `latest`) are refused.
  - `seal_linux.sh` also turns host SSH off on the RHEL family
    (`sshd.service` and `sshd.socket`) and stops, before changing anything,
    on an image with no OpenSSH unit.
  - On Proxmox, a build stops before cloning unless the recipe's `DISK_GB`
    equals the base template's disk size; the backend does not resize.
  - `scripts/image_build/proxmox_base_windows.sh` builds the Proxmox Windows
    base, `base-ws2022-<yyyymmdd>`, unattended from the Windows Server 2022
    evaluation ISO and virtio-win, with the same dry-run, marker and cleanup
    contract. Each clone gets its own random Administrator password in
    specialize; no answer file keeps a password; `sshd` starts only after a
    clone's first-boot setup.
  - The Windows seal deletes the cached DHCP lease, so Proxmox clones of a
    built Windows image request their own address.
- An Azure backend, `backends/azure.sh` (`build_image.sh <recipe> azure`),
  run live once (2026-11-15, Linux; no Windows image produced yet). Each
  build gets its own resource group. Azure has no create-only call for a
  group (it ignores `If-None-Match` on the PUT), so a fail-closed read
  refuses an existing group first; the PUT carries only a creation token (a
  random 128-bit nonce) that no reap matches, and the group is owned only on
  `201 Created`: only then is it tagged with the run ID, its expiry and the
  same nonce as its owner, and all four are read back before the build goes
  on. The cleanup and the reap delete only a group whose creation token and
  owner nonce agree, so a same-name group that replaced it is never deleted.
  The image is a specialized version (definition `SecurityType=Standard`)
  in an operator's Azure Compute Gallery. On Windows the built-in
  Administrator, which Azure renames to the admin user, is found by SID and
  named `Administrator` again. Config keys `AZ_*`; recipe keys `BASE_AZURE`
  and `AZURE_VM_SIZE`, required only for Azure builds. Reads fail closed:
  only an exact not-found code counts as absent, and a reap refuses an
  expiry that is not a real calendar minute.
- Optional recipe keys `AWS_DISK_GB`, `GCP_DISK_GB` and `AZURE_DISK_GB`
  override `DISK_GB` on that backend only (GCP's Windows images are 50 GB and
  Azure's 127 GB, while Proxmox requires `DISK_GB` to equal its base).
- Two optional parts of the backend contract: `BACKEND_RECIPE_KEYS` (recipe
  keys a backend requires) and `backend_reboot` (a backend's own reboot for
  a setup that exits 100).
- `proxmox_base_windows.sh --os ws2022|ws2019|ws2016` (default `ws2022`,
  unchanged) builds `base-<os>-<yyyymmdd>` from that release's evaluation
  ISO: the image name, the virtio-win driver directory, the default `--iso`
  and the Proxmox `ostype` follow the release. Server 2016 has no OpenSSH
  capability, so its base installs one pinned Win32-OpenSSH MSI
  (`windows_base/install-openssh.ps1`), only if its SHA-256 matches the pin;
  and where .NET offers no TLS 1.2 by default the base turns it on.
- `expand_payload.ps1`: on a Windows build VM without `tar.exe` (Server 2016
  and older) the core extracts the payload with .NET instead. It checks the
  whole gzip stream against its trailer (CRC-32 and length) before writing
  anything, and refuses links, paths outside the payload directory and
  damaged tar headers.
- Optional recipe key `LAB_VALUES=yes` (default `no`) installs a
  per-deployment values receiver before setup: `/usr/local/sbin/lab-values`
  on Linux, `lab-values.ps1` in `C:\ProgramData\LabPlayground` on Windows. A
  lab portal runs it through the QEMU guest agent with a JSON document on
  stdin. It prints nothing, writes the document where only root (or SYSTEM
  and Administrators) can read it, runs an optional hook, and exits 0 only
  once the document is still in place after all of that. With
  `LAB_VALUES=yes` the seal checks the installation before it runs the
  receiver's own check. Every seal, with or without the key, removes a
  leftover values file and fails if one survives. See "Per-deployment
  values" in `README.md`.
- Optional recipe key `PROOF=verify|boot` (default `off`): an image counts as
  built only once a copy of it has booted and passed. After the save, the
  build starts a second VM from the saved image. It fails the image if the
  copy carries the build's payload, its SSH key or a deployment's values, has
  SSH on without `KEEP_SSH=yes`, does not answer over SSH, or shares a host
  key with the build VM. `verify` then runs the recipe's verify script in the
  copy, or the one `PROOF_SCRIPT` names. On Proxmox the replica is booted as
  well. Until it passes, the image is a candidate that no build takes as its
  base; one that fails is kept, marked as failed, and named with the command
  that deletes it. Proxmox only so far: the other backends refuse the key
  before anything starts. Recipes without it build as before. See "Proof: boot
  the saved image" in `scripts/image_build/README.md`.
- `build_image.sh --check <recipe.env> <backend>` finds what would fail a build
  without starting one: a base that is not there, a disk that does not fit it, a
  storage, node, subnet, security group or machine type that is missing. It
  lists every problem and changes nothing. Every build runs the same checks
  first. A check that gets no answer, for lack of a permission for example, only
  warns. Azure has no checks of its own yet. See "Check a recipe before you
  build it" in `scripts/image_build/README.md`.
- `build_image.sh --keep-on-failure`: a build that fails before the seal, or in
  a proof, leaves its VM running if that answered over SSH, and prints how to log
  in, when the VM expires and the `--reap` command that then destroys it. A
  signal, or a failure in the seal or the save, destroys the VM as before. See
  "Diagnose a build that fails" in `scripts/image_build/README.md`.
- `IMAGE_BUILD_LOG_DIR` (environment): every build also writes its stderr to
  `<run ID>.log` in that directory, readable only by its owner. The log is
  complete even when a signal ended the build. Off by default.
- Every build ends with a table on stderr of how long each step took, with the
  step that failed marked.
- One build can hand named files to later builds, for example a secret that two
  images share. A recipe with `OUTPUTS` writes them to `build-outputs`, and
  `--outputs DIR` puts them in a private directory, made only once the image is
  good. A recipe with `INPUTS` and `INPUTS_FROM` finds them in
  `build-inputs` when it is built with `--inputs DIR`; a directory that is
  incomplete, from another image or from another backend is refused before
  anything starts. Contents are never printed. Recipes without the keys build as
  before. See "Pass files between builds" in `scripts/image_build/README.md`.
- A build VM on GCP, and a Linux one on AWS, ends by itself and is deleted, even
  if its builder was killed. `IMAGE_BUILD_MAX_RUN_MINUTES` (environment, default
  315) says after how long; a value that leaves too little time for the build and
  its save is refused. A Windows build on AWS has no such limit and says so. See
  "How long a build VM can live" in `scripts/image_build/README.md`, also for what
  still needs `--reap`.

### Changed

- AWS: a build stops its VM before it makes the image, so that the VM cannot boot
  again and change the sealed disk. The builder's AWS identity now needs
  `ec2:StopInstances`; without it, a build ends right after the launch.
- `--reap proxmox` also covers the replica node, where the proof of a replica
  runs. If a backend can list only some of its leftovers (one node does not
  answer), `--reap` now destroys those and exits 1; before, it destroyed none.
- Run IDs carry 16 random hex digits instead of 4 (`ib-<yyyymmddhhmm>-<16
  hex>`). The Proxmox, AWS and GCP reaps still accept the 4-hex IDs of builds
  started before the change.

### Fixed

- Proxmox: a build that outlives its expiry can no longer configure, start or
  publish another build's VM. Build steps, cleanup and `--reap` exclude each
  other per VMID. Do not run this version and an older one on one cluster at
  the same time: older versions ignore the lock.
- A signal destroys the build VM promptly even when a platform read hangs.
  The destroy at the end of a build honours
  `IMAGE_BUILD_DESTROY_TIMEOUT_SECONDS`.
- AWS: extra volumes the base AMI maps are deleted with the build instance.
  The saved image keeps the base AMI's own setting for them.
- `sync_template.sh`: a leftover backup no longer blocks an automated copy,
  reusing a backup on the target node completes, and a run by hand offers
  only complete backups of finished runs. Backups it did not create are kept.
- Proxmox bases: two runs for one OS and date no longer delete each other's
  files, and a failed final config read stops the run.
- The Linux seal removes a standalone `/var/lib/dbus/machine-id`.
- Concurrent first builds no longer lose a build-log row.
- Every clone of a Windows image gets its own SSH host keys. Before, a
  Windows image kept its build VM's keys: every clone of a `KEEP_SSH=yes`
  image presented the same host key, and every clone of any Windows image
  carried the same private host keys on disk. `seal_windows.ps1` now deletes
  `C:\ProgramData\ssh\ssh_host_*` in both modes and fails if one survives.
  With `-KeepSsh` it also leaves sshd `Manual` and registers a SYSTEM
  startup task: on Server 2016 the service manager restarts sshd during the
  save's shutdown, which writes new keys into the image after the seal. On a
  clone's first boot the task makes the clone's own keys with `ssh-keygen -A`,
  checks they exist and differ from the image's, and only then sets sshd
  `Automatic` and starts it; on failure sshd stays `Manual` and stopped and
  the task retries at the next boot (5 attempts). Once sshd runs on the new
  keys, the cleanup (unregister the task, delete the script, log) is best
  effort and never stops sshd. The task's script and
  directory, the task and its file are administrators-only, and the seal
  reads that back and fails otherwise. `seal_linux.sh` already deleted the
  keys in both modes.

- A build stopped by SIGTERM no longer leaves its build VM running when the
  signal also killed the reader of the builder's stderr (a `tee` into a log)
  and the in-flight setup `ssh`. The trap's first log line hit the dead pipe,
  SIGPIPE killed the shell, and the destroy never ran. The trap now ignores
  SIGPIPE and moves stderr to `/dev/null` once a write fails. It kills and
  reaps the in-flight child first, and it ignores further HUP, INT and TERM
  from the moment a signal arrives, so a second signal cannot interrupt the
  destroy. SIGHUP is now trapped like INT and TERM and exits 129. Before, the
  shell's default handling ran the trap but died of the signal, so the exit
  code did not say what stopped the build.

- The exit trap can no longer hang. The in-flight command and everything it
  started get TERM, then KILL after `IMAGE_BUILD_CHILD_STOP_SECONDS` (default
  20). The run's temporary directory (build key, `payload.tgz`) is removed
  before the destroy, so a stuck destroy cannot leave it behind. The destroy
  and everything it started are KILLed after
  `IMAGE_BUILD_DESTROY_TIMEOUT_SECONDS` (default 900), and the trap then names
  the backend and the build VM to destroy by hand. Before, a command or
  destroy that never returned left the builder stoppable only by SIGKILL,
  which also left the build key on disk. The trap finds those processes with
  `pgrep -P`, so a build or `--reap` now needs `pgrep` and refuses to start
  without it (exit 2); a dry run does not.

- A Windows build on a Proxmox clone of `base-ws2022` no longer fails at the
  payload upload when `sshd` answers once at first boot and then drops the
  next connection (exit 255 or a banner-exchange timeout, measured two or
  three times per build). Every wait for SSH now needs three answers in a
  row, 10 seconds apart, including the wait after a reboot once the new boot
  ID shows up. Each idempotent upload step (create the payload directory,
  copy `payload.tgz`, extract it, remove it) is retried on an SSH or SCP exit
  255, every 10 seconds, until `IMAGE_BUILD_SSH_WAIT_SECONDS` runs out or the
  build's expiry arrives, whichever is first; no attempt or sleep runs past
  that deadline. Any other exit fails the build at once, and setup, verify
  and seal are never retried. The extract no longer deletes the archive itself,
  so a retried extract still finds it. Builds no longer need an operator's
  `ssh`/`scp` retry wrapper.

- A Windows setup pass that asks for a reboot no longer lets the next pass
  start in the boot that is going down. The Windows boot ID was
  `LastBootUpTime`, which on a domain controller build read one second later
  right after the reboot command, before the VM went down, and the builder
  took the change for the reboot. The boot ID is now the creation time of the
  System process (PID 4), which no clock step, slew or time zone change moved
  on Windows Server 2022, and which is read with `Get-Process`, without WMI or
  the event log.
