#!/usr/bin/env bash
# Build a VM image from a recipe on one backend (proxmox, aws, gcp or azure).
#
# Usage:
#   build_image.sh [--dry-run] [--allow-dirty] [--catalog-dir DIR]
#                  [--keep-on-failure] [--inputs DIR] [--outputs DIR]
#                  <recipe.env> <backend>
#   build_image.sh --check [--catalog-dir DIR] [--inputs DIR] [--outputs DIR]
#                  <recipe.env> <backend>
#   build_image.sh --reap <backend> [--dry-run]
#
# Exit codes: 0 success, 2 usage or config error (only before the build
# started: past that, any failure is 1), 1 build failure, 129/130/143 stopped
# by HUP/INT/TERM.
#
# A build: start a build VM from the backend's base, wait until SSH answers
# several times in a row, upload the recipe's payload over SSH (each upload
# step is idempotent and is retried on an SSH exit 255, up to
# IMAGE_BUILD_SSH_WAIT_SECONDS), run setup (SETUP_PASSES times; a setup that
# needs a reboot exits 100 and the core reboots the VM and waits for a new
# boot ID), run verify,
# seal (the matching seal script from this directory), save and log the image,
# optionally write a pending catalog entry, then destroy the build VM.
# With PROOF set, the saved image is only a candidate until a copy of it has
# booted and passed (see "Proof" below).
# A trap destroys the build VM
# on every exit, so a failed or interrupted build leaves nothing running, even
# when the signal also killed the reader of stderr (see cleanup). Only a
# verified, sealed build is saved, logged and printed.
#
# --dry-run prints every command that would reach a VM or a cloud ("DRY-RUN:"
# on stderr) and runs none of them; queries print their command and return a
# placeholder. With --reap, --dry-run still runs the backend's read-only
# queries for real (a reap plan needs the real leftover list) and prints the
# destroys instead of running them.
#
# --check does what a build does before its VM starts, and stops there: it reads
# the recipe and the config, resolves the base, and has the backend look for
# what would fail the build later (backend_check_recipe). Its reads are real, and
# it changes nothing on the platform or in the recipe's repo. Exit 0 means that
# no problem was found, 1 that the platform has one, 2 that the input was
# refused. A dirty repo is only a warning here. Every build runs the same checks.
#
# --keep-on-failure: a build that fails (exit 1) while its VM can be reached
# leaves that VM running, with its tags and its expiry, and prints how to log in.
# That is the build VM from its first SSH answers until the seal starts, or a
# proof VM from its first SSH answers until its proof has passed. The key moves
# to ~/.image-build/kept/<run ID>/key, and an image under proof is rejected as
# ever. Everything else is cleaned up as without the option: after a signal, in
# the seal or the save, when no VM answered, and when the key cannot be stored or
# the way in cannot be printed. A VM that has stopped answering since is kept, and
# the notice says so. --reap destroys a kept VM once it has expired.
#
# Stdout carries only the templates.yaml lines (or, for --reap, the reaped
# IDs); everything else goes to stderr. A build ends with the time each step took.
#
# Proof (PROOF=verify or boot): the build VM is destroyed right after the save,
# and a second VM, with a run ID, an expiry and a key of its own, is started
# from the saved image. Only one VM exists at a time, so the exit trap and
# --reap treat it as they treat a build VM. In the copy, a guest script
# (proof_open_linux.sh or proof_open_windows.ps1) first reports what the image
# should not have carried and then opens SSH for the proof's key. The proof
# fails on any such finding, when SSH does not answer, and when the copy
# presents a host key of the build VM. PROOF=verify then uploads the payload
# again and runs PROOF_SCRIPT; setup never runs in a proof, which would repair
# what it is there to find. If the backend makes a second copy of the image,
# that copy gets a boot proof too. Only then is the image accepted, logged and
# printed. On any failure or signal before that, the image is kept, marked as
# failed, and the command that deletes it is printed.
#
# Passing files between builds: a recipe names the files it hands over in OUTPUTS,
# and its scripts write them to build-outputs in the payload directory. After
# verify, the build reads them as root or Administrator. Once the image is saved
# (and accepted, with a proof) and the build VM is gone, it creates the directory
# given with --outputs, for its owner only, and writes the files there. A file
# IMAGE, which says what image they belong to, comes last: no build takes a
# directory that lacks it.
# A recipe that needs such files names them in INPUTS, and the IMAGE_PREFIX they
# must come from in INPUTS_FROM. Its build takes the directory with --inputs,
# copies the files before anything starts, and uploads them to build-inputs with
# every upload of the payload. It changes nothing in the directory. What the files
# hold is never printed.
#
# Inputs:
#   config.env  next to this script, or $IMAGE_BUILD_CONFIG. Untracked: it
#               holds hosts and cloud IDs. See config.env.example. Sourced in
#               a subshell; only names starting with the backend's
#               BACKEND_CONFIG_PREFIX come back, and one that sets a recipe
#               key is refused.
#   recipe.env  sourced in a subshell; only the recipe keys come back.
#               Required: IMAGE_PREFIX OS_FAMILY PAYLOAD_DIR SETUP
#               VERIFY BASE_PROXMOX BASE_AWS BASE_GCP DISK_GB AWS_INSTANCE_TYPE
#               GCP_MACHINE_TYPE PVE_MEMORY_MB PVE_CORES. Optional: SETUP_PASSES
#               (1), KEEP_SSH (no), GCP_IMAGE_FAMILY (IMAGE_PREFIX),
#               AZURE_VM_SIZE (required by the azure backend, through its
#               BACKEND_RECIPE_KEYS), AWS_DISK_GB GCP_DISK_GB AZURE_DISK_GB
#               (each overrides DISK_GB on its own backend only; Proxmox
#               always uses DISK_GB), PAYLOAD_EXCLUDE (space-separated tar
#               --exclude globs), LAB_VALUES (no; yes installs the
#               per-deployment values receiver, guest/lab-values or
#               guest/lab-values.ps1, before setup), PROOF (off; verify or
#               boot proves the saved image, see "Proof"), PROOF_SCRIPT
#               (VERIFY; the script a PROOF=verify runs, relative to
#               PAYLOAD_DIR, for a VERIFY that cannot run in a finished
#               image), OUTPUTS (names of the files it hands to a later build),
#               INPUTS and INPUTS_FROM (names of the files it takes from an
#               earlier one, and that one's IMAGE_PREFIX; for all three see
#               "Passing files between builds"). BASE_<BACKEND> is
#               required for the backend named (BASE_AZURE only when
#               building on azure).
#               PAYLOAD_DIR is relative to the recipe; SETUP and VERIFY are
#               relative to PAYLOAD_DIR.
#   IMAGE_BUILD_TTL_MINUTES   expiry tagged on build resources (default 240).
#   IMAGE_BUILD_MAX_RUN_MINUTES  how long a build VM on AWS (Linux) or GCP may run
#                             before it ends by itself, even if the builder is
#                             gone. At least IMAGE_BUILD_TTL_MINUTES plus 60
#                             minutes for the save; the default adds the time a
#                             destroy may take (315 in all).
#   IMAGE_BUILD_SSH_WAIT_SECONDS  how long to wait for SSH after start and
#                             after each setup pass or reboot, for an AWS build
#                             VM to arm the timer that ends it, and how long
#                             the upload may retry exit 255 (default 900).
#   IMAGE_BUILD_BACKENDS_DIR  where <backend>.sh lives (default: ./backends).
#   IMAGE_BUILD_CHILD_STOP_SECONDS  after a signal or a failure, how long the
#                             running command gets after TERM before KILL
#                             (default 20).
#   IMAGE_BUILD_DESTROY_TIMEOUT_SECONDS  how long one destroy of the build VM,
#                             at the end of a build or in the exit trap, may
#                             run before it is killed (default 900).
#   IMAGE_BUILD_LOG_DIR       an existing directory in which a build also writes
#                             its stderr, as <run ID>.log, readable by its owner
#                             only (default: no log, since what a recipe's
#                             scripts print may be secret). --dry-run, --check
#                             and --reap write none.
#
# Setup contract: exit 0 when done; exit 100 when done but the VM needs a
# reboot (never reboot from the script). Any other code fails the build. An
# SSH exit 255 (session dropped) passes only if the VM's boot ID changed.
#
# Backend contract (<backend>.sh is sourced into this shell). It sets
# BACKEND_CONFIG_PREFIX (e.g. AWS_): the prefix of every config key it reads.
# Every function
# runs with errexit in force (never under if/||/&&), so any failing step fails
# the call; a step that may fail must be guarded inside the backend.
#   backend_check_config        non-zero, naming the missing variable, if the
#                               config lacks what this backend needs. Runs in
#                               a subshell: it must not set variables.
#   backend_resolve_base <pat>  prints exactly one base ID.
#   backend_start <run_id> <base_id> <pubkey_file>
#                               sets BUILD_VM_ID (as soon as anything exists),
#                               BUILD_SSH_HOST, BUILD_SSH_USER, BUILD_SSH_JUMP.
#   backend_save <image_name>   sets IMAGE_ID (a placeholder in a dry run);
#                               clears BUILD_VM_ID when the build VM itself
#                               became the image.
#   backend_destroy             idempotent; destroys only this run's build VM
#                               (BUILD_VM_ID, or, if a create call failed
#                               before it was recorded, what carries this
#                               run's tag).
#   backend_leftovers           one ID per line, tagged and expired build VMs
#                               only. Must read through `query`. If it fails
#                               after listing some, --reap destroys those and
#                               exits 1.
#   backend_destroy_id <id>     re-checks the tag (through `query`), then
#                               destroys (through `mutate`).
#   backend_templates_yaml <image_id>  prints the templates.yaml lines.
# Optional:
#   BACKEND_RECIPE_KEYS         space-separated recipe keys (from
#                               RECIPE_OPTIONAL) this backend requires; a
#                               build whose recipe lacks one stops with exit 2.
#   BACKEND_SAVE_MINUTES        how much of the VM's time limit is kept for
#                               backend_save. Set only by a backend whose build VM
#                               ends by itself after MAX_RUN_MINUTES, which the
#                               core then sets.
#   backend_check_max_run       called once SSH answers, before anything is
#                               uploaded: stops the build if the VM would not end
#                               by itself and the backend expects it to.
#   backend_check_recipe <base_id>
#                               looks for what would fail this build once its VM
#                               runs or its image is saved. Read-only, through
#                               `query` alone. Prints every problem on stderr and
#                               returns non-zero if there is one. Only a definite
#                               answer is a problem: what could not be read is a
#                               warning (see check_read and check_warning).
#                               Runs in a child: it must not set variables.
#   backend_reboot              reboots the build VM when a setup pass exits
#                               100, instead of the core's in-guest reboot
#                               command. The core then waits for a new boot
#                               ID over SSH either way.
# For a proof. A backend that lacks one of the first three refuses a recipe
# with PROOF set (exit 2):
#   backend_prove_start <run_id> <image_ref> <pubkey_file> <open_script_file>
#                               starts a VM from the saved image and sets what
#                               backend_start sets. It has the open script run
#                               in the VM as root or SYSTEM, before anything
#                               else touches it. The script is complete: its
#                               arguments, the public key among them, are
#                               filled in.
#   backend_accept <image_name> makes the candidate an image other builds may
#                               use and sets the final IMAGE_ID.
#   backend_reject <image_name> <step>
#                               marks the candidate as failed, and prints on
#                               stderr the command that deletes it. Runs in the
#                               exit trap, in a child, after the VM is gone or
#                               kept; must succeed when nothing was saved.
#   backend_replicate           optional: copies the candidate and sets
#                               REPLICA_REF to the copy, which is then proven.
# With PROOF set, CANDIDATE is 1 from before backend_save. backend_save must
# then leave the image in a form no backend_resolve_base picks.
# The base pattern passed to backend_resolve_base is the recipe's
# BASE_<BACKEND> (BASE_PROXMOX, BASE_AWS, BASE_GCP, BASE_AZURE).
# Variables a backend may read: RUN_ID (ib-<yyyymmddhhmm>-<16 hex>; builds
# started before 2026-11-14 used 4 hex, which every reap still accepts),
# BUILD_EXPIRES_UTC (yyyymmddhhmm, UTC; a proof VM has its own of both),
# CANDIDATE (0|1), IMAGE_NAME, IMAGE_BUILD_COMMIT,
# IMAGE_BUILD_RECIPE (recipe path within its repo), DRY_RUN (0|1), every
# recipe and config key.
# Helpers a backend uses: mutate <cmd...>, query <placeholder> <cmd...>,
# die <msg>, and capture <name> <cmd...>, which backend_start, backend_save,
# backend_reboot, backend_check_recipe and the proof functions use instead of
# name="$(query ...)": a signal can interrupt it. For backend_check_recipe also
# check_read and check_warning. Tags on every build resource: image-build=$RUN_ID and
# image-build-expires=$BUILD_EXPIRES_UTC, never lab-playground-site.
set -euo pipefail
# Keep errexit inside $(...), where backends are often called.
shopt -s inherit_errexit 2>/dev/null || true

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROG="build_image.sh"

RECIPE_REQUIRED=(IMAGE_PREFIX OS_FAMILY PAYLOAD_DIR SETUP VERIFY BASE_PROXMOX BASE_AWS BASE_GCP
                 DISK_GB AWS_INSTANCE_TYPE GCP_MACHINE_TYPE PVE_MEMORY_MB PVE_CORES)
RECIPE_OPTIONAL=(SETUP_PASSES KEEP_SSH GCP_IMAGE_FAMILY AZURE_VM_SIZE AWS_DISK_GB GCP_DISK_GB AZURE_DISK_GB
                 PAYLOAD_EXCLUDE LAB_VALUES PROOF PROOF_SCRIPT
                 OUTPUTS INPUTS INPUTS_FROM)
BACKEND_FUNCTIONS=(backend_check_config backend_resolve_base backend_start backend_save
                   backend_destroy backend_leftovers backend_destroy_id backend_templates_yaml)
# What a backend also needs before a recipe may set PROOF.
PROOF_FUNCTIONS=(backend_prove_start backend_accept backend_reject)
# The build log, relative to the recipe repo's root. It is excluded from the
# dirty check, so one recipe can be built on several backends before the
# log is committed.
BUILD_LOG_REL="coursework/deploy/image-build/BUILD-LOG.tsv"
SSH_POLL_SECONDS=10
# How many SSH answers in a row, SSH_POLL_SECONDS apart, count as SSH being
# up. A Windows clone's sshd can answer once in its first seconds after boot
# and then fail the next connection (see wait_ssh).
SSH_STABLE_PROBES=3
# A setup's exit code asking the core to reboot the VM.
SETUP_REBOOT_RC=100
# How long the cleanup waits for the in-flight command after TERM before it
# KILLs it, and how long it lets backend_destroy run before it KILLs that.
CHILD_STOP_SECONDS="${IMAGE_BUILD_CHILD_STOP_SECONDS:-20}"
DESTROY_TIMEOUT_SECONDS="${IMAGE_BUILD_DESTROY_TIMEOUT_SECONDS:-900}"
# How long the end of a build waits for each part of finishing the log.
LOG_STOP_SECONDS=5
# How long a VM that is to be kept gets to answer over SSH once more.
KEEP_PROBE_SECONDS=15
# The largest file one build hands to another, in bytes.
HANDOVER_MAX_BYTES=1048576
# How long writing the outputs directory may take.
OUTPUTS_IO_SECONDS=15

DRY_RUN=0
CHECK=0
QUERY_LIVE=0
CHILD_PID=""
WATCHDOG_PID=""
# 1 while stderr goes to the log too, and what does that. See start_log.
LOG_ON=0
LOG_TEE_PID=""
LOG_COPY_PID=""
# What the cleanup printed, for the log, and 1 once nobody reads stderr.
CLEANUP_TEXT=""
STDERR_GONE=0
TMP_DIR=""
STARTED=0
DESTROYED=0
LOGGED=0
STEP="startup"
# The steps since startup, and when each began (in $SECONDS).
STEP_NAMES=()
STEP_STARTS=()
KEEP_ON_FAILURE=0
# 1 while the VM is one that --keep-on-failure would keep.
KEEPABLE=0
BACKEND=""
BUILD_VM_ID=""
BUILD_SSH_HOST=""
BUILD_SSH_USER=""
BUILD_SSH_JUMP=""
IMAGE_ID=""
REPLICA_REF=""
# 1: what backend_save saves is only a candidate, to be proven.
CANDIDATE=0
# 1 from the start of the save until the image is accepted: the exit trap
# rejects it.
UNDECIDED=0
# The directory given with --inputs.
INPUTS_DIR=""
# The directory given with --outputs, and where the files go if that exists by the
# time the image is good.
OUTPUTS_DIR=""
OUTPUTS_ELSEWHERE=""

# --- helpers ----------------------------------------------------------------

log() { printf '[image-build] %s\n' "$*" >&2; }
die() { printf '%s: %s\n' "$PROG" "$*" >&2; exit 1; }
config_error() { printf '%s: %s\n' "$PROG" "$*" >&2; exit 2; }

usage() {
  cat >&2 <<'EOF'
Usage: build_image.sh [--dry-run] [--allow-dirty] [--catalog-dir DIR] [--keep-on-failure]
                      [--inputs DIR] [--outputs DIR] <recipe.env> <backend>
       build_image.sh --check [--catalog-dir DIR] [--inputs DIR] [--outputs DIR] <recipe.env> <backend>
       build_image.sh --reap <backend> [--dry-run]
EOF
  exit 2
}

# Begin step $1, which an error from here on is reported under.
step() {
  STEP="$1"
  STEP_NAMES+=("$1")
  STEP_STARTS+=("$SECONDS")
}

# Run a command in the background and wait for it, so a signal is handled
# while it runs instead of after it returns. The trap kills CHILD_PID.
run_bg() {
  local rc=0
  "$@" <&0 &
  CHILD_PID=$!
  wait "$CHILD_PID" || rc=$?
  CHILD_PID=""
  return "$rc"
}

mutate() {
  if [ "$DRY_RUN" = 1 ]; then
    printf 'DRY-RUN: %s\n' "$*" >&2
    return 0
  fi
  run_bg "$@"
}

query() {
  local placeholder="$1"
  shift
  if [ "$DRY_RUN" = 1 ] && [ "$QUERY_LIVE" != 1 ]; then
    printf 'DRY-RUN: %s\n' "$*" >&2
    printf '%s\n' "$placeholder"
    return 0
  fi
  run_bg "$@"
}

# Run a function with errexit in force, whatever the caller's setting.
strict() {
  set -e
  "$@"
}

# capture <name> <cmd...>: name="$(cmd...)" that a signal can interrupt. Bash
# runs a trap only after a command substitution finishes, so a signal sent to
# the builder alone would otherwise wait for a hung command, and the build VM
# would outlive it. Here cmd runs through run_bg with its output in a file.
# Returns cmd's exit status, with <name> set either way.
capture() {
  local __capture_name="$1" __capture_flags="$-" __capture_file __capture_rc
  shift
  __capture_file="$(mktemp "${TMP_DIR:-${TMPDIR:-/tmp}}/image-build-read.XXXXXX")"
  # Not under `||`, where bash would ignore errexit inside cmd (see checked()).
  set +e
  run_bg strict "$@" >"$__capture_file"
  __capture_rc=$?
  if [[ "$__capture_flags" == *e* ]]; then
    set -e
  fi
  printf -v "$__capture_name" '%s' "$(<"$__capture_file")"
  rm -f "$__capture_file"
  return "$__capture_rc"
}

# What a check could not find out does not stop a build: it may well work.
check_warning() { log "WARNING: could not check $1; going on without that check"; }

# check_read <name> <what> <not found> <cmd...>: a read of backend_check_recipe.
# Sets <name> to what cmd prints. Returns 1, and says so, if cmd failed with the
# text <not found> in its error, which is how the platform says that <what> does
# not exist. Any other failure, such as a permission the caller lacks, is no
# answer: that is a warning, and returns 2. With an empty <not found>, every
# failure is.
check_read() {
  local __check_name="$1" __check_what="$2" __check_not_found="$3" __check_errors __check_rc=0
  shift 3
  __check_errors="$(mktemp "$TMP_DIR/check.XXXXXX")"
  capture "$__check_name" "$@" 2>"$__check_errors" || __check_rc=$?
  cat "$__check_errors" >&2
  if [ "$__check_rc" -eq 0 ]; then
    return 0
  fi
  if [ -n "$__check_not_found" ] && grep -qF -- "$__check_not_found" "$__check_errors"; then
    echo "$BACKEND: $__check_what does not exist" >&2
    return 1
  fi
  check_warning "$__check_what"
  return 2
}

# POSIX single-quote one string for a remote shell.
sq() {
  local s="$1" q="'"
  s=${s//$q/$q\\$q$q}
  printf "'%s'" "$s"
}

# Decimal, no leading zero (so "08" is not read as octal), at most 9 digits.
is_posint() { [[ "$1" =~ ^[1-9][0-9]{0,8}$ ]]; }

# Run a backend function in a child with errexit in force and leave its
# exit status in CHECKED_RC. Call it as a plain statement, never under
# if/||/&&/!: there bash ignores set -e for the whole function body (even a
# subshell's own set -e), so a failing step followed by a succeeding one would
# be masked. For a function whose output is needed, use the same pattern inline:
#   set +e; capture out fn; rc=$?; set -e
CHECKED_RC=0
checked() {
  set +e
  run_bg strict "$@"
  CHECKED_RC=$?
  set -e
}

# The run's own temporary directory; the exit trap removes it.
make_tmp_dir() { TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/image-build.XXXXXX")"; }

# From here on, stderr also goes to LOG_FILE. Nothing the builder does waits for
# the file system of that log, which may be slow or stop answering: stderr is a
# pipe to a tee, which writes to the original stderr (descriptor 4) and to a file
# in the run's temporary directory (descriptor 5), and copy_log follows that file.
# The tee outlives every signal that stops the build, and the reader of stderr.
# See stop_log for the end.
start_log() {
  LOG_FILE="$LOG_DIR/$RUN_ID.log"
  # Never a file that is there already. The chmod is for a directory whose default
  # ACL gives new files to others, whatever the umask.
  if ! (umask 077; set -C; : >"$LOG_FILE") || ! chmod 600 "$LOG_FILE"; then
    config_error "cannot create $LOG_FILE (IMAGE_BUILD_LOG_DIR)"
  fi
  : >"$TMP_DIR/log"
  mkfifo "$TMP_DIR/stderr"
  exec 4>&2 5<"$TMP_DIR/log"
  LOG_ON=1
  copy_log 2>/dev/null &
  LOG_COPY_PID=$!
  # Open for reading and writing first: opening one end alone waits for the other.
  exec 3<>"$TMP_DIR/stderr"
  (
    trap '' HUP INT TERM PIPE
    exec tee -a "$TMP_DIR/log" <"$TMP_DIR/stderr" >&4 3>&- 4>&- 5<&-
  ) &
  LOG_TEE_PID=$!
  exec 2>"$TMP_DIR/stderr" 3>&-
}

# Append what reaches the temporary log to LOG_FILE, until the builder is gone.
copy_log() {
  # With a position of its own in the file.
  exec 4>&- 5<"$TMP_DIR/log"
  while kill -0 "$$"; do
    cat <&5 >>"$LOG_FILE"
    sleep 1
  done
  cat <&5 >>"$LOG_FILE"
}

# Format a Unix time as UTC yyyymmddhhmm (GNU date, then BSD date).
utc_stamp() {
  date -u -d "@$1" +%Y%m%d%H%M 2>/dev/null || date -u -r "$1" +%Y%m%d%H%M
}

load_backend() {
  local name="$1" dir="${IMAGE_BUILD_BACKENDS_DIR:-$SCRIPT_DIR/backends}" fn key
  if ! [[ "$name" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || [ ! -f "$dir/$name.sh" ]; then
    local available=""
    if [ -d "$dir" ]; then
      available="$(cd "$dir" && for f in *.sh; do if [ -e "$f" ]; then printf '%s ' "${f%.sh}"; fi; done)"
    fi
    config_error "unknown backend '$name' (available in $dir: ${available:-none})"
  fi
  unset BACKEND_CONFIG_PREFIX BACKEND_RECIPE_KEYS BACKEND_SAVE_MINUTES
  # shellcheck source=/dev/null
  source "$dir/$name.sh"
  for fn in "${BACKEND_FUNCTIONS[@]}"; do
    declare -F "$fn" >/dev/null || config_error "backend '$name' does not define $fn"
  done
  [[ "${BACKEND_CONFIG_PREFIX:-}" =~ ^[A-Z][A-Z0-9]*_$ ]] \
    || config_error "backend '$name' does not set BACKEND_CONFIG_PREFIX (e.g. AWS_)"
  # Only an optional recipe key can be one a backend requires: the recipe
  # reader takes no other name.
  for key in ${BACKEND_RECIPE_KEYS:-}; do
    [[ " ${RECIPE_OPTIONAL[*]} " == *" $key "* ]] \
      || config_error "backend '$name' requires $key, which is not an optional recipe key"
  done
  BACKEND="$name"
}

# Print one variable as a shell assignment, quoted to survive eval exactly.
print_assignment() {
  local decl
  decl="$(declare -p "$1")"
  decl="${decl#declare -}"
  case "${decl%% *}" in
    *[aA]*) config_error "$2 sets $1 as an array; it must be a plain value" ;;
    *x*) printf 'export %s=%q\n' "$1" "${!1}" ;;
    *) printf '%s=%q\n' "$1" "${!1}" ;;
  esac
}

# The recipe and the config are data, but sourcing runs them. Each is sourced
# in a subshell (call these only inside $(...)) that prints, as assignments,
# the names this shell may take from it; nothing else it sets or defines
# (DRY_RUN, STARTED, BUILD_VM_ID, a helper function, a trap) gets back. As
# before, errexit is off while the file runs; its stdout goes to stderr.
read_recipe() {
  local name names=("${RECIPE_REQUIRED[@]}" "${RECIPE_OPTIONAL[@]}")
  if [[ "$BASE_VAR" =~ ^[A-Z_][A-Z0-9_]*$ ]]; then
    names+=("$BASE_VAR")
  fi
  unset "${names[@]}"
  # shellcheck source=/dev/null
  source "$RECIPE_DIR/$RECIPE_FILE" >&2 || config_error "cannot read recipe $RECIPE_ARG"
  for name in "${names[@]}"; do
    if [ -n "${!name+x}" ]; then
      print_assignment "$name" "recipe $RECIPE_ARG"
    fi
  done
}

# Only names that start with the backend's BACKEND_CONFIG_PREFIX come back.
# A config that sets a recipe key (DISK_GB, AWS_INSTANCE_TYPE, BASE_AWS, ...)
# is refused: only the recipe sets those.
read_config() {
  local config="$1" name
  # shellcheck disable=SC2046  # variable names: no spaces, no globs
  unset "${RECIPE_REQUIRED[@]}" "${RECIPE_OPTIONAL[@]}" $(compgen -v BASE_)
  # shellcheck source=/dev/null
  source "$config" >&2 || config_error "cannot read config $config"
  # shellcheck disable=SC2046
  for name in "${RECIPE_REQUIRED[@]}" "${RECIPE_OPTIONAL[@]}" $(compgen -v BASE_); do
    if [ -n "${!name+x}" ]; then
      config_error "config $config sets $name, a recipe key; only the recipe may set it"
    fi
  done
  for name in $(compgen -v "$BACKEND_CONFIG_PREFIX"); do
    if [ -n "${!name+x}" ]; then
      print_assignment "$name" "config $config"
    fi
  done
}

load_config() {
  local config="${IMAGE_BUILD_CONFIG:-$SCRIPT_DIR/config.env}" assignments rc
  if [ -f "$config" ]; then
    set +e
    assignments="$(read_config "$config")"
    rc=$?
    set -e
    [ "$rc" -eq 0 ] || config_error "config $config could not be loaded (exit $rc)"
    eval "$assignments"
  elif [ -n "${IMAGE_BUILD_CONFIG:-}" ]; then
    config_error "IMAGE_BUILD_CONFIG=$config does not exist"
  fi
  PVE_NODE="${PVE_NODE:-pve}"
  PVE_REPLICA_NODE="${PVE_REPLICA_NODE:-pve2}"
  # In a subshell: backend_check_config only checks and must not set variables.
  checked backend_check_config
  if [ "$CHECKED_RC" -ne 0 ]; then
    config_error "config for backend '$BACKEND' is incomplete (see above; config: $config)"
  fi
}

# --- remote layer ------------------------------------------------------------

SSH_OPTS=()
SSH_TARGET=""
# Seconds an SSH connection may take to connect and exchange banners. The
# upload lowers it (locally) so that no attempt outlasts its deadline.
SSH_CONNECT_TIMEOUT=10

ssh_setup() {
  [ -n "$BUILD_SSH_HOST" ] || die "backend_start set no BUILD_SSH_HOST"
  [ -n "$BUILD_SSH_USER" ] || die "backend_start set no BUILD_SSH_USER"
  SSH_TARGET="$BUILD_SSH_USER@$BUILD_SSH_HOST"
  SSH_OPTS=(-i "$TMP_DIR/key" -o IdentitiesOnly=yes -o BatchMode=yes
            -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null
            -o ServerAliveInterval=15 -o LogLevel=ERROR)
  if [ -n "$BUILD_SSH_JUMP" ]; then
    SSH_OPTS+=(-J "$BUILD_SSH_JUMP")
  fi
}

# One command line on the build VM, as the SSH user. Its output goes to stderr.
rssh() { mutate ssh -n "${SSH_OPTS[@]}" -o "ConnectTimeout=$SSH_CONNECT_TIMEOUT" "$SSH_TARGET" "$1" >&2; }
# The same, with local file $1 as the remote command's stdin.
rssh_input() { mutate ssh "${SSH_OPTS[@]}" -o "ConnectTimeout=$SSH_CONNECT_TIMEOUT" "$SSH_TARGET" "$2" <"$1" >&2; }
rscp() { mutate scp "${SSH_OPTS[@]}" -o "ConnectTimeout=$SSH_CONNECT_TIMEOUT" "$1" "$SSH_TARGET:$2" >&2; }

# A command as root (Linux) or in PowerShell (Windows).
remote_run() {
  if [ "$OS_FAMILY" = linux ]; then
    rssh "sudo bash -c $(sq "$1")"
  else
    # Windows OpenSSH hands the line to cmd.exe, which has no escape for '"'.
    [[ "$1" != *'"'* ]] || die "remote_run: a Windows command may not contain '\"': $1"
    rssh "powershell -NoProfile -ExecutionPolicy Bypass -Command \"$1\""
  fi
}

# Run a payload script (path relative to PAYLOAD_DIR) as root / Administrator.
# The path is quoted: the recipe check admits spaces, never a quote character.
remote_script() {
  if [ "$OS_FAMILY" = linux ]; then
    remote_run "cd /tmp/image-build && bash $(sq "./$1")"
  else
    rssh "powershell -NoProfile -ExecutionPolicy Bypass -File \"C:\\image-build\\${1//\//\\}\""
  fi
}

# One step of the payload upload: $1 is the deadline (in $SECONDS), $2 names
# the step, the rest is the rssh/rscp call. Every upload step is idempotent, so
# a step whose connection failed (exit 255, whether or not the command ran) is
# run again, SSH_POLL_SECONDS apart, until the deadline. No attempt starts at
# or after the deadline, no sleep runs past it, and each attempt's
# ConnectTimeout is cut to the time left. Any other failure fails the build.
# Setup, verify and seal are not idempotent and never go through here.
upload_step() {
  local deadline="$1" what="$2" rc left SSH_CONNECT_TIMEOUT="$SSH_CONNECT_TIMEOUT"
  shift 2
  while :; do
    left=$((deadline - SECONDS))
    # A dry run reaches no VM, so it has no deadline to miss.
    [ "$DRY_RUN" = 1 ] || [ "$left" -gt 0 ] || upload_give_up "$deadline" "$what"
    if [ "$left" -lt "$SSH_CONNECT_TIMEOUT" ] && [ "$left" -gt 0 ]; then
      SSH_CONNECT_TIMEOUT="$left"
    fi
    rc=0
    "$@" || rc=$?
    [ "$rc" -ne 0 ] || return 0
    [ "$rc" -eq 255 ] || die "payload upload: $what failed (exit $rc)"
    left=$((deadline - SECONDS))
    [ "$left" -gt 0 ] || upload_give_up "$deadline" "$what"
    [ "$left" -lt "$SSH_POLL_SECONDS" ] || left="$SSH_POLL_SECONDS"
    log "payload upload: $what lost its SSH connection (exit 255); retrying in ${left}s"
    run_bg sleep "$left"
  done
}

upload_give_up() {
  if [ "$1" -ge "$BUILD_EXPIRY_DEADLINE" ]; then
    die "payload upload: $2 stopped at the build's expiry ($BUILD_EXPIRES_UTC UTC, IMAGE_BUILD_TTL_MINUTES=$TTL_MINUTES), after which --reap may destroy the build VM; giving up"
  fi
  die "payload upload: $2 still lost its SSH connection (exit 255) after ${SSH_WAIT_SECONDS}s; giving up"
}

# remote_read <name> <placeholder> <linux command> <PowerShell command>: set
# <name> to what the command prints on the VM. A read changes nothing, so one
# whose connection failed (exit 255) is run again until SSH_WAIT_SECONDS have
# passed. Returns ssh's exit status.
remote_read() {
  local __read_name="$1" __read_placeholder="$2" __read_command="$3" __read_rc
  local __read_deadline=$((SECONDS + SSH_WAIT_SECONDS))
  if [ "$OS_FAMILY" = windows ]; then
    __read_command="powershell -NoProfile -ExecutionPolicy Bypass -Command \"$4\""
  fi
  while :; do
    __read_rc=0
    capture "$__read_name" query "$__read_placeholder" \
      ssh -n "${SSH_OPTS[@]}" -o "ConnectTimeout=$SSH_CONNECT_TIMEOUT" "$SSH_TARGET" "$__read_command" || __read_rc=$?
    if [ "$__read_rc" -ne 255 ] || [ "$SECONDS" -ge "$__read_deadline" ]; then
      break
    fi
    log "a read from $SSH_TARGET lost its SSH connection (exit 255); retrying in ${SSH_POLL_SECONDS}s"
    run_bg sleep "$SSH_POLL_SECONDS"
  done
  # Windows ends its lines with CR LF.
  printf -v "$__read_name" '%s' "${!__read_name//$'\r'/}"
  return "$__read_rc"
}

# Upload a directory's contents to /tmp/image-build (Linux) or C:\image-build
# (Windows), minus PAYLOAD_EXCLUDE, and the files INPUTS names, which no pattern
# excludes. Extracted as the SSH user, so the seal script can be copied in later.
# The retries of the steps stop at IMAGE_BUILD_SSH_WAIT_SECONDS or at the build's
# expiry, whichever comes first.
remote_upload() {
  local dir="$1" pattern excludes=() patterns=() deadline
  read -r -a patterns <<< "${PAYLOAD_EXCLUDE:-}"
  # ${a[@]+...} keeps an empty array legal under set -u on bash 3.2.
  for pattern in ${patterns[@]+"${patterns[@]}"}; do
    excludes+=("--exclude=$pattern")
  done
  mutate tar -C "$dir" -czf "$TMP_DIR/payload.tgz" ${excludes[@]+"${excludes[@]}"} .
  if [ -n "${INPUTS:-}" ]; then
    mutate tar -C "$TMP_DIR/inputs" -czf "$TMP_DIR/build-inputs.tgz" build-inputs
  fi
  deadline=$((SECONDS + SSH_WAIT_SECONDS))
  [ "$deadline" -le "$BUILD_EXPIRY_DEADLINE" ] || deadline="$BUILD_EXPIRY_DEADLINE"
  if [ "$OS_FAMILY" = linux ]; then
    upload_step "$deadline" "create /tmp/image-build" rssh "mkdir -p /tmp/image-build"
    if [ -n "${OUTPUTS:-}" ]; then
      upload_step "$deadline" "create build-outputs" rssh "mkdir -p -m 700 /tmp/image-build/build-outputs"
    fi
  else
    upload_step "$deadline" "create C:\\image-build" \
      remote_run 'New-Item -ItemType Directory -Force -Path C:\image-build | Out-Null'
    if [ -n "${OUTPUTS:-}" ]; then
      upload_step "$deadline" "create build-outputs" \
        remote_run 'New-Item -ItemType Directory -Force -Path C:\image-build\build-outputs | Out-Null'
    fi
  fi
  # Before the payload, which may hold a file with the name of this archive.
  if [ -n "${INPUTS:-}" ]; then
    upload_archive "$deadline" build-inputs.tgz
  fi
  upload_archive "$deadline" payload.tgz
}

# Copy archive $2 from the run's temporary directory into the payload directory,
# extract it there and remove it, all before deadline $1. Each step may be retried
# (upload_step), so the extract leaves the archive for a retry to find, and only
# the next step removes it.
upload_archive() {
  local deadline="$1" archive="$2"
  if [ "$OS_FAMILY" = linux ]; then
    upload_step "$deadline" "copy $archive" rscp "$TMP_DIR/$archive" "/tmp/image-build/$archive"
    upload_step "$deadline" "extract $archive" rssh "tar -xzf /tmp/image-build/$archive -C /tmp/image-build"
    upload_step "$deadline" "remove $archive" rssh "rm -f /tmp/image-build/$archive"
  else
    upload_step "$deadline" "copy $archive" rscp "$TMP_DIR/$archive" "C:/image-build/$archive"
    # Windows Server 2016 and older have no tar.exe: expand_payload.ps1 then
    # extracts the archive with .NET. It is removed with the archive.
    upload_step "$deadline" "copy expand_payload.ps1" \
      rscp "$SCRIPT_DIR/expand_payload.ps1" C:/image-build/expand_payload.ps1
    upload_step "$deadline" "extract $archive" \
      remote_run 'if (Get-Command tar.exe -ErrorAction SilentlyContinue) { tar.exe -xzf C:\image-build\'"$archive"' -C C:\image-build } else { & C:\image-build\expand_payload.ps1 -Archive C:\image-build\'"$archive"' -Destination C:\image-build }; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }'
    upload_step "$deadline" "remove $archive" \
      remote_run 'if (Test-Path C:\image-build\'"$archive"') { Remove-Item -Force C:\image-build\'"$archive"' }; if (Test-Path C:\image-build\expand_payload.ps1) { Remove-Item -Force C:\image-build\expand_payload.ps1 }'
  fi
}

# With LAB_VALUES=yes: install the per-deployment values receiver
# (guest/lab-values as /usr/local/sbin/lab-values, or guest/lab-values.ps1
# in C:\ProgramData\LabPlayground), after the payload upload and before
# setup, so a setup can put its hook next to it. The receiver travels as the
# stdin of the one SSH command that installs it: that command writes it into
# a directory it has just created under a random name, readable only by
# root (Linux) or SYSTEM and Administrators (Windows, the ACL set in the
# create call), runs its install, and removes the directory. No step leaves
# it at a path a guest user could know or claim in advance. The command is
# idempotent and retried like an upload step.
LAB_VALUES_INSTALL_LINUX='umask 077; d="$(mktemp -d)" || exit 1; rc=0; cat > "$d/lab-values" && bash "$d/lab-values" install || rc=$?; rm -rf -- "$d"; exit "$rc"'
# One line, no double quote: Windows OpenSSH hands it to cmd.exe.
LAB_VALUES_INSTALL_WINDOWS="$(cat <<'EOF'
$ErrorActionPreference = 'Stop'; $rc = 1; $d = $null; try { $t = [Console]::In.ReadToEnd(); $s = New-Object System.Security.AccessControl.DirectorySecurity; $s.SetSecurityDescriptorSddlForm('D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)'); $d = Join-Path $env:ProgramData ('image-build-' + [guid]::NewGuid().ToString('N')); [void][System.IO.Directory]::CreateDirectory($d, $s); $f = Join-Path $d 'lab-values.ps1'; [System.IO.File]::WriteAllText($f, $t); powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File $f -Install; $rc = $LASTEXITCODE } finally { if ($d -and (Test-Path -LiteralPath $d)) { Remove-Item -LiteralPath $d -Recurse -Force } }; exit $rc
EOF
)"
remote_install_lab_values() {
  local deadline=$((SECONDS + SSH_WAIT_SECONDS))
  [ "$deadline" -le "$BUILD_EXPIRY_DEADLINE" ] || deadline="$BUILD_EXPIRY_DEADLINE"
  if [ "$OS_FAMILY" = linux ]; then
    upload_step "$deadline" "install lab-values" \
      rssh_input "$SCRIPT_DIR/guest/lab-values" "sudo bash -c $(sq "$LAB_VALUES_INSTALL_LINUX")"
  else
    upload_step "$deadline" "install lab-values.ps1" \
      rssh_input "$SCRIPT_DIR/guest/lab-values.ps1" \
      "powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -Command \"$LAB_VALUES_INSTALL_WINDOWS\""
  fi
}

# Wait until SSH answers SSH_STABLE_PROBES times in a row, SSH_POLL_SECONDS
# apart; a failed probe starts the count again. $1 is the deadline (in
# $SECONDS), $2 the error if it passes first. One answer is not enough: on a
# Proxmox clone of base-ws2022, sshd (started by SetupComplete.cmd) answered
# once and then failed the next connection with exit 255 or a banner-exchange
# timeout, two or three times per build, all in the first seconds after boot.
# The same wait costs a Linux VM only the extra probes.
wait_stable_ssh() {
  local deadline="$1" why="$2" ok=0
  while :; do
    if run_bg ssh -n "${SSH_OPTS[@]}" -o "ConnectTimeout=$SSH_CONNECT_TIMEOUT" "$SSH_TARGET" "exit 0" \
        >/dev/null 2>&1; then
      ok=$((ok + 1))
      [ "$ok" -lt "$SSH_STABLE_PROBES" ] || break
    else
      [ "$ok" -eq 0 ] || log "SSH to $SSH_TARGET answered $ok time(s), then failed; counting again"
      ok=0
    fi
    [ "$SECONDS" -lt "$deadline" ] || die "$why"
    run_bg sleep "$SSH_POLL_SECONDS"
  done
  log "SSH to $SSH_TARGET answered $SSH_STABLE_PROBES times in a row"
}

wait_ssh() {
  local timeout="$1"
  if [ "$DRY_RUN" = 1 ]; then
    rssh "exit 0"
    return 0
  fi
  log "waiting up to ${timeout}s for SSH to $SSH_TARGET to answer $SSH_STABLE_PROBES times in a row"
  wait_stable_ssh $((SECONDS + timeout)) \
    "no stable SSH to $SSH_TARGET after ${timeout}s (needs $SSH_STABLE_PROBES answers in a row)"
}

# The command that prints the build VM's boot identity, which changes on
# every boot and only then: Linux's boot_id; on Windows, the creation time of
# the System process (PID 4) as a UTC FILETIME. The kernel records it once,
# when it starts, and nothing rewrites it. Measured on Windows Server 2022,
# unpatched and fully updated: the same value through clock steps of 90 s and
# an hour, a clock slewed 20-30 s fast, time zone changes and the shutdown
# after Restart-Computer; a new value after every reboot; readable at the
# first SSH answer of a boot. Get-Process needs neither WMI nor the event log,
# which a setup may clear. LastBootUpTime is no boot identity: on a domain
# controller build it read one second later right after the reboot command,
# in the boot that was going down, and the build took that for the reboot.
boot_id_command() {
  if [ "$OS_FAMILY" = linux ]; then
    printf '%s' 'cat /proc/sys/kernel/random/boot_id'
  else
    printf '%s' 'powershell -NoProfile -ExecutionPolicy Bypass -Command "(Get-Process -Id 4).StartTime.ToFileTimeUtc()"'
  fi
}

# Set BOOT_ID to the boot ID; non-zero if SSH fails or the answer is not one
# word.
read_boot_id() {
  capture BOOT_ID query boot-id-dry-run ssh -n "${SSH_OPTS[@]}" -o "ConnectTimeout=$SSH_CONNECT_TIMEOUT" \
    "$SSH_TARGET" "$(boot_id_command)" || { BOOT_ID=""; return 1; }
  BOOT_ID="${BOOT_ID//$'\r'/}"
  [[ "$BOOT_ID" =~ ^[A-Za-z0-9.:-]+$ ]] || { BOOT_ID=""; return 1; }
}

# Set BOOT_ID to the boot ID, retrying SSH_POLL_SECONDS apart until
# SSH_WAIT_SECONDS have passed. SSH answering is not enough. Measured on a
# Windows Server 2022 build, when the boot ID still came from WMI: right after
# the reboot that follows updates, SSH answered 3 times in a row and the next
# boot-ID read failed, because WMI was not ready yet. Each attempt and each
# sleep runs in this shell, so a signal is handled while either is in flight.
read_boot_id_waiting() {
  local deadline=$((SECONDS + SSH_WAIT_SECONDS)) attempt=1
  until read_boot_id; do
    if [ "$SECONDS" -ge "$deadline" ]; then
      die "cannot read the boot ID of $SSH_TARGET ($attempt attempts over ${SSH_WAIT_SECONDS}s)"
    fi
    log "cannot read the boot ID of $SSH_TARGET (attempt $attempt); retrying in ${SSH_POLL_SECONDS}s"
    attempt=$((attempt + 1))
    run_bg sleep "$SSH_POLL_SECONDS"
  done
}

# The reboot a setup asks for with exit 100. Started in the background, so
# the SSH call returns before the VM goes down.
reboot_command() {
  if [ "$OS_FAMILY" = linux ]; then
    printf '%s' 'nohup sudo systemctl reboot >/dev/null 2>&1 </dev/null &'
  else
    printf '%s' 'powershell -NoProfile -ExecutionPolicy Bypass -Command "Restart-Computer -Force"'
  fi
}

reboot_vm() {
  local rc=0
  if declare -F backend_reboot >/dev/null; then
    backend_reboot
    return 0
  fi
  rssh "$(reboot_command)" || rc=$?
  # 255: the session was cut as the VM went down.
  case "$rc" in
    0|255) ;;
    *) die "the reboot command failed on $SSH_TARGET (ssh exit $rc)" ;;
  esac
}

# Wait until SSH answers with a boot ID other than $1: the VM went down and
# came back. A VM still on its way down answers, with its old boot ID, so an
# answer alone proves nothing. Then wait, within the same deadline, for SSH to
# answer SSH_STABLE_PROBES times in a row: a freshly booted Windows VM can
# answer once and drop the next connection (see wait_stable_ssh). $2 is the
# error if no new boot shows up.
wait_new_boot() {
  local before="$1" why="$2" deadline now
  deadline=$((SECONDS + SSH_WAIT_SECONDS))
  log "waiting up to ${SSH_WAIT_SECONDS}s for $SSH_TARGET to answer with a new boot ID"
  while :; do
    if read_boot_id 2>/dev/null; then now="$BOOT_ID"; else now=""; fi
    if [ -n "$now" ] && [ "$now" != "$before" ]; then
      log "the VM rebooted (boot ID $before -> $now)"
      break
    fi
    if [ "$SECONDS" -ge "$deadline" ]; then
      die "$why (boot ID still '${now:-unreadable}', was '$before', after ${SSH_WAIT_SECONDS}s)"
    fi
    run_bg sleep "$SSH_POLL_SECONDS"
  done
  wait_stable_ssh "$deadline" \
    "the VM came back (boot ID $now) but SSH did not answer $SSH_STABLE_PROBES times in a row within ${SSH_WAIT_SECONDS}s"
}

# Ubuntu empties /tmp at boot, so a setup that rebooted the VM took the
# payload with it. Upload it again before the next pass or verify.
ensure_payload() {
  local rc=0
  [ "$OS_FAMILY" = linux ] || return 0
  rssh "test -d /tmp/image-build" || rc=$?
  case "$rc" in
    0) ;;
    1) log "/tmp/image-build is gone (a reboot clears /tmp); uploading the payload again"
       remote_upload "$PAYLOAD_PATH" ;;
    *) die "cannot check /tmp/image-build on $SSH_TARGET (ssh exit $rc)" ;;
  esac
}

# Called under `||`, where errexit is off: every step chains explicitly.
# With LAB_VALUES=yes the seal also checks the values receiver's installation.
remote_seal() {
  if [ "$OS_FAMILY" = linux ]; then
    local lab_values=""
    if [ "$LAB_VALUES" = yes ]; then lab_values=" lab-values"; fi
    rscp "$SCRIPT_DIR/seal_linux.sh" /tmp/image-build/seal_linux.sh || return
    rssh "sudo bash /tmp/image-build/seal_linux.sh $KEEP_SSH$lab_values"
  else
    local keep="" lab_values=""
    if [ "$KEEP_SSH" = yes ]; then keep=" -KeepSsh"; fi
    if [ "$LAB_VALUES" = yes ]; then lab_values=" -LabValues"; fi
    rscp "$SCRIPT_DIR/seal_windows.ps1" C:/image-build/seal_windows.ps1 || return
    rssh "powershell -NoProfile -ExecutionPolicy Bypass -File C:\\image-build\\seal_windows.ps1$keep$lab_values"
  fi
}

# --- proof ---------------------------------------------------------------------

# read_host_keys <name>: set <name> to the VM's public SSH host keys, one
# "<type> <key>" per line. The comment is left out: it names the host, which
# can differ where the key does not.
read_host_keys() {
  local __host_keys
  remote_read __host_keys "ssh-ed25519 $RUN_ID" 'cat /etc/ssh/ssh_host_*_key.pub' \
    'Get-Content C:\ProgramData\ssh\ssh_host_*_key.pub' \
    || die "cannot read the SSH host keys of $SSH_TARGET"
  __host_keys="$(awk 'NF >= 2 { print $1, $2 }' <<<"$__host_keys")"
  [ -n "$__host_keys" ] || die "$SSH_TARGET has no SSH host keys"
  printf -v "$1" '%s' "$__host_keys"
}

# Write the guest script that opens a copy of the image to file $1, with its
# arguments filled in: backends hand it to a platform that runs a script as
# text and takes no arguments for it. The build's key goes in as the key itself:
# its comment is optional, and a copy of the key may have lost it.
write_open_script() {
  local key keep=""
  key="$(<"$TMP_DIR/key.pub")"
  if [ "$OS_FAMILY" = linux ]; then
    {
      printf '#!/usr/bin/env bash\nset -- %s %s %s\n' "$(sq "$BUILD_KEY")" "$KEEP_SSH" "$(sq "$key")"
      cat "$SCRIPT_DIR/proof_open_linux.sh"
    } >"$1"
  else
    if [ "$KEEP_SSH" = yes ]; then keep=" -KeepSsh"; fi
    {
      printf '& {\n'
      cat "$SCRIPT_DIR/proof_open_windows.ps1"
      printf "} -BuildKey '%s'%s -PublicKey '%s'\n" "$BUILD_KEY" "$keep" "$key"
    } >"$1"
  fi
}

# Stop unless the open script found the copy clean.
check_leftovers() {
  local result
  remote_read result ok 'sudo cat /run/image-proof/result' 'Get-Content C:\ProgramData\image-proof\result.txt' \
    || die "cannot read what the copy of the image was found to carry"
  case "$result" in
    ok) ;;
    failed$'\n'?*)
      result="${result#*$'\n'}"
      die "the saved image carries what it should not: ${result//$'\n'/; }" ;;
    *) die "the copy of the image has no result to read (got '$result')" ;;
  esac
}

# Stop if this VM presents a host key an earlier VM of this build had, then
# remember its keys for the next one.
check_host_keys() {
  local host_keys line
  read_host_keys host_keys
  while IFS= read -r line; do
    if grep -qxF -- "$line" <<<"$SEEN_HOST_KEYS"; then
      die "the copy of the image has the same SSH host key as an earlier VM of this build (${line%% *}): every VM made from the image would share it"
    fi
  done <<<"$host_keys"
  SEEN_HOST_KEYS+=$'\n'"$host_keys"
}

# prove_image <image_ref> <verify|boot>: start a VM from the saved image, check
# it, and destroy it. Call it as a plain statement, like the backend functions.
prove_image() {
  local ref="$1" mode="$2" rc=0
  step "proof of $ref: start VM"
  new_run_id
  new_run_key
  write_open_script "$TMP_DIR/proof-open"
  log "proof ($mode) of $ref: run $RUN_ID (expires $BUILD_EXPIRES_UTC UTC)"
  BUILD_SSH_HOST=""
  BUILD_SSH_USER=""
  BUILD_SSH_JUMP=""
  # From here on the exit trap has a VM to destroy again.
  DESTROYED=0
  backend_prove_start "$RUN_ID" "$ref" "$TMP_DIR/key.pub" "$TMP_DIR/proof-open"
  ssh_setup
  log "proof VM ${BUILD_VM_ID:-?} at $SSH_TARGET${BUILD_SSH_JUMP:+ via $BUILD_SSH_JUMP}"

  step "proof of $ref: wait for SSH"
  wait_ssh "$SSH_WAIT_SECONDS"
  KEEPABLE=1
  step "proof of $ref: leftovers"
  check_leftovers
  step "proof of $ref: host keys"
  check_host_keys

  if [ "$mode" = verify ]; then
    step "proof of $ref: upload payload"
    remote_upload "$PAYLOAD_PATH"
    step "proof of $ref: $PROOF_SCRIPT"
    log "proof script: $PROOF_SCRIPT"
    remote_script "$PROOF_SCRIPT" || rc=$?
    [ "$rc" -eq 0 ] || die "the proof script failed in a copy of the saved image (exit $rc)"
  fi

  step "proof of $ref: destroy VM"
  KEEPABLE=0
  destroy_vm
  log "proof ($mode) of $ref passed"
}

# --- passing files between builds ------------------------------------------------

# check_file_list <key>: stop unless the value of recipe key <key> is a list of
# file names that are safe in a shell and a PowerShell command, and different
# from each other on a file system that ignores case. Leaves one space between
# them, so that `for name in $OUTPUTS` is safe.
check_file_list() {
  local key="$1" name lower seen=" " names=()
  IFS=$' \t\n' read -r -d '' -a names <<<"${!key}" || true
  [ "${#names[@]}" -gt 0 ] || config_error "$key names no file"
  for name in "${names[@]}"; do
    # Windows drops a dot at the end of a name.
    [[ "$name" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ && "$name" != *. ]] \
      || config_error "$key may hold only file names, of letters, digits and ._- , starting with a letter or digit and not ending with a dot (got '$name')"
    lower="$(printf '%s' "$name" | tr 'A-Z' 'a-z')"
    [ "$lower" != image ] || config_error "$key may not name '$name': the builder writes a file IMAGE itself"
    [[ "$seen" != *" $lower "* ]] || config_error "$key names '$name' twice"
    seen+="$lower "
  done
  printf -v "$key" '%s' "${names[*]}"
}

# Stop if the payload has something where the builder puts these files.
check_payload_names() {
  local found
  found="$(find "$PAYLOAD_PATH" -mindepth 1 -maxdepth 1 \( -iname build-inputs -o -iname build-outputs \))"
  [ -z "$found" ] \
    || config_error "the payload may not hold $PAYLOAD_DIR/${found##*/}: the builder makes build-inputs and build-outputs itself"
}

# Copy what INPUTS names from INPUTS_DIR to the run's temporary directory, from
# where every upload takes it: the directory may change or go away during a build.
# A symlink to it is followed once, so that one switched meanwhile cannot mix the
# files of two.
# Stop unless a finished build of INPUTS_FROM on this backend wrote the directory,
# and every file is whole.
read_inputs() {
  local dir written image name file copy size
  local pattern=$'^image=([a-z0-9-]+)\nbackend=([a-z0-9_-]+)\ncommit=[0-9a-f]{7}(-dirty)?$'
  dir="$(CDPATH= cd -P -- "$INPUTS_DIR" 2>/dev/null && pwd -P)" \
    || config_error "--inputs $INPUTS_DIR is not a directory that can be read"
  if [ ! -f "$dir/IMAGE" ] || [ -L "$dir/IMAGE" ]; then
    config_error "--inputs $dir has no IMAGE file, so it is not the --outputs directory of a build that finished"
  fi
  written="$(head -c 1024 <"$dir/IMAGE")" || config_error "--inputs: cannot read $dir/IMAGE"
  [[ "$written" =~ $pattern ]] || config_error "--inputs: $dir/IMAGE is not what a build writes"
  image="${BASH_REMATCH[1]}"
  [ "${BASH_REMATCH[2]}" = "$BACKEND_ARG" ] \
    || config_error "--inputs $dir is from image $image on ${BASH_REMATCH[2]}, not on $BACKEND_ARG"
  if [[ "$image" != "$INPUTS_FROM"-* ]] || ! [[ "${image#"$INPUTS_FROM"-}" =~ ^[0-9a-f]{7}-[0-9]{12}$ ]]; then
    config_error "--inputs $dir is from image $image, not from an image of $INPUTS_FROM (INPUTS_FROM)"
  fi
  log "inputs from $image"
  make_tmp_dir
  # The archive's file comes first, and tar keeps its mode; so does the copy on the VM.
  (umask 077; mkdir -p "$TMP_DIR/inputs/build-inputs"; : >"$TMP_DIR/build-inputs.tgz")
  for name in $INPUTS; do
    file="$dir/$name"
    copy="$TMP_DIR/inputs/build-inputs/$name"
    if [ ! -e "$file" ] && [ ! -L "$file" ]; then
      config_error "--inputs: $file is missing"
    fi
    if [ ! -f "$file" ] || [ -L "$file" ]; then
      config_error "--inputs: $file is not a regular file"
    fi
    # One byte more than allowed tells a file that is too large, whatever its size.
    (umask 077; head -c "$((HANDOVER_MAX_BYTES + 1))" <"$file" >"$copy") || config_error "--inputs: cannot read $file"
    size="$(($(wc -c <"$copy")))"
    [ "$size" -gt 0 ] || config_error "--inputs: $file is empty"
    [ "$size" -le "$HANDOVER_MAX_BYTES" ] || config_error "--inputs: $file is larger than $HANDOVER_MAX_BYTES bytes"
    log "input $name: $size bytes"
  done
}

# Make OUTPUTS_DIR absolute, without symlinks, and stop unless this build can
# create it. In the recipe's repo it would make the repo dirty, and its files
# could end up in a commit.
check_outputs_dir() {
  local dir="$OUTPUTS_DIR" parent=. root
  while [[ "$dir" == ?*/ ]]; do dir="${dir%/}"; done
  if [ -e "$dir" ] || [ -L "$dir" ]; then
    config_error "--outputs $dir exists; name a directory that the build can create"
  fi
  if [[ "$dir" == */* ]]; then
    parent="${dir%/*}/"
  fi
  parent="$(CDPATH= cd -P -- "$parent" 2>/dev/null && pwd -P)" \
    || config_error "--outputs $dir: the directory it would be in does not exist"
  if [ ! -w "$parent" ] || [ ! -x "$parent" ]; then
    config_error "--outputs $dir: $parent is not writable"
  fi
  root="$(CDPATH= cd -P -- "$REPO_ROOT" && pwd -P)"
  if [[ "$parent/" == "${root%/}/"* ]]; then
    config_error "--outputs $dir is inside the recipe's repo $root; the files may be secret, and would make the repo dirty"
  fi
  OUTPUTS_DIR="${parent%/}/${dir##*/}"
}

# What reads one file on the VM: it prints the size, then the content in base64,
# between two lines that carry the run ID. Whatever else a profile or a banner
# prints is outside of them. The size is checked before anything is read.
OUTPUT_READ_LINUX='set -eu; d=/tmp/image-build/build-outputs; f="$d/@NAME@"; no() { echo "build-outputs/@NAME@ $1" >&2; exit 1; }; if [ -L "$d" ] || [ -L "$f" ]; then no "is, or is in, a symbolic link"; fi; [ -e "$f" ] || no "is missing"; [ -f "$f" ] || no "is not a regular file"; size="$(stat -c %s "$f")"; [ "$size" -gt 0 ] || no "is empty"; [ "$size" -le @MAX@ ] || no "is larger than @MAX@ bytes"; printf "\n%s begin %s\n" "@MARK@" "$size"; base64 "$f"; printf "\n%s end\n" "@MARK@"'
# One line, no double quote and no percent sign: cmd.exe gets it first.
OUTPUT_READ_WINDOWS="$(cat <<'EOF'
$ErrorActionPreference = 'Stop'; try { $d = Get-Item -LiteralPath 'C:\image-build\build-outputs' -Force; $f = Get-Item -LiteralPath 'C:\image-build\build-outputs\@NAME@' -Force; if (($d.Attributes -bor $f.Attributes) -band [System.IO.FileAttributes]::ReparsePoint) { throw 'it is, or is in, a symbolic link or a junction' }; if ($f -isnot [System.IO.FileInfo]) { throw 'it is not a regular file' }; if ($f.Length -eq 0) { throw 'it is empty' }; if ($f.Length -gt @MAX@) { throw 'it is larger than @MAX@ bytes' }; $b = [System.IO.File]::ReadAllBytes($f.FullName); $o = [Console]::Out; $o.WriteLine(); $o.WriteLine('@MARK@ begin ' + $b.Length); $o.WriteLine([Convert]::ToBase64String($b)); $o.WriteLine('@MARK@ end') } catch { [Console]::Error.WriteLine('build-outputs\@NAME@: ' + $_.Exception.Message); exit 1 }
EOF
)"

# Read what OUTPUTS names from the VM into the run's temporary directory.
read_outputs() {
  local name answer size copy command mark="image-build-output $RUN_ID"
  # A proof has a run ID of its own.
  OUTPUTS_ELSEWHERE="$OUTPUTS_DIR.$RUN_ID"
  (umask 077; mkdir "$TMP_DIR/outputs")
  for name in $OUTPUTS; do
    command="$OUTPUT_READ_LINUX"
    [ "$OS_FAMILY" = linux ] || command="$OUTPUT_READ_WINDOWS"
    command="${command//@NAME@/$name}"
    command="${command//@MARK@/$mark}"
    command="${command//@MAX@/$HANDOVER_MAX_BYTES}"
    remote_read answer "" "sudo bash -c $(sq "$command")" "$command" \
      || die "cannot read the output $name from the VM (see above); the image is not saved"
    [ "$DRY_RUN" = 0 ] || continue
    copy="$TMP_DIR/outputs/$name"
    size="$(printf '%s\n' "$answer" | awk -v begin="$mark begin " 'index($0, begin) == 1 && size == "" { size = $NF } END { print size }')"
    if ! decode_output "$mark" "$copy" <<<"$answer" || [ "$(($(wc -c <"$copy")))" != "$size" ]; then
      die "the output $name did not arrive whole; the image is not saved"
    fi
    # It may have grown since the VM checked it.
    [ "$size" -le "$HANDOVER_MAX_BYTES" ] || die "the output $name is larger than $HANDOVER_MAX_BYTES bytes; the image is not saved"
    log "output $name: $size bytes"
  done
}

# decode_output <mark> <file>: write the content that stdin has between its two
# lines to <file>. Fails if one of them is missing.
decode_output() (
  umask 077
  awk -v begin="$1 begin " -v end="$1 end" '
    state == 1 && $0 == end { state = 2 }
    state == 1 { print }
    state == 0 && index($0, begin) == 1 { state = 1 }
    END { exit state != 2 }' | base64 --decode >"$2"
)

# Create directory $1 and write the files and IMAGE to it. Returns 3 if it cannot
# be created. Any other failure, and a signal, removes what this wrote. Runs in a
# child, which the exit trap stops with TERM: that only sets a flag here.
write_outputs() {
  local dir="$1" name stopped=0
  trap 'stopped=1' HUP INT TERM
  umask 077
  # The signal must not hide whether this made the directory.
  (trap '' HUP INT TERM; exec mkdir -m 700 "$dir") || return 3
  # The chmod is for a parent whose default ACL gives new files to others,
  # whatever the umask.
  for name in $OUTPUTS; do
    [ "$stopped" = 0 ] && cat <"$TMP_DIR/outputs/$name" >"$dir/$name" && chmod 600 "$dir/$name" || stopped=1
  done
  if [ "$stopped" = 0 ] \
      && printf 'image=%s\nbackend=%s\ncommit=%s\n' "$IMAGE_NAME" "$BACKEND" "$IMAGE_BUILD_COMMIT" >"$dir/.image" \
      && chmod 600 "$dir/.image" && mv "$dir/.image" "$dir/IMAGE" && [ "$stopped" = 0 ]; then
    return 0
  fi
  # IMAGE first: it says that the rest is whole.
  rm -f "$dir/IMAGE" "$dir/.image"
  for name in $OUTPUTS; do
    rm -f "$dir/$name"
  done
  rmdir "$dir"
  return 1
}

# Write the outputs of an image that is good, to OUTPUTS_DIR, or beside it if
# that cannot be created: something may be there since the build looked. Returns
# non-zero unless they are in OUTPUTS_DIR. For at most OUTPUTS_IO_SECONDS per
# directory: the file system may have stopped answering.
publish_outputs() {
  local dir
  if [ "$DRY_RUN" = 1 ]; then
    printf 'DRY-RUN: write %s to %s, then %s/IMAGE\n' "$OUTPUTS" "$OUTPUTS_DIR" "$OUTPUTS_DIR" >&2
    return 0
  fi
  for dir in "$OUTPUTS_DIR" "$OUTPUTS_ELSEWHERE"; do
    write_outputs "$dir" &
    CHILD_PID=$!
    bounded_wait "$CHILD_PID" "$OUTPUTS_IO_SECONDS"
    CHILD_PID=""
    [ "$BOUNDED_RC" -eq 3 ] || break
  done
  if [ "$BOUNDED_RC" -ne 0 ]; then
    log "image $IMAGE_ID is good, but it has no usable outputs: they could not be written to $dir"
    return 1
  fi
  log "outputs: $dir"
  if [ "$dir" != "$OUTPUTS_DIR" ]; then
    log "image $IMAGE_ID is good, but its outputs are not in $OUTPUTS_DIR, which this build could not create"
    return 1
  fi
}

# --- cleanup -----------------------------------------------------------------

# A line from the cleanup. The signal that stopped the build may also have
# killed whatever reads stderr (a `tee`, a pipe into a log). SIGPIPE is
# ignored in the cleanup, so a write to that pipe fails instead of killing the
# shell; stderr then moves to /dev/null, so the destroy and every tool it runs
# (an SSH session relaying a remote command's output) write nowhere instead of
# failing on the dead pipe.
cleanup_log() {
  CLEANUP_TEXT+="[image-build] $*"$'\n'
  if ! log "$@"; then
    STDERR_GONE=1
    exec 2>/dev/null
  fi
}

# Kill process $2 and everything under it with signal $1, children first (a
# child whose parent is gone can no longer be found). pgrep is checked at
# startup, before anything is created.
kill_tree() {
  local child
  for child in $(pgrep -P "$2" 2>/dev/null); do
    kill_tree "$1" "$child"
  done
  kill "-$1" "$2" 2>/dev/null
}

# Wait for background process $1 for at most $2 seconds; past that, a watchdog
# kills it and everything under it with SIGKILL (it may ignore TERM, as every
# process the cleanup starts does). Leaves its exit status in BOUNDED_RC, and
# BOUNDED_TIMED_OUT=1 if the watchdog killed it. A signal can interrupt the
# wait; the exit trap then stops the watchdog, which must not outlive it.
BOUNDED_RC=0
BOUNDED_TIMED_OUT=0
bounded_wait() {
  local pid="$1" end=$((SECONDS + $2))
  (
    # A process already gone must not stop the watchdog half-way.
    set +e
    while [ "$SECONDS" -lt "$end" ]; do sleep 1; done
    kill_tree KILL "$pid"
  ) &
  WATCHDOG_PID=$!
  BOUNDED_RC=0
  wait "$pid" 2>/dev/null || BOUNDED_RC=$?
  kill_tree KILL "$WATCHDOG_PID" || true
  wait "$WATCHDOG_PID" 2>/dev/null || true
  WATCHDOG_PID=""
  # By the clock, not by the watchdog's exit status: its target can be gone,
  # and the watchdog itself killed just above, before it has finished.
  BOUNDED_TIMED_OUT=0
  if [ "$SECONDS" -ge "$end" ] && [ "$BOUNDED_RC" -ne 0 ]; then
    BOUNDED_TIMED_OUT=1
  fi
}

# Run a backend function in a child, for at most DESTROY_TIMEOUT_SECONDS.
# Leaves the outcome in BOUNDED_RC and BOUNDED_TIMED_OUT.
bounded_backend() {
  strict "$@" &
  CHILD_PID=$!
  bounded_wait "$CHILD_PID" "$DESTROY_TIMEOUT_SECONDS"
  CHILD_PID=""
}

# Destroy the build VM, at the end of a build or from the exit trap.
# DESTROYED=1 only if it succeeded.
bounded_destroy() {
  bounded_backend backend_destroy
  if [ "$BOUNDED_RC" -eq 0 ]; then
    DESTROYED=1
  fi
}

# Destroy the build or proof VM as a step of the build. The trap tries a destroy
# that failed here once more, and reports it if it fails again.
destroy_vm() {
  bounded_destroy
  if [ "$BOUNDED_TIMED_OUT" = 1 ]; then
    die "the destroy of build VM ${BUILD_VM_ID:-?} did not finish within ${DESTROY_TIMEOUT_SECONDS}s and was killed; trying once more"
  elif [ "$DESTROYED" = 0 ]; then
    die "the destroy of build VM ${BUILD_VM_ID:-?} failed (exit $BOUNDED_RC); trying once more"
  fi
  # The backend cleared it in the child only.
  BUILD_VM_ID=""
}

# Leave the VM running for --keep-on-failure: move its key out of the temporary
# directory, to where the operator finds it, and say how to log in. The VM is kept
# (KEPT_DIR is set) only once all of that has been written to stderr. If the key
# cannot be stored or nobody reads stderr, this fails and leaves no key behind:
# the VM has to go, because nobody could log in to it, or would know of it.
KEPT_DIR=""
keep_vm() {
  local parent="${HOME:-}/.image-build/kept" dir notice
  dir="$parent/$RUN_ID"
  cleanup_log "to be kept (--keep-on-failure): VM $BUILD_VM_ID; seeing whether it still answers over SSH"
  # Not -p for the run's own directory: one that is there is not this run's.
  if [ -z "${HOME:-}" ] || ! (umask 077; mkdir -p "$parent" && mkdir "$dir"); then
    cleanup_log "WARNING: could not keep the key of VM $BUILD_VM_ID in $dir, so the VM is not kept either"
    return 1
  fi
  if ! chmod 700 "$dir" || ! mv "$TMP_DIR/key" "$dir/key" || ! chmod 600 "$dir/key"; then
    rm -rf "$dir"
    cleanup_log "WARNING: could not keep the key of VM $BUILD_VM_ID in $dir, so the VM is not kept either"
    return 1
  fi
  # The value of its -i, see ssh_setup.
  SSH_OPTS[1]="$dir/key"
  ssh -n "${SSH_OPTS[@]}" -o "ConnectTimeout=$SSH_CONNECT_TIMEOUT" "$SSH_TARGET" "exit 0" >/dev/null 2>&1 &
  bounded_wait "$!" "$KEEP_PROBE_SECONDS"
  notice="$(kept_notice "$dir" "$BOUNDED_RC")"
  if [ "$STDERR_GONE" = 1 ] || ! printf '%s\n' "$notice" >&2; then
    rm -rf "$dir"
    cleanup_log "nobody reads stderr, so VM $BUILD_VM_ID is not kept"
    return 1
  fi
  CLEANUP_TEXT+="$notice"$'\n'
  KEPT_DIR="$dir"
}

# How to log in to the VM whose key is in $1, and when and how it goes away. The
# SSH command is the one the build used, with the key where it is now; $2 is what
# it exited with just before.
kept_notice() {
  local name path login reap="" expires="$BUILD_EXPIRES_UTC" lines
  login="  ssh$(printf ' %q' "${SSH_OPTS[@]}" "$SSH_TARGET")"
  # What the reap needs from this build's environment, wherever it is run.
  for name in IMAGE_BUILD_CONFIG IMAGE_BUILD_BACKENDS_DIR; do
    path="${!name:-}"
    if [ -n "$path" ]; then
      [[ "$path" == /* ]] || path="$PWD/$path"
      reap+="$name=$(printf '%q' "$path") "
    fi
  done
  reap+="$(printf '%q --reap %q' "$SCRIPT_DIR/$PROG" "$BACKEND")"
  if [ "$2" -eq 0 ]; then
    lines=("VM $BUILD_VM_ID is kept. To log in:" "$login")
  else
    lines=("VM $BUILD_VM_ID is kept, but SSH to it does not answer. Look at it on the console of its platform ($BACKEND). Should SSH come back:" "$login")
  fi
  if [ "$CANDIDATE" = 1 ] && [ -n "$IMAGE_ID" ]; then
    lines+=("It runs a copy of image $IMAGE_NAME, which is kept too, marked as failed (see below).")
  fi
  lines+=("It expires at ${expires:0:4}-${expires:4:2}-${expires:6:2} ${expires:8:2}:${expires:10:2} UTC. This destroys it after that:"
          "  $reap"
          "Its key stays until you delete it: rm -r $(printf '%q' "$1")")
  printf '[image-build] %s\n' "${lines[@]}"
}

# One row of the table below: $1 seconds, $2 what they were spent on.
timing_row() {
  cleanup_log "$(printf '  %d:%02d:%02d  %s' $(($1 / 3600)) $(($1 / 60 % 60)) $(($1 % 60)) "$2")"
}

# How long each step took. The last one ended at $1 (in $SECONDS), when the exit
# trap began; $2 is the exit code.
print_timings() {
  local i end last=$((${#STEP_NAMES[@]} - 1)) name
  [ "$last" -ge 0 ] || return 0
  cleanup_log "time per step (h:mm:ss):"
  for ((i = 0; i <= last; i++)); do
    name="${STEP_NAMES[i]}"
    if [ "$i" -lt "$last" ]; then
      end="${STEP_STARTS[i + 1]}"
    else
      end="$1"
      [ "$2" -eq 0 ] || name+=" (failed)"
    fi
    timing_row $((end - STEP_STARTS[i])) "$name"
  done
  if [ "$SECONDS" -gt "$1" ]; then
    timing_row $((SECONDS - $1)) "cleanup"
  fi
  timing_row "$SECONDS" "total"
}

# Finish the log: wait for what the build wrote, then append what LOG_FILE does
# not have yet, and the cleanup's lines. It comes last and every wait is bounded,
# so a log that cannot be written costs seconds, and never the cleanup.
stop_log() {
  [ "$LOG_ON" = 1 ] || return 0
  if [ -n "$LOG_TEE_PID" ]; then
    # It ends once nothing has the pipe open. Something that outlived its kill may.
    bounded_wait "$LOG_TEE_PID" "$LOG_STOP_SECONDS"
  fi
  if [ -n "$LOG_COPY_PID" ]; then
    kill_tree TERM "$LOG_COPY_PID"
    bounded_wait "$LOG_COPY_PID" "$LOG_STOP_SECONDS"
  fi
  finish_log 2>/dev/null &
  bounded_wait "$!" "$LOG_STOP_SECONDS"
  if [ "$BOUNDED_RC" -ne 0 ]; then
    log "WARNING: $LOG_FILE is not complete: it could not be written to the end"
  fi
}

# By size: copy_log may have been stopped anywhere.
finish_log() {
  local have
  have="$(wc -c <"$LOG_FILE")" \
    && tail -c "+$((have + 1))" <&5 >>"$LOG_FILE" \
    && printf '%s' "$CLEANUP_TEXT" >>"$LOG_FILE"
}

# The EXIT trap, entered at most once. Further signals are ignored from here
# on (a tool the destroy runs inherits that), so a second TERM, an INT or a
# HUP cannot cut the destroy short; instead every wait here is bounded. In
# order: the in-flight child gets TERM and, after CHILD_STOP_SECONDS, KILL;
# the run's temporary directory (build key, payload archive) is removed,
# whatever happened to the child (no backend_destroy needs it); the destroy
# runs for at most DESTROY_TIMEOUT_SECONDS; an image that was being saved or
# proven is marked as failed, within the same bound. With --keep-on-failure, a
# failure that is no signal may leave the VM, and its key, instead (keep_vm).
# All of it writes to the original stderr, as in a build without a log, so that
# the log can hold up none of it; stop_log adds the cleanup's lines at the end.
cleanup() {
  local rc=$? trap_start=$SECONDS
  trap '' INT TERM HUP PIPE
  trap - EXIT
  set +e
  if [ "$LOG_ON" = 1 ]; then
    exec 2>&4
  fi
  if [ -n "$WATCHDOG_PID" ]; then
    # TERM, which this one does not ignore: bash reports a KILLed job.
    kill_tree TERM "$WATCHDOG_PID"
    WATCHDOG_PID=""
  fi
  if [ -n "$CHILD_PID" ]; then
    # A signal to the whole process group (Ctrl-C) has often ended the command
    # already. Bash can lose that exit when it arrives with the signal, and a
    # `wait` for it then blocks for the whole bound: wait only if it is there.
    if kill_tree TERM "$CHILD_PID"; then
      bounded_wait "$CHILD_PID" "$CHILD_STOP_SECONDS"
      [ "$BOUNDED_TIMED_OUT" = 1 ] \
        && cleanup_log "the running command ignored TERM for ${CHILD_STOP_SECONDS}s; killed it"
    fi
    CHILD_PID=""
  fi
  case "$rc" in
    0|1|2|129|130|143) ;;
    *) rc=1 ;;
  esac
  # 2 means the core rejected the input before the build began. Past that, a
  # 2 (from a backend, or a tool it ran) is a build failure.
  if [ "$rc" -eq 2 ] && [ "$STEP" != startup ]; then
    rc=1
  fi
  # A dry run has no VM to keep.
  if [ "$KEEP_ON_FAILURE" = 1 ] && [ "$KEEPABLE" = 1 ] && [ "$rc" -eq 1 ] && [ "$DRY_RUN" = 0 ]; then
    keep_vm
  fi
  [ -n "$TMP_DIR" ] && rm -rf "$TMP_DIR"
  TMP_DIR=""
  if [ "$STARTED" = 1 ] && [ "$DESTROYED" = 0 ] && [ -z "$KEPT_DIR" ]; then
    cleanup_log "destroying build VM ${BUILD_VM_ID:-(none recorded)}"
    bounded_destroy
    if [ "$BOUNDED_TIMED_OUT" = 1 ]; then
      cleanup_log "ERROR: the destroy did not finish within ${DESTROY_TIMEOUT_SECONDS}s and was killed. Destroy it by hand: $BACKEND build VM ${BUILD_VM_ID:-(none recorded; find it by tag image-build=$RUN_ID)}"
      [ "$rc" -eq 0 ] && rc=1
    elif [ "$DESTROYED" = 0 ]; then
      cleanup_log "WARNING: could not destroy build VM ${BUILD_VM_ID:-?}; run: $PROG --reap $BACKEND"
      [ "$rc" -eq 0 ] && rc=1
    fi
  fi
  if [ "$UNDECIDED" = 1 ]; then
    cleanup_log "image $IMAGE_NAME is not accepted; marking what was saved as failed"
    bounded_backend backend_reject "$IMAGE_NAME" "$STEP"
    if [ "$BOUNDED_RC" -ne 0 ]; then
      cleanup_log "WARNING: could not mark image $IMAGE_NAME as failed; do not use it, and delete it by hand"
    fi
  fi
  print_timings "$trap_start" "$rc"
  if [ "$rc" -ne 0 ] && [ "$STEP" != startup ]; then
    if [ "$LOGGED" = 1 ]; then
      # An interrupt during the pending write never reached its own rerun hint.
      if [ "$STEP" = "write pending catalog entry" ] && [ -n "${entry_args+x}" ]; then
        cleanup_log "Rerun: $(printf '%q ' "${writer[@]}" "${entry_args[@]}")"
      fi
      cleanup_log "FAILED during $STEP (exit $rc), after image $IMAGE_ID was saved and logged"
    else
      cleanup_log "FAILED during $STEP (exit $rc); no image was recorded"
    fi
  fi
  stop_log
  exit "$rc"
}

# HUP, INT or TERM: ignore every further signal at once, before the EXIT trap
# is entered, then exit through it.
on_signal() {
  trap '' INT TERM HUP PIPE
  exit "$1"
}

# --- reap ----------------------------------------------------------------------

reap() {
  local ids id drc failed=0
  load_backend "$1"
  load_config
  QUERY_LIVE=1
  make_tmp_dir
  # backend_leftovers is not called under `||` (see checked()).
  set +e
  capture ids backend_leftovers
  drc=$?
  set -e
  if [ "$drc" -ne 0 ]; then
    [ -n "$ids" ] || die "backend_leftovers failed (exit $drc); nothing was reaped"
    # Each ID is checked again before its destroy, so those listed are safe to
    # reap; what one unreachable node holds must not keep the rest running.
    log "backend_leftovers failed (exit $drc): the list of leftovers is not complete; reaping what it listed"
    failed=1
  fi
  if [ -z "$ids" ]; then
    log "nothing to reap on $BACKEND"
    return 0
  fi
  while IFS= read -r id; do
    [ -n "$id" ] || continue
    if [ "$DRY_RUN" = 1 ]; then
      printf 'would destroy %s\n' "$id"
    fi
    checked backend_destroy_id "$id" </dev/null
    drc=$CHECKED_RC
    if [ "$drc" -eq 0 ]; then
      [ "$DRY_RUN" = 1 ] || printf 'destroyed %s\n' "$id"
    else
      log "could not destroy $id"
      failed=1
    fi
  done <<< "$ids"
  return "$failed"
}

# The trap is in place before anything can fail, so every exit (including a
# signal) destroys whatever was started and maps stray codes to 1.
trap cleanup EXIT
trap 'on_signal 129' HUP
trap 'on_signal 130' INT
trap 'on_signal 143' TERM

# --- arguments -----------------------------------------------------------------

ALLOW_DIRTY=0
REAP_BACKEND=""
CATALOG_DIR=""
POSITIONAL=()
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --check) CHECK=1 ;;
    --allow-dirty) ALLOW_DIRTY=1 ;;
    --keep-on-failure) KEEP_ON_FAILURE=1 ;;
    --catalog-dir)
      [ $# -ge 2 ] && [ -n "$2" ] || usage
      CATALOG_DIR="$2"
      shift ;;
    --inputs)
      [ $# -ge 2 ] && [ -n "$2" ] || usage
      INPUTS_DIR="$2"
      shift ;;
    --outputs)
      [ $# -ge 2 ] && [ -n "$2" ] || usage
      OUTPUTS_DIR="$2"
      shift ;;
    --reap)
      [ $# -ge 2 ] || usage
      REAP_BACKEND="$2"
      shift ;;
    -h|--help) usage ;;
    -*) printf '%s: unknown option %s\n' "$PROG" "$1" >&2; usage ;;
    *) POSITIONAL+=("$1") ;;
  esac
  shift
done

for key in CHILD_STOP DESTROY_TIMEOUT; do
  value="${key}_SECONDS"
  is_posint "${!value}" \
    || config_error "IMAGE_BUILD_${key}_SECONDS must be a positive integer (got '${!value}')"
done

# The exit trap finds a stopped command's descendants with pgrep -P; without
# it, they would outlive the build. A dry run starts no command it would stop.
if [ "$DRY_RUN" = 0 ] && ! command -v pgrep >/dev/null 2>&1; then
  config_error "pgrep is required (procps on Linux): the exit trap uses it to stop every process a build or reap started"
fi

if [ "$CHECK" = 1 ]; then
  [ "$DRY_RUN" = 0 ] && [ "$KEEP_ON_FAILURE" = 0 ] || usage
fi
if [ -n "$REAP_BACKEND" ]; then
  [ "${#POSITIONAL[@]}" -eq 0 ] && [ "$ALLOW_DIRTY" = 0 ] && [ -z "$CATALOG_DIR" ] && [ "$CHECK" = 0 ] \
    && [ "$KEEP_ON_FAILURE" = 0 ] && [ -z "$INPUTS_DIR" ] && [ -z "$OUTPUTS_DIR" ] || usage
  reap "$REAP_BACKEND"
  exit $?
fi
[ "${#POSITIONAL[@]}" -eq 2 ] || usage
if [ -n "$CATALOG_DIR" ]; then
  command -v python3 >/dev/null 2>&1 || config_error "--catalog-dir requires python3"
  pending_dir="$(CDPATH= cd -P -- "$CATALOG_DIR" 2>/dev/null && pwd -P)" \
    || config_error "--catalog-dir must name an existing directory (got '$CATALOG_DIR')"
  if [[ "/$CATALOG_DIR/" == */images.d/* || "$pending_dir/" == */images.d/* ]]; then
    config_error "--catalog-dir cannot name live images.d; use a pending directory"
  fi
  CATALOG_DIR="$pending_dir"
fi
RECIPE_ARG="${POSITIONAL[0]}"
BACKEND_ARG="${POSITIONAL[1]}"
BASE_VAR="BASE_$(printf '%s' "$BACKEND_ARG" | tr 'a-z-' 'A-Z_')"

TTL_MINUTES="${IMAGE_BUILD_TTL_MINUTES:-240}"
is_posint "$TTL_MINUTES" || config_error "IMAGE_BUILD_TTL_MINUTES must be a positive integer (got '$TTL_MINUTES')"
SSH_WAIT_SECONDS="${IMAGE_BUILD_SSH_WAIT_SECONDS:-900}"
is_posint "$SSH_WAIT_SECONDS" \
  || config_error "IMAGE_BUILD_SSH_WAIT_SECONDS must be a positive integer (got '$SSH_WAIT_SECONDS')"
LOG_DIR="${IMAGE_BUILD_LOG_DIR:-}"
if [ -n "$LOG_DIR" ] && { [ ! -d "$LOG_DIR" ] || [ ! -w "$LOG_DIR" ] || [ ! -x "$LOG_DIR" ]; }; then
  config_error "IMAGE_BUILD_LOG_DIR must name an existing directory that is writable (got '$LOG_DIR')"
fi

# --- recipe --------------------------------------------------------------------

[ -f "$RECIPE_ARG" ] || config_error "recipe $RECIPE_ARG does not exist"
RECIPE_DIR="$(cd "$(dirname "$RECIPE_ARG")" && pwd)"
RECIPE_FILE="$(basename "$RECIPE_ARG")"
# Only the recipe may set its keys; a value inherited from the caller's
# environment must not stand in for a missing one.
unset "${RECIPE_REQUIRED[@]}" "${RECIPE_OPTIONAL[@]}" "$BASE_VAR" 2>/dev/null || true
set +e
RECIPE_ASSIGNMENTS="$(read_recipe)"
rc=$?
set -e
[ "$rc" -eq 0 ] || config_error "recipe $RECIPE_ARG could not be loaded (exit $rc)"
eval "$RECIPE_ASSIGNMENTS"

for key in "${RECIPE_REQUIRED[@]}"; do
  [ -n "${!key:-}" ] || config_error "recipe $RECIPE_ARG does not set $key"
done
SETUP_PASSES="${SETUP_PASSES:-1}"
KEEP_SSH="${KEEP_SSH:-no}"
GCP_IMAGE_FAMILY="${GCP_IMAGE_FAMILY:-$IMAGE_PREFIX}"
PAYLOAD_EXCLUDE="${PAYLOAD_EXCLUDE:-}"
LAB_VALUES="${LAB_VALUES:-no}"
PROOF="${PROOF:-off}"
case "$OS_FAMILY" in linux|windows) ;; *) config_error "OS_FAMILY must be linux or windows (got '$OS_FAMILY')" ;; esac
case "$KEEP_SSH" in yes|no) ;; *) config_error "KEEP_SSH must be yes or no (got '$KEEP_SSH')" ;; esac
case "$LAB_VALUES" in yes|no) ;; *) config_error "LAB_VALUES must be yes or no (got '$LAB_VALUES')" ;; esac
case "$PROOF" in verify|boot|off) ;; *) config_error "PROOF must be verify, boot or off (got '$PROOF')" ;; esac
if [ -n "${PROOF_SCRIPT:-}" ] && [ "$PROOF" != verify ]; then
  config_error "PROOF_SCRIPT runs only with PROOF=verify (PROOF is '$PROOF')"
fi
PROOF_SCRIPT="${PROOF_SCRIPT:-$VERIFY}"
for key in SETUP_PASSES DISK_GB PVE_MEMORY_MB PVE_CORES; do
  is_posint "${!key}" || config_error "$key must be a positive integer (got '${!key}')"
done
for key in AWS_DISK_GB GCP_DISK_GB AZURE_DISK_GB; do
  if [ -n "${!key:-}" ]; then
    is_posint "${!key}" || config_error "$key must be a positive integer (got '${!key}')"
  fi
done
case "$PAYLOAD_DIR" in
  /*|'~'*) config_error "PAYLOAD_DIR must be relative to the recipe file (got '$PAYLOAD_DIR')" ;;
esac
PAYLOAD_PATH="$(cd "$RECIPE_DIR" && cd "$PAYLOAD_DIR" 2>/dev/null && pwd)" \
  || config_error "PAYLOAD_DIR $PAYLOAD_DIR does not exist next to $RECIPE_ARG"
for key in SETUP VERIFY PROOF_SCRIPT; do
  value="${!key}"
  # Letters, digits, space and ._+-/ only: safe to quote for bash and for
  # cmd.exe/PowerShell alike. Relative, with no '..' component.
  if ! [[ "$value" =~ ^[A-Za-z0-9_][A-Za-z0-9._\ +/-]*$ ]] || [[ "/$value/" == */../* ]]; then
    config_error "$key must be a relative path inside PAYLOAD_DIR using only letters, digits, space and ._+-/ (got '$value')"
  fi
  [ -f "$PAYLOAD_PATH/$value" ] || config_error "$key: $PAYLOAD_DIR/$value does not exist"
done

if [ -n "${OUTPUTS:-}" ]; then
  [ -n "$OUTPUTS_DIR" ] || config_error "recipe $RECIPE_ARG sets OUTPUTS; name the directory for its files with --outputs DIR"
  check_file_list OUTPUTS
elif [ -n "$OUTPUTS_DIR" ]; then
  config_error "--outputs: recipe $RECIPE_ARG does not set OUTPUTS, so it has no files to hand over"
fi
if [ -n "${INPUTS:-}" ]; then
  [ -n "${INPUTS_FROM:-}" ] || config_error "recipe $RECIPE_ARG sets INPUTS but not INPUTS_FROM, the IMAGE_PREFIX of the image they come from"
  [[ "$INPUTS_FROM" =~ ^[a-z][a-z0-9-]*$ ]] || config_error "INPUTS_FROM must be the IMAGE_PREFIX of another recipe (got '$INPUTS_FROM')"
  [ -n "$INPUTS_DIR" ] || config_error "recipe $RECIPE_ARG needs files from a build of $INPUTS_FROM; name the --outputs directory of that build with --inputs DIR"
  check_file_list INPUTS
elif [ -n "${INPUTS_FROM:-}" ]; then
  config_error "recipe $RECIPE_ARG sets INPUTS_FROM but not INPUTS, the files to take"
elif [ -n "$INPUTS_DIR" ]; then
  config_error "--inputs: recipe $RECIPE_ARG does not set INPUTS, so it takes no files"
fi
if [ -n "${INPUTS:-}${OUTPUTS:-}" ]; then
  check_payload_names
fi

# --- source revision and names ------------------------------------------------

REPO_ROOT="$(git -C "$RECIPE_DIR" rev-parse --show-toplevel 2>/dev/null)" \
  || config_error "recipe $RECIPE_ARG is not inside a git repository"
REPO_PREFIX="$(git -C "$RECIPE_DIR" rev-parse --show-prefix)"
IMAGE_BUILD_RECIPE="$REPO_PREFIX$RECIPE_FILE"
FULL_SHA="$(git -C "$RECIPE_DIR" rev-parse HEAD)"
SHA7="${FULL_SHA:0:7}"
[[ "$SHA7" =~ ^[0-9a-f]{7}$ ]] || config_error "cannot read the recipe repo's commit (got '$FULL_SHA')"
IMAGE_BUILD_COMMIT="$SHA7"
# The build log is left out: building one recipe on several backends appends
# to it before it is committed. Any other change refuses the build. Without its
# optional locks, git does not rewrite the repo's index on the way.
REPO_STATUS="$(GIT_OPTIONAL_LOCKS=0 git -C "$REPO_ROOT" status --porcelain --untracked-files=all -- ":(exclude)$BUILD_LOG_REL")" \
  || config_error "cannot read the git status of $REPO_ROOT"
if [ -n "$REPO_STATUS" ]; then
  if [ "$CHECK" = 1 ]; then
    log "WARNING: the recipe repo $REPO_ROOT is dirty; a build refuses it (commit first, or --allow-dirty for a self-test)"
    IMAGE_BUILD_COMMIT="$SHA7-dirty"
  elif [ "$ALLOW_DIRTY" = 1 ]; then
    log "WARNING: the recipe repo is dirty; building anyway (--allow-dirty)"
    IMAGE_BUILD_COMMIT="$SHA7-dirty"
  else
    config_error "the recipe repo $REPO_ROOT is dirty; commit first (or --allow-dirty for a self-test)"
  fi
fi

if [ -n "$OUTPUTS_DIR" ]; then
  check_outputs_dir
fi

# Name the VM about to be started, the build VM or a proof VM: sets RUN_ID and
# BUILD_EXPIRES_UTC, its tags, and BUILD_EXPIRY_DEADLINE.
new_run_id() {
  local now
  now="$(date -u +%s)"
  BUILD_EXPIRES_UTC="$(utc_stamp $((now + TTL_MINUTES * 60)))"
  # The start of the minute BUILD_EXPIRES_UTC names, in $SECONDS: once that
  # minute is over, --reap may destroy the VM. The upload's retries stop here.
  BUILD_EXPIRY_DEADLINE=$((SECONDS + (now + TTL_MINUTES * 60) / 60 * 60 - now))
  # 64 random bits, so two builds started in the same minute do not share an ID
  # by chance (16 bits did, one time in 65536 per pair).
  RUN_ID="ib-$(utc_stamp "$now")-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
}

# The key pair for the VM RUN_ID names, in place of an earlier VM's.
new_run_key() {
  rm -f "$TMP_DIR/key" "$TMP_DIR/key.pub"
  ssh-keygen -q -t ed25519 -N '' -C "$RUN_ID" -f "$TMP_DIR/key" </dev/null >/dev/null
}

new_run_id
# The image carries the build's minute, which is in its run ID.
IMAGE_NAME="$IMAGE_PREFIX-$SHA7-${RUN_ID:3:12}"
if ! [[ "$IMAGE_NAME" =~ ^[a-z]([-a-z0-9]*[a-z0-9])?$ ]] || [ "${#IMAGE_NAME}" -gt 63 ]; then
  config_error "image name $IMAGE_NAME must be [a-z0-9-], start with a letter and be at most 63 characters (IMAGE_PREFIX at most 42)"
fi
BUILD_LOG="$REPO_ROOT/$BUILD_LOG_REL"

# Find a pending-entry problem now, not after the image is saved.
if [ -n "$CATALOG_DIR" ] && [ "$DRY_RUN" = 0 ]; then
  [ -w "$CATALOG_DIR" ] || config_error "--catalog-dir $CATALOG_DIR is not writable"
  python3 "$SCRIPT_DIR/images_entry.py" --check "$CATALOG_DIR/$IMAGE_PREFIX.json" \
    || config_error "--catalog-dir: $CATALOG_DIR/$IMAGE_PREFIX.json is not a pending image entry"
fi

if [ -n "${INPUTS:-}" ]; then
  read_inputs
fi

# --- backend and config ------------------------------------------------------------

load_backend "$BACKEND_ARG"
if [ "$PROOF" != off ]; then
  for key in "${PROOF_FUNCTIONS[@]}"; do
    declare -F "$key" >/dev/null \
      || config_error "backend '$BACKEND' cannot prove an image (it does not define $key); set PROOF=off in $RECIPE_ARG"
  done
fi
load_config
BASE_PATTERN="${!BASE_VAR:-}"
[ -n "$BASE_PATTERN" ] || config_error "recipe $RECIPE_ARG does not set $BASE_VAR (the base for backend $BACKEND)"
for key in ${BACKEND_RECIPE_KEYS:-}; do
  [ -n "${!key:-}" ] || config_error "recipe $RECIPE_ARG does not set $key (required by backend $BACKEND)"
done

# The VM must not end while its build may still be at work, or while its image is
# being saved.
if [ -n "${BACKEND_SAVE_MINUTES:-}" ]; then
  least=$((TTL_MINUTES + BACKEND_SAVE_MINUTES))
  MAX_RUN_MINUTES="${IMAGE_BUILD_MAX_RUN_MINUTES:-$((least + (DESTROY_TIMEOUT_SECONDS + 59) / 60))}"
  is_posint "$MAX_RUN_MINUTES" \
    || config_error "IMAGE_BUILD_MAX_RUN_MINUTES must be a positive integer (got '$MAX_RUN_MINUTES')"
  [ "$MAX_RUN_MINUTES" -ge "$least" ] \
    || config_error "IMAGE_BUILD_MAX_RUN_MINUTES=$MAX_RUN_MINUTES is too short: the build VM could end before its image is saved. Set it to at least $least (IMAGE_BUILD_TTL_MINUTES, $TTL_MINUTES, plus up to $BACKEND_SAVE_MINUTES for the save), or leave it unset"
fi

# --- build -----------------------------------------------------------------------

[ -n "$TMP_DIR" ] || make_tmp_dir
if [ "$CHECK" = 1 ]; then
  log "checking $IMAGE_BUILD_RECIPE@$IMAGE_BUILD_COMMIT on $BACKEND"
else
  new_run_key
  # The key without its type and comment. A proof looks for it in the image.
  read -r _ BUILD_KEY _ <"$TMP_DIR/key.pub"
  if [ "$DRY_RUN" = 1 ]; then
    log "DRY RUN: nothing that reaches a VM or a cloud is executed"
  elif [ -n "$LOG_DIR" ]; then
    start_log
  fi
  log "run $RUN_ID: $IMAGE_BUILD_RECIPE@$IMAGE_BUILD_COMMIT on $BACKEND -> $IMAGE_NAME (expires $BUILD_EXPIRES_UTC UTC)"
fi

step "resolve base"
capture BASE_ID backend_resolve_base "$BASE_PATTERN"
[ -n "$BASE_ID" ] && [[ "$BASE_ID" != *$'\n'* ]] || die "backend_resolve_base '$BASE_PATTERN' must print exactly one ID (got '$BASE_ID')"
log "base: $BASE_ID"

if declare -F backend_check_recipe >/dev/null; then
  step "check recipe"
  checked backend_check_recipe "$BASE_ID"
  [ "$CHECKED_RC" -eq 0 ] || die "$IMAGE_BUILD_RECIPE cannot be built on $BACKEND as things are (see above); nothing was started"
fi
if [ "$CHECK" = 1 ]; then
  log "no problem found; nothing was started"
  exit 0
fi

step "start build VM"
STARTED=1
backend_start "$RUN_ID" "$BASE_ID" "$TMP_DIR/key.pub"
ssh_setup
log "build VM ${BUILD_VM_ID:-?} at $SSH_TARGET${BUILD_SSH_JUMP:+ via $BUILD_SSH_JUMP}"
wait_ssh "$SSH_WAIT_SECONDS"
if declare -F backend_check_max_run >/dev/null; then
  step "check automatic shutdown"
  backend_check_max_run
fi
KEEPABLE=1

step "upload payload"
remote_upload "$PAYLOAD_PATH"

if [ "$LAB_VALUES" = yes ]; then
  step "install lab-values"
  log "LAB_VALUES=yes: installing the per-deployment values receiver before setup"
  remote_install_lab_values
fi

for ((pass = 1; pass <= SETUP_PASSES; pass++)); do
  step "setup pass $pass/$SETUP_PASSES"
  log "$STEP: $SETUP"
  if [ "$pass" -gt 1 ]; then
    ensure_payload
  fi
  # Recorded before setup runs: after a reboot, only a different boot ID
  # proves the VM went down and came back.
  read_boot_id_waiting
  BOOT_BEFORE="$BOOT_ID"
  if [ "$DRY_RUN" = 1 ]; then
    if declare -F backend_reboot >/dev/null; then
      log "DRY RUN: if setup exits $SETUP_REBOOT_RC, the core calls backend_reboot ($BACKEND)"
    else
      log "DRY RUN: if setup exits $SETUP_REBOOT_RC, the core runs on the VM: $(reboot_command)"
    fi
  fi
  rc=0
  remote_script "$SETUP" || rc=$?
  case "$rc" in
    0) wait_ssh "$SSH_WAIT_SECONDS" ;;
    "$SETUP_REBOOT_RC")
      log "setup asked for a reboot (exit $rc); rebooting the VM"
      reboot_vm
      wait_new_boot "$BOOT_BEFORE" "the VM did not come back from the reboot" ;;
    255)
      log "SSH session dropped during setup; waiting for the VM to come back from a reboot"
      wait_new_boot "$BOOT_BEFORE" "SSH dropped during setup but the VM did not reboot" ;;
    *) die "setup pass $pass exited $rc" ;;
  esac
done

step "verify"
ensure_payload
log "verify: $VERIFY"
rc=0
remote_script "$VERIFY" || rc=$?
[ "$rc" -eq 0 ] || die "verify failed (exit $rc); the image is not saved"

if [ -n "${OUTPUTS:-}" ]; then
  # The seal deletes these.
  step "read outputs"
  read_outputs
fi

if [ "$PROOF" != off ]; then
  # The seal deletes them.
  step "read host keys"
  read_host_keys SEEN_HOST_KEYS
  CANDIDATE=1
fi

step "seal"
# Half sealed, the VM would neither let anyone in nor show what went wrong.
KEEPABLE=0
log "seal (KEEP_SSH=$KEEP_SSH)"
rc=0
remote_seal || rc=$?
[ "$rc" -eq 0 ] || die "seal failed (exit $rc); the image is not saved"

step "save image"
# Before the save: one that fails or is stopped may have made the image.
UNDECIDED="$CANDIDATE"
backend_save "$IMAGE_NAME"
[ -n "$IMAGE_ID" ] || die "backend_save set no IMAGE_ID"
if [ "$CANDIDATE" = 1 ]; then
  log "candidate: $IMAGE_ID"
else
  log "image: $IMAGE_ID"
fi

if [ "$PROOF" != off ]; then
  step "destroy build VM"
  destroy_vm
  prove_image "$IMAGE_ID" "$PROOF"
  if declare -F backend_replicate >/dev/null; then
    step "copy image"
    backend_replicate
    if [ -n "$REPLICA_REF" ]; then
      # A copy is made by a path of its own, so it has to boot as well.
      prove_image "$REPLICA_REF" boot
    fi
  fi
  step "accept image"
  backend_accept "$IMAGE_NAME"
  UNDECIDED=0
  log "image accepted: $IMAGE_ID"
fi

outputs_failed=0
if [ -n "${OUTPUTS:-}" ]; then
  if [ "$DESTROYED" = 0 ]; then
    # Nothing else may wait for the file system the outputs go to. If this fails,
    # the end of the build tries again: no reason to lose the image's row in the
    # log, or its outputs.
    step "destroy build VM"
    bounded_destroy
    [ "$DESTROYED" = 1 ] || log "could not destroy build VM ${BUILD_VM_ID:-?} (exit $BOUNDED_RC); trying again at the end"
  fi
  step "publish outputs"
  publish_outputs || outputs_failed=1
fi

# Append row $1 to the build log, after the header if the log is new. Two
# builds of one repo can both find it missing, so everything is an append: a
# row already there is never truncated. The lock, on the log's directory so
# that it leaves no file in the recipe's repo, keeps the header from being
# written twice; without it (macOS has no flock) that is the worst case.
append_build_log() {
  local dir
  dir="$(dirname "$BUILD_LOG")"
  mkdir -p "$dir"
  (
    if command -v flock >/dev/null 2>&1; then
      flock -w 10 9 || log "could not lock $dir; writing the build log without it"
    fi
    if [ ! -s "$BUILD_LOG" ]; then
      printf 'date\tbackend\timage_id\timage_name\tbase_id\trecipe\tcommit\tverify\n' >> "$BUILD_LOG"
    fi
    printf '%s\n' "$1" >> "$BUILD_LOG"
  ) 9<"$dir"
}

step "write build log"
LOG_LINE="$(printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$BACKEND" \
  "$IMAGE_ID" "$IMAGE_NAME" "$BASE_ID" "$IMAGE_BUILD_RECIPE" "$IMAGE_BUILD_COMMIT" pass)"
if [ "$DRY_RUN" = 1 ]; then
  printf 'DRY-RUN: append to %s: %s\n' "$BUILD_LOG" "$LOG_LINE" >&2
else
  append_build_log "$LOG_LINE"
  LOGGED=1
fi

catalog_failed=0
if [ -n "$CATALOG_DIR" ]; then
  step "write pending catalog entry"
  catalog_entry="$CATALOG_DIR/$IMAGE_PREFIX.json"
  writer=(python3 "$SCRIPT_DIR/images_entry.py")
  entry_args=("$catalog_entry" "$IMAGE_PREFIX" "$BACKEND" "$IMAGE_ID" "$IMAGE_NAME")
  if [ "$DRY_RUN" = 1 ]; then
    run_bg "${writer[@]}" --dry-run "${entry_args[@]}" >&2
  elif run_bg "${writer[@]}" "${entry_args[@]}"; then
    log "pending catalog entry: $catalog_entry"
  else
    catalog_failed=1
    log "could not write the pending catalog entry for image $IMAGE_ID"
    printf '[image-build] Rerun: ' >&2
    printf '%q ' "${writer[@]}" "${entry_args[@]}" >&2
    printf '\n' >&2
  fi
fi

# A proof, or a build with outputs, has destroyed every VM by now.
if [ "$DESTROYED" = 0 ]; then
  step "destroy build VM"
  destroy_vm
fi

step "templates.yaml"
log "templates.yaml lines for $IMAGE_NAME:"
backend_templates_yaml "$IMAGE_ID"
if [ "$catalog_failed" = 1 ]; then
  step "write pending catalog entry"
  exit 1
fi
if [ "$outputs_failed" = 1 ]; then
  step "publish outputs"
  exit 1
fi
