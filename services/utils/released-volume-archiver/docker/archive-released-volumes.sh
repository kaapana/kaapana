#!/usr/bin/env bash
# Moves the hostpath directory of every Released PersistentVolume of one StorageClass into
# $DATA_DIR/archived-volumes/<date>/, deletes those PVs, and removes archive date folders
# older than RETENTION_DAYS.
#
# Environment: DATA_DIR (the class's pvDir, mounted at the same path), STORAGE_CLASS,
# RETENTION_DAYS. Selection is by class and phase only; claim and release names are never parsed.
set -uo pipefail

: "${DATA_DIR:?}" "${STORAGE_CLASS:?}" "${RETENTION_DAYS:?}"
DATA_DIR="${DATA_DIR%/}"
ARCHIVE_ROOT="$DATA_DIR/archived-volumes"

if [[ ! "$RETENTION_DAYS" =~ ^[0-9]+$ ]] || [[ "$RETENTION_DAYS" == 0 ]]; then
    echo "ERROR: RETENTION_DAYS must be a positive whole number, got '$RETENTION_DAYS'"
    exit 1
fi
if [[ ! -d "$DATA_DIR" ]]; then
    echo "ERROR: data directory $DATA_DIR is not mounted"
    exit 1
fi

today=$(date +%F)
cutoff=$(date -d "-${RETENTION_DAYS} days" +%F)
archived=0 deleted=0 skipped=0 expired=0 failed=0

if ! pvs=$(kubectl get pv -o json); then
    echo "ERROR: cannot list PersistentVolumes"
    exit 1
fi

while IFS=$'\t' read -r pv path; do
    [[ -n "$pv" ]] || continue
    path="${path%/}"
    name="${path##*/}"
    # Only a direct child of the data dir named like the hostpath provisioner names its
    # directories; anything else is not ours to move.
    if [[ -z "$path" || "${path%/*}" != "$DATA_DIR" || "$name" != *-pvc-* ]]; then
        echo "SKIP $pv: path '$path' is not a volume directory directly in $DATA_DIR"
        skipped=$((skipped + 1))
        continue
    fi
    # Move first, delete the PV second: a run that fails in between finds the PV again with
    # the directory gone and then only deletes the PV.
    if [[ -d "$path" ]]; then
        target="$ARCHIVE_ROOT/$today/$name"
        if [[ -e "$target" ]]; then
            echo "FAIL $pv: $target already exists"
            failed=$((failed + 1))
            continue
        fi
        if ! mkdir -p "$ARCHIVE_ROOT/$today" || ! mv -- "$path" "$target"; then
            echo "FAIL $pv: could not move $path to $target"
            failed=$((failed + 1))
            continue
        fi
        echo "ARCHIVED $pv: $path -> $target"
        archived=$((archived + 1))
    elif [[ -e "$path" ]]; then
        echo "SKIP $pv: $path is not a directory"
        skipped=$((skipped + 1))
        continue
    else
        echo "GONE $pv: $path does not exist"
    fi
    # --wait=false: waiting needs the watch verb, which the job's role does not grant.
    if kubectl delete pv "$pv" --ignore-not-found --wait=false; then
        deleted=$((deleted + 1))
    else
        echo "FAIL $pv: could not delete the PersistentVolume"
        failed=$((failed + 1))
    fi
done < <(jq -r --arg sc "$STORAGE_CLASS" '
    .items[]
    | select(.status.phase == "Released" and .spec.storageClassName == $sc)
    | [.metadata.name, (.spec.hostPath.path // "")]
    | @tsv' <<<"$pvs")

# Age comes from the folder name: mv keeps a directory's own mtime.
shopt -s nullglob
for dir in "$ARCHIVE_ROOT"/*/; do
    dir="${dir%/}"
    date_name="${dir##*/}"
    [[ "$date_name" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || continue
    [[ "$date_name" < "$cutoff" ]] || continue
    if rm -rf -- "$dir"; then
        echo "EXPIRED $dir"
        expired=$((expired + 1))
    else
        echo "FAIL could not delete $dir"
        failed=$((failed + 1))
    fi
done

echo "Summary: archived=$archived pv_deleted=$deleted skipped=$skipped expired=$expired failed=$failed"
[[ "$failed" == 0 ]]
