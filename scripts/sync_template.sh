#!/bin/bash
#
# Cross-Node Template Sync Script
# Syncs a Proxmox VM/LXC template from one node to another using vzdump + restore.
# Auto-detects whether the source VMID is QEMU or LXC.
#
# Prerequisites:
#   - SSH key-based access configured between the machine running this script
#     and both Proxmox nodes (e.g., ssh root@node1, ssh root@node2)
#   - vzdump, qmrestore/pct, and qm/pct available on both nodes
#   - pvesh available on the target node (for /cluster/nextid)
#   - Sufficient disk space in /var/lib/vz/dump for the backup file
#
# The source/target nodes can be hostnames (node1, node2) or IP addresses.
# Hostnames must be resolvable via DNS, /etc/hosts, or ~/.ssh/config.
#
# Usage: ./scripts/sync_template.sh <source_node> <source_vmid> <target_node> [target_storage] [target_vmid]
# Example (QEMU): ./scripts/sync_template.sh node1 137 node2 local-zfs
# Example (LXC):  ./scripts/sync_template.sh node1 135 node2 local-zfs
# Example (IPs):  ./scripts/sync_template.sh 192.0.2.10 135 192.0.2.20 local-zfs
# Example (fixed target VMID): ./scripts/sync_template.sh node1 8002 node2 local-zfs 8502
#
# target_vmid restores the copy at that VMID instead of the cluster's next free
# one. It must be in 8500-8999, the replica half of the image builder's VMID
# block (never 9000 or above: the portal treats the highest VMID as a
# high-water mark), and it is refused if any node already has a guest with it.
# The image builder uses it to put each template's replica at its fixed
# partner VMID.
#
# Backup files: each run dumps into a directory of its own on both nodes,
# /var/lib/vz/dump/sync-template-<vmid>-<random>, which no other run looks
# into, and removes nothing else. Run by hand (stdin is a terminal), it offers
# a backup it finds in /var/lib/vz/dump itself, which it never deletes; if it
# fails, it moves its own complete backup there on its way out, for the next
# run to offer. Run by a program (stdin is not a terminal), it never asks and
# never reuses a backup, and it removes its own on every exit.
#
# SYNC_TEMPLATE_CANDIDATE=1 (environment): the template has yet to be tested.
# The closing templates.yaml lines are left out, so that nobody puts the copy
# to use before it is. The image builder sets it while an image awaits its
# proof.
#

set -euo pipefail

# --- Argument validation ---
if [ $# -lt 3 ] || [ $# -gt 5 ]; then
    echo "Usage: $0 <source_node> <source_vmid> <target_node> [target_storage] [target_vmid]"
    echo ""
    echo "Arguments:"
    echo "  source_node      Hostname or IP of the source Proxmox node (e.g., node1 or 192.0.2.10)"
    echo "  source_vmid      VMID of the template to sync on the source node"
    echo "  target_node      Hostname or IP of the target Proxmox node (e.g., node2 or 192.0.2.20)"
    echo "  target_storage   Storage pool on the TARGET node to restore into (default: local-zfs)"
    echo "  target_vmid      VMID to restore as, 8500-8999 only (default: the cluster's next free VMID)"
    echo ""
    echo "Supports both QEMU VMs and LXC containers (auto-detected)."
    echo ""
    echo "Examples:"
    echo "  $0 node1 137 node2 local-zfs        # QEMU VM, using hostnames"
    echo "  $0 node1 135 node2 local-zfs        # LXC container, using hostnames"
    echo "  $0 192.0.2.10 135 192.0.2.20 local-zfs  # Using IP addresses"
    echo "  $0 node1 8002 node2 local-zfs 8502  # Fixed target VMID (image-build replica)"
    exit 1
fi

SOURCE_NODE="$1"
SOURCE_VMID="$2"
TARGET_NODE="$3"
TARGET_STORAGE="${4:-local-zfs}"
DUMP_DIR="/var/lib/vz/dump"
TARGET_VMID=""
if [ $# -eq 5 ]; then
    TARGET_VMID="$5"
    if ! [[ "$TARGET_VMID" =~ ^8[5-9][0-9][0-9]$ ]]; then
        echo "ERROR: target_vmid must be in 8500-8999 (got '$TARGET_VMID')"
        exit 1
    fi
fi

echo "========================================"
echo "  Cross-Node Template Sync"
echo "========================================"
echo ""
echo "  Source node:      $SOURCE_NODE"
echo "  Source VMID:      $SOURCE_VMID"
echo "  Target node:      $TARGET_NODE"
echo "  Target storage:   $TARGET_STORAGE  (storage pool on $TARGET_NODE where template will be restored)"
echo ""

# Connecting is bounded, and a connection whose node stops answering ends
# after two minutes; a long command that prints nothing is not cut.
SSH_OPTS=(-o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=8)
AUTOMATED=0
if [ ! -t 0 ]; then
    AUTOMATED=1
    # ssh asks for a password on the terminal, not on stdin.
    SSH_OPTS+=(-o BatchMode=yes)
fi

# This run's directory for the backup, and the nodes it was made on.
RUN_DIR="${DUMP_DIR}/sync-template-${SOURCE_VMID}-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
RUN_DIR_NODES=()

make_run_dir() {
    # Recorded first: the directory may exist even if the call fails.
    RUN_DIR_NODES+=("$1")
    # Like the dump directory, open to others: vzdump of an unprivileged
    # container reads files below it as the container's user.
    ssh "${SSH_OPTS[@]}" "root@$1" "mkdir -m 755 '${RUN_DIR}'"
}

remove_run_dirs() {
    local node
    for node in ${RUN_DIR_NODES[@]+"${RUN_DIR_NODES[@]}"}; do
        if ssh "${SSH_OPTS[@]}" "root@${node}" "rm -rf '${RUN_DIR}'"; then
            echo "  ✓ Removed ${RUN_DIR} from ${node}"
        else
            echo "  ⚠ Could not remove ${RUN_DIR} from ${node}; delete it by hand"
        fi
    done
    RUN_DIR_NODES=()
}

# Offer this run's complete backups to the next run by hand: move them into
# the dump directory, and remove the rest. An archive has its final name only
# once it is complete (vzdump writes under another name, and so does the
# transfer below), and gets there only from a run that is over.
hand_over_run_dirs() {
    local node
    for node in ${RUN_DIR_NODES[@]+"${RUN_DIR_NODES[@]}"}; do
        if ssh "${SSH_OPTS[@]}" "root@${node}" "if ls -t ${RUN_DIR}/${DUMP_PATTERN} >/dev/null 2>&1; then mv -n ${RUN_DIR}/${DUMP_PATTERN} ${DUMP_DIR}/ || exit 1; fi; rm -rf '${RUN_DIR}'"; then
            echo "  → A complete backup on ${node}, if any, is now in ${DUMP_DIR}; the next run offers it"
        else
            echo "  ⚠ Could not clear ${RUN_DIR} on ${node}; delete it by hand"
        fi
    done
    RUN_DIR_NODES=()
}

# On every exit. A program will not be asked about a leftover backup, so its
# run may leave none. The reader of the output may be gone too: a failed echo
# must not stop this. After a run that succeeded, nothing is left to do.
clean_up() {
    local rc=$?
    trap '' HUP INT TERM PIPE
    trap - EXIT
    set +e
    if [ "$AUTOMATED" = 1 ]; then
        remove_run_dirs
    else
        hand_over_run_dirs
    fi
    exit "$rc"
}
trap clean_up EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

# --- Step 0: Verify SSH connectivity ---
echo "[Step 0/8] Verifying SSH connectivity..."
echo "  → Testing SSH to source node ($SOURCE_NODE)..."
if ! ssh "${SSH_OPTS[@]}" "root@${SOURCE_NODE}" "echo 'OK'" &>/dev/null; then
    echo "  ERROR: Cannot SSH to root@${SOURCE_NODE}"
    echo "  Make sure SSH key-based auth is set up and the host is reachable."
    echo "  If using a hostname, ensure it resolves (check /etc/hosts or ~/.ssh/config)."
    exit 1
fi
echo "  ✓ Source node ($SOURCE_NODE) reachable"

echo "  → Testing SSH to target node ($TARGET_NODE)..."
if ! ssh "${SSH_OPTS[@]}" "root@${TARGET_NODE}" "echo 'OK'" &>/dev/null; then
    echo "  ERROR: Cannot SSH to root@${TARGET_NODE}"
    echo "  Make sure SSH key-based auth is set up and the host is reachable."
    echo "  If using a hostname, ensure it resolves (check /etc/hosts or ~/.ssh/config)."
    exit 1
fi
echo "  ✓ Target node ($TARGET_NODE) reachable"

# --- Step 1: Auto-detect VM type ---
echo ""
echo "[Step 1/8] Detecting VM type for VMID $SOURCE_VMID on $SOURCE_NODE..."
echo "  → Checking if VMID $SOURCE_VMID is a QEMU VM..."
if ssh "${SSH_OPTS[@]}" "root@${SOURCE_NODE}" "qm status ${SOURCE_VMID}" &>/dev/null; then
    VM_TYPE="qemu"
    echo "  ✓ Detected: QEMU VM"
else
    echo "  → Not a QEMU VM. Checking if it's an LXC container..."
    if ssh "${SSH_OPTS[@]}" "root@${SOURCE_NODE}" "pct status ${SOURCE_VMID}" &>/dev/null; then
        VM_TYPE="lxc"
        echo "  ✓ Detected: LXC container"
    else
        echo "  ERROR: VMID $SOURCE_VMID not found as QEMU or LXC on $SOURCE_NODE"
        echo "  Verify the VMID exists: ssh root@${SOURCE_NODE} 'qm list; pct list'"
        exit 1
    fi
fi

# Set type-specific variables
if [ "$VM_TYPE" = "qemu" ]; then
    DUMP_PATTERN="vzdump-qemu-${SOURCE_VMID}-*.vma.zst"
else
    DUMP_PATTERN="vzdump-lxc-${SOURCE_VMID}-*.tar.zst"
fi

# --- Step 2: Verify target storage exists ---
echo ""
echo "[Step 2/8] Verifying target storage '$TARGET_STORAGE' exists on $TARGET_NODE..."
if ssh "${SSH_OPTS[@]}" "root@${TARGET_NODE}" "pvesm status --storage ${TARGET_STORAGE}" &>/dev/null; then
    echo "  ✓ Storage '$TARGET_STORAGE' found on $TARGET_NODE"
else
    echo "  ERROR: Storage '$TARGET_STORAGE' not found on $TARGET_NODE"
    echo "  Available storage pools on $TARGET_NODE:"
    ssh "${SSH_OPTS[@]}" "root@${TARGET_NODE}" "pvesm status" 2>/dev/null | head -20 || true
    exit 1
fi

if [ -n "$TARGET_VMID" ]; then
    echo "  → Checking that VMID $TARGET_VMID is free in the cluster..."
    IN_USE=$(ssh "${SSH_OPTS[@]}" "root@${TARGET_NODE}" "ls /etc/pve/nodes/*/qemu-server/${TARGET_VMID}.conf /etc/pve/nodes/*/lxc/${TARGET_VMID}.conf 2>/dev/null" || true)
    if [ -n "$IN_USE" ]; then
        echo "  ERROR: VMID $TARGET_VMID is already in use: $IN_USE"
        exit 1
    fi
    echo "  ✓ VMID $TARGET_VMID is free"
fi

# --- Step 3: Check for existing backups or create new one ---
echo ""
echo "[Step 3/8] Checking for existing backup files..."

# The newest backup of this VMID in node $1's dump directory. Other runs'
# directories are not searched: such a run may still be using its backup.
leftover_backup() {
    ssh "${SSH_OPTS[@]}" "root@$1" "ls -t ${DUMP_DIR}/${DUMP_PATTERN} 2>/dev/null | head -1" || true
}

# Check if a backup already exists on the target node (from a previous interrupted run)
EXISTING_TARGET=""
if [ "$AUTOMATED" = 0 ]; then
    EXISTING_TARGET=$(leftover_backup "$TARGET_NODE")
fi
if [ -n "$EXISTING_TARGET" ]; then
    EXISTING_TARGET_NAME=$(basename "$EXISTING_TARGET")
    EXISTING_TARGET_SIZE=$(ssh "${SSH_OPTS[@]}" "root@${TARGET_NODE}" "du -h '${EXISTING_TARGET}' | cut -f1")
    echo "  ⚠ Found existing backup on TARGET node ($TARGET_NODE):"
    echo "    $EXISTING_TARGET_NAME ($EXISTING_TARGET_SIZE)"
    echo ""
    read -p "  Use this existing backup and skip to restore? (y/n): " USE_TARGET_BACKUP
    if [[ "$USE_TARGET_BACKUP" =~ ^[Yy]$ ]]; then
        echo "  → Reusing existing backup on $TARGET_NODE"
        RESTORE_FILE="$EXISTING_TARGET"
        SKIP_BACKUP=true
        SKIP_TRANSFER=true
    fi
fi

# Check if a backup already exists on the source node
if [ "$AUTOMATED" = 0 ] && [ "${SKIP_BACKUP:-}" != "true" ]; then
    EXISTING_SOURCE=$(leftover_backup "$SOURCE_NODE")
    if [ -n "$EXISTING_SOURCE" ]; then
        EXISTING_SOURCE_NAME=$(basename "$EXISTING_SOURCE")
        EXISTING_SOURCE_SIZE=$(ssh "${SSH_OPTS[@]}" "root@${SOURCE_NODE}" "du -h '${EXISTING_SOURCE}' | cut -f1")
        echo "  ⚠ Found existing backup on SOURCE node ($SOURCE_NODE):"
        echo "    $EXISTING_SOURCE_NAME ($EXISTING_SOURCE_SIZE)"
        echo ""
        read -p "  Reuse this backup instead of creating a new one? (y/n): " USE_SOURCE_BACKUP
        if [[ "$USE_SOURCE_BACKUP" =~ ^[Yy]$ ]]; then
            echo "  → Reusing existing backup on $SOURCE_NODE"
            BACKUP_FILE="$EXISTING_SOURCE"
            SKIP_BACKUP=true
        fi
    fi
fi

# Create new backup if not reusing an existing one
if [ "${SKIP_BACKUP:-}" != "true" ]; then
    if [ "$AUTOMATED" = 1 ]; then
        echo "  → Not run from a terminal: existing backups are ignored"
    else
        echo "  → No existing backups found (or chose not to reuse them)"
    fi
    echo "  → Creating new backup of $VM_TYPE VMID $SOURCE_VMID on $SOURCE_NODE..."
    echo "  → Running vzdump (this may take a few minutes for large VMs)..."
    echo "  → Command: vzdump ${SOURCE_VMID} --mode stop --compress zstd --dumpdir ${RUN_DIR}"
    make_run_dir "$SOURCE_NODE"
    ssh "${SSH_OPTS[@]}" "root@${SOURCE_NODE}" "vzdump ${SOURCE_VMID} --mode stop --compress zstd --dumpdir ${RUN_DIR}"
    echo "  ✓ Backup complete"
fi

# --- Step 4: Find the backup file on source node ---
if [ "${SKIP_TRANSFER:-}" != "true" ]; then
    echo ""
    echo "[Step 4/8] Locating backup file on $SOURCE_NODE..."

    if [ -z "${BACKUP_FILE:-}" ]; then
        echo "  → Looking for: ${RUN_DIR}/${DUMP_PATTERN}"
        BACKUP_FILE=$(ssh "${SSH_OPTS[@]}" "root@${SOURCE_NODE}" "ls -t ${RUN_DIR}/${DUMP_PATTERN} 2>/dev/null | head -1")
    fi

    if [ -z "$BACKUP_FILE" ]; then
        echo "  ERROR: Could not find backup file matching '${DUMP_PATTERN}' in ${RUN_DIR} on $SOURCE_NODE"
        echo "  Check if vzdump completed successfully."
        exit 1
    fi

    BACKUP_BASENAME=$(basename "$BACKUP_FILE")
    BACKUP_SIZE=$(ssh "${SSH_OPTS[@]}" "root@${SOURCE_NODE}" "du -h '${BACKUP_FILE}' | cut -f1")
    echo "  ✓ Found: $BACKUP_BASENAME ($BACKUP_SIZE)"
else
    echo ""
    echo "[Step 4/8] Skipping — using existing backup on $TARGET_NODE"
fi

# --- Step 5: Copy backup to target node ---
if [ "${SKIP_TRANSFER:-}" != "true" ]; then
    echo ""
    echo "[Step 5/8] Copying backup from $SOURCE_NODE to $TARGET_NODE..."
    echo "  → Transferring $BACKUP_BASENAME (${BACKUP_SIZE:-unknown size}) via SCP..."
    echo "  → This may take a while depending on file size and network speed..."
    make_run_dir "$TARGET_NODE"
    RESTORE_FILE="${RUN_DIR}/${BACKUP_BASENAME}"
    ssh "${SSH_OPTS[@]}" "root@${SOURCE_NODE}" "scp ${SSH_OPTS[*]} '${BACKUP_FILE}' 'root@${TARGET_NODE}:${RESTORE_FILE}.part'"
    ssh "${SSH_OPTS[@]}" "root@${TARGET_NODE}" "mv '${RESTORE_FILE}.part' '${RESTORE_FILE}'"
    echo "  ✓ Transfer complete"
else
    echo ""
    echo "[Step 5/8] Skipping transfer — backup already exists on $TARGET_NODE"
fi

# --- Step 6: Get next available VMID (or use the given one) and restore ---
echo ""
if [ -n "$TARGET_VMID" ]; then
    echo "[Step 6/8] Using the given target VMID on $TARGET_NODE..."
    NEW_VMID="$TARGET_VMID"
    echo "  ✓ Target VMID: $NEW_VMID"
else
    echo "[Step 6/8] Getting next available VMID on $TARGET_NODE..."
    NEW_VMID=$(ssh "${SSH_OPTS[@]}" "root@${TARGET_NODE}" "pvesh get /cluster/nextid")
    echo "  ✓ Next available VMID: $NEW_VMID"
fi

echo ""
echo "[Step 7/8] Restoring backup as $VM_TYPE VMID $NEW_VMID on $TARGET_NODE..."
echo "  → Storage: $TARGET_STORAGE"
if [ "$VM_TYPE" = "qemu" ]; then
    echo "  → Command: qmrestore '${RESTORE_FILE}' ${NEW_VMID} --storage ${TARGET_STORAGE}"
    ssh "${SSH_OPTS[@]}" "root@${TARGET_NODE}" "qmrestore '${RESTORE_FILE}' ${NEW_VMID} --storage ${TARGET_STORAGE}"
else
    echo "  → Command: pct restore ${NEW_VMID} '${RESTORE_FILE}' --storage ${TARGET_STORAGE}"
    ssh "${SSH_OPTS[@]}" "root@${TARGET_NODE}" "pct restore ${NEW_VMID} '${RESTORE_FILE}' --storage ${TARGET_STORAGE}"
fi
echo "  ✓ Restore complete"

# --- Step 8: Convert to template (if not already one) ---
echo ""
echo "[Step 8/8] Checking if VMID $NEW_VMID is already a template..."
if [ "$VM_TYPE" = "qemu" ]; then
    IS_TEMPLATE=$(ssh "${SSH_OPTS[@]}" "root@${TARGET_NODE}" "qm config ${NEW_VMID} | grep -c '^template:' || true")
else
    IS_TEMPLATE=$(ssh "${SSH_OPTS[@]}" "root@${TARGET_NODE}" "pct config ${NEW_VMID} | grep -c '^template:' || true")
fi

if [ "$IS_TEMPLATE" -gt 0 ]; then
    echo "  ✓ Already a template — skipping conversion"
else
    echo "  → Converting $VM_TYPE VMID $NEW_VMID to template on $TARGET_NODE..."
    if [ "$VM_TYPE" = "qemu" ]; then
        echo "  → Command: qm template ${NEW_VMID}"
        ssh "${SSH_OPTS[@]}" "root@${TARGET_NODE}" "qm template ${NEW_VMID}"
    else
        echo "  → Command: pct template ${NEW_VMID}"
        ssh "${SSH_OPTS[@]}" "root@${TARGET_NODE}" "pct template ${NEW_VMID}"
    fi
    echo "  ✓ Template conversion complete"
fi

# --- Cleanup ---
echo ""
echo "[Cleanup] Removing this run's backup files..."
remove_run_dirs
if [ -n "${EXISTING_TARGET:-}" ] && [ "${SKIP_TRANSFER:-}" = "true" ]; then
    echo "  → Kept the reused backup on $TARGET_NODE: $EXISTING_TARGET"
elif [ -n "${EXISTING_SOURCE:-}" ] && [ "${SKIP_BACKUP:-}" = "true" ]; then
    echo "  → Kept the reused backup on $SOURCE_NODE: $EXISTING_SOURCE"
fi

# --- Done ---
echo ""
echo "========================================"
echo "  Sync Complete!"
echo "========================================"
echo ""
echo "  Type:         $VM_TYPE"
echo "  Source:        VMID $SOURCE_VMID on $SOURCE_NODE"
echo "  New template:  VMID $NEW_VMID on $TARGET_NODE (storage: $TARGET_STORAGE)"
echo ""
if [ "${SYNC_TEMPLATE_CANDIDATE:-}" != 1 ]; then
    echo "Update your templates.yaml with:"
    echo ""
    echo "        template_locations:"
    echo "          ${SOURCE_NODE}: ${SOURCE_VMID}"
    echo "          ${TARGET_NODE}: ${NEW_VMID}"
    echo ""
fi
