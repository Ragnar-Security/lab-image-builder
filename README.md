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
new image. Only a build that passed verify and seal is saved.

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

# Always dry-run first: prints every command a build would run, runs none.
scripts/image_build/build_image.sh --dry-run path/to/recipe.env aws

scripts/image_build/build_image.sh path/to/recipe.env aws

# Remove expired build VMs a killed build left behind.
scripts/image_build/build_image.sh --reap aws --dry-run
scripts/image_build/build_image.sh --reap aws
```

The backend is `proxmox`, `aws`, `gcp` or `azure`.

## What each backend needs first

The builder creates and deletes only its own build VMs (and, on Azure, the
per-build resource groups it names `ib-...`) and writes the image. The
surrounding infrastructure is yours, created once and named in `config.env`
(`config.env.example` lists every key):

| Backend | Needs before the first build | Base |
|---|---|---|
| Proxmox | SSH as root to the build node (`PVE_HOST`) and the replica node, a storage on each, a build bridge and VLAN with DHCP and internet, and a base template that meets the contract in the runbook | `BASE_PROXMOX`, a template name glob; `proxmox_base_ubuntu.sh` (`--release 2004`, `2204` or `2404`), `proxmox_base_rocky.sh` (Rocky Linux 9) and `proxmox_base_windows.sh` (`--os ws2022`, `ws2019` or `ws2016`) build such bases |
| AWS | A build VPC with a public subnet and a security group that admits SSH from the build host only (`AWS_BUILD_REGION`, `AWS_BUILD_SUBNET_ID`, `AWS_BUILD_SG_ID`) | `BASE_AWS`, `<owner>:<AMI name glob>` |
| GCP | A build project, zone and subnet in a network separate from the lab network (`GCP_BUILD_PROJECT`, `GCP_BUILD_ZONE`, `GCP_BUILD_SUBNET`). The build instance gets an ephemeral external IP (the build fails without one) and the builder creates no firewall rule, so the network needs one that allows `tcp/22` from the build host to the instance, and egress for what the recipe installs | `BASE_GCP`, `<image project>/<image family>` |
| Azure | A subscription (`AZ_SUBSCRIPTION_ID`); a resource group and an Azure Compute Gallery for the images (`AZ_GALLERY_RG`, `AZ_GALLERY`; the builder never creates them); a build VNet and subnet whose NSG admits `tcp/22` from the build host only (`AZ_BUILD_SUBNET_ID`), all in `AZ_BUILD_LOCATION`; role assignments that let the build identity create resource groups and join the subnet (no Azure Policy that demands the `image-build` tag at group creation); enough vCPU quota for `AZURE_VM_SIZE`; `az login` on the build host | `BASE_AZURE`, a marketplace URN or a gallery image-version ID |

On the three clouds the build identity also needs the platform's own
permissions to create and delete instances and images, and the vCPU quota
for the recipe's instance size; the builder does not check either. Azure's
setup steps are spelled out under "Azure" in
[`scripts/image_build/README.md`](scripts/image_build/README.md).

## Using the output

The lines a build prints are fragments for a machine entry in the
`templates.yaml` of Ragnar-Lab-Playground. Its portal knows Proxmox, AWS and
GCP only, so it accepts the Proxmox, AWS and GCP lines; the Azure line
(`azure: {image, vm_size, disk_gb}`) is not accepted by it (it refuses
`azure` as an unknown backend).

## `scripts/sync_template.sh`

The Proxmox backend calls `scripts/sync_template.sh` to copy each built
template to the replica node. This is a copy of the same script in
Ragnar-Lab-Playground, which keeps its own for operators who sync templates by
hand. A change to one must be made to the other.

## Tests

The tests run every backend against fake CLIs; they reach no host or cloud.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install pytest==9.0.3
python -m pytest
```

They need Linux (or another POSIX system) with bash, git, tar, pgrep and
python3. A few tests in `tests/test_image_build_powershell.py` need native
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
