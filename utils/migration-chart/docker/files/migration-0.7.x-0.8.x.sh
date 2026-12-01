#!/bin/bash
set -eu -o pipefail

SERVICES_NAMESPACE="${SERVICES_NAMESPACE}"
ADMIN_NAMESPACE="${ADMIN_NAMESPACE}"

FERNET_SECRET="extension-manager-fernet-key"
ANNOTATION_TARGET="kaapana.io/migration-target-claim"
ANNOTATION_POLICY="kaapana.io/migration-reclaim-policy"
ANNOTATION_STORAGE="kaapana.io/migration-storage"

CLAIMS=(
    "extension-manager-pv-claim:extension-manager-pv-claim"
    "extensions-pv-claim:extension-manager-extensions-pv-claim"
    "extensions-tmp-pv-claim:extension-manager-tmp-pv-claim"
)

RELEASE_NAME=""
RELEASE_NAMESPACE=""

echo "### Starting migration 0.7.x -> 0.8.x ###"
echo "Extension Manager: ${SERVICES_NAMESPACE} -> ${ADMIN_NAMESPACE}"

read_admin_release() {
    RELEASE_NAME=$(kubectl get namespace "$ADMIN_NAMESPACE" \
        -o jsonpath='{.metadata.annotations.meta\.helm\.sh/release-name}' 2>/dev/null || true)
    RELEASE_NAMESPACE=$(kubectl get namespace "$ADMIN_NAMESPACE" \
        -o jsonpath='{.metadata.annotations.meta\.helm\.sh/release-namespace}' 2>/dev/null || true)
    if [[ -z "$RELEASE_NAME" || -z "$RELEASE_NAMESPACE" ]]; then
        echo "ERROR: namespace $ADMIN_NAMESPACE has no Helm release annotations"
        return 1
    fi
    echo "Admin release: $RELEASE_NAME (namespace $RELEASE_NAMESPACE)"
}

pv_annotation() {
    local pv="$1"
    local key="${2//./\\.}"
    kubectl get pv "$pv" -o jsonpath="{.metadata.annotations.${key}}" 2>/dev/null || true
}

find_pv_by_target() {
    local target="$1"
    kubectl get pv -o jsonpath="{range .items[*]}{.metadata.name}{\"\t\"}{.metadata.annotations.kaapana\.io/migration-target-claim}{\"\n\"}{end}" \
        | awk -F'\t' -v t="$target" '$2 == t {print $1}' | head -1
}

prepare_pv() {
    local pv="$1"
    local old_claim="$2"
    local target="$3"
    if [[ -n "$(pv_annotation "$pv" "$ANNOTATION_TARGET")" ]]; then
        return 0
    fi
    local policy storage
    policy=$(kubectl get pv "$pv" -o jsonpath='{.spec.persistentVolumeReclaimPolicy}')
    storage=$(kubectl get pvc "$old_claim" -n "$SERVICES_NAMESPACE" -o jsonpath='{.spec.resources.requests.storage}')
    kubectl annotate pv "$pv" \
        "$ANNOTATION_TARGET=$target" \
        "$ANNOTATION_POLICY=$policy" \
        "$ANNOTATION_STORAGE=$storage"
    kubectl patch pv "$pv" --type=merge -p '{"spec":{"persistentVolumeReclaimPolicy":"Retain"}}'
}

create_claim() {
    local new_claim="$1"
    local pv="$2"
    local storage_class storage
    storage_class=$(kubectl get pv "$pv" -o jsonpath='{.spec.storageClassName}')
    storage=$(pv_annotation "$pv" "$ANNOTATION_STORAGE")
    [[ -n "$storage" ]] || storage=$(kubectl get pv "$pv" -o jsonpath='{.spec.capacity.storage}')
    echo "Creating claim $new_claim in $ADMIN_NAMESPACE for volume $pv ($storage_class, $storage)"
    cat <<EOF | kubectl create -f -
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: $new_claim
  namespace: $ADMIN_NAMESPACE
  labels:
    app.kubernetes.io/managed-by: Helm
  annotations:
    meta.helm.sh/release-name: $RELEASE_NAME
    meta.helm.sh/release-namespace: $RELEASE_NAMESPACE
    helm.sh/resource-policy: keep
spec:
  storageClassName: $storage_class
  volumeName: $pv
  accessModes:
    - ReadWriteOnce
  resources:
    requests:
      storage: $storage
EOF
}

wait_bound() {
    local new_claim="$1"
    local phase=""
    for _ in {1..60}; do
        phase=$(kubectl get pvc "$new_claim" -n "$ADMIN_NAMESPACE" -o jsonpath='{.status.phase}' 2>/dev/null || true)
        [[ "$phase" == "Bound" ]] && return 0
        sleep 2
    done
    echo "ERROR: claim $new_claim is not Bound (phase: ${phase:-unknown})"
    return 1
}

finish_pv() {
    local pv="$1"
    local policy
    policy=$(pv_annotation "$pv" "$ANNOTATION_POLICY")
    if [[ -n "$policy" ]]; then
        kubectl patch pv "$pv" --type=merge -p "{\"spec\":{\"persistentVolumeReclaimPolicy\":\"$policy\"}}"
    fi
    kubectl annotate pv "$pv" "${ANNOTATION_TARGET}-" "${ANNOTATION_POLICY}-" "${ANNOTATION_STORAGE}-" >/dev/null
}

move_claim() {
    local old_claim="$1"
    local new_claim="$2"
    local target="$ADMIN_NAMESPACE/$new_claim"
    local pv=""

    echo "--- $SERVICES_NAMESPACE/$old_claim -> $target ---"

    if kubectl get pvc "$old_claim" -n "$SERVICES_NAMESPACE" >/dev/null 2>&1; then
        pv=$(kubectl get pvc "$old_claim" -n "$SERVICES_NAMESPACE" -o jsonpath='{.spec.volumeName}')
        if [[ -z "$pv" ]]; then
            echo "Claim $old_claim is not bound to a volume, skipping."
            return 0
        fi
        prepare_pv "$pv" "$old_claim" "$target"
    else
        pv=$(find_pv_by_target "$target")
    fi

    if [[ -z "$pv" ]]; then
        if kubectl get pvc "$new_claim" -n "$ADMIN_NAMESPACE" >/dev/null 2>&1; then
            echo "Claim $target already exists, nothing to move."
        else
            echo "No claim $old_claim in $SERVICES_NAMESPACE, nothing to move."
        fi
        return 0
    fi

    if kubectl get pvc "$new_claim" -n "$ADMIN_NAMESPACE" >/dev/null 2>&1; then
        local bound_pv
        bound_pv=$(kubectl get pvc "$new_claim" -n "$ADMIN_NAMESPACE" -o jsonpath='{.spec.volumeName}')
        if [[ "$bound_pv" != "$pv" ]]; then
            echo "ERROR: claim $target already exists and does not use volume $pv"
            return 1
        fi
    fi

    if kubectl get pvc "$old_claim" -n "$SERVICES_NAMESPACE" >/dev/null 2>&1; then
        echo "Deleting claim $old_claim in $SERVICES_NAMESPACE (volume $pv is retained)"
        kubectl delete pvc "$old_claim" -n "$SERVICES_NAMESPACE" --wait=true --timeout=120s
    fi

    kubectl patch pv "$pv" --type=merge -p "{\"spec\":{\"claimRef\":{\"apiVersion\":\"v1\",\"kind\":\"PersistentVolumeClaim\",\"namespace\":\"$ADMIN_NAMESPACE\",\"name\":\"$new_claim\",\"uid\":null,\"resourceVersion\":null}}}"

    if ! kubectl get pvc "$new_claim" -n "$ADMIN_NAMESPACE" >/dev/null 2>&1; then
        create_claim "$new_claim" "$pv"
    fi

    wait_bound "$new_claim"
    finish_pv "$pv"
    echo "Claim $target is bound to volume $pv"
}

move_fernet_key() {
    echo "--- Secret $FERNET_SECRET ---"
    if kubectl get secret "$FERNET_SECRET" -n "$ADMIN_NAMESPACE" >/dev/null 2>&1; then
        echo "Secret $FERNET_SECRET already exists in $ADMIN_NAMESPACE."
    elif kubectl get secret "$FERNET_SECRET" -n "$SERVICES_NAMESPACE" >/dev/null 2>&1; then
        local key
        key=$(kubectl get secret "$FERNET_SECRET" -n "$SERVICES_NAMESPACE" -o jsonpath='{.data.CREDENTIAL_ENCRYPTION_KEY}')
        if [[ -z "$key" ]]; then
            echo "ERROR: secret $FERNET_SECRET in $SERVICES_NAMESPACE has no CREDENTIAL_ENCRYPTION_KEY"
            return 1
        fi
        echo "Copying secret $FERNET_SECRET to $ADMIN_NAMESPACE"
        cat <<EOF | kubectl create -f - >/dev/null
apiVersion: v1
kind: Secret
metadata:
  name: $FERNET_SECRET
  namespace: $ADMIN_NAMESPACE
  labels:
    app.kubernetes.io/managed-by: Helm
  annotations:
    meta.helm.sh/release-name: $RELEASE_NAME
    meta.helm.sh/release-namespace: $RELEASE_NAMESPACE
    helm.sh/resource-policy: keep
type: Opaque
data:
  CREDENTIAL_ENCRYPTION_KEY: $key
EOF
    else
        echo "No secret $FERNET_SECRET in $SERVICES_NAMESPACE, nothing to copy."
        return 0
    fi
    kubectl delete secret "$FERNET_SECRET" -n "$SERVICES_NAMESPACE" --ignore-not-found
}

cleanup() {
    local exit_code=$?
    if [[ $exit_code -eq 0 ]]; then
        echo "Migration 0.7.x -> 0.8.x completed successfully"
    else
        echo "Migration 0.7.x -> 0.8.x failed (exit code: $exit_code), re-run to resume"
    fi
    exit $exit_code
}
trap cleanup EXIT

main() {
    read_admin_release

    local entry
    for entry in "${CLAIMS[@]}"; do
        move_claim "${entry%%:*}" "${entry##*:}"
    done

    move_fernet_key
}

main
