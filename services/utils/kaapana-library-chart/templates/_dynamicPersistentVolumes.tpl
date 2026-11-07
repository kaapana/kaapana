{{/* Used to set PersistentVolume and PersistentVolumeClaim dynamically by setting global.dynamicVolumes with a list of name, storage map */}}
{{- define "dynamicPersistentVolumes" }}
---
# Variables
{{- $global := .Values.global -}}
{{- $namespace := not $global.namespace | ternary $global.services_namespace (tpl ($global.namespace | toString) .) }}
{{- $release_name := .Release.Name }}
{{- $keywords := .Chart.Keywords }}

# Iterate over all volumes
{{- range $volume := .Values.global.dynamicVolumes }}
  {{- if not $volume.use_existing_pvc }} 
    {{- $postfix := (has "kaapanamultiinstallable" $keywords) | ternary (printf "-%s" $release_name) "" }}
    {{- $storage_class := $global.storage_class_fast | default "default" -}}
    {{- /* Volumes of multi-installable apps get their own class so that their Released PVs
           can be told apart from platform volumes (see released-volume-archiver). */}}
    {{- if has "kaapanamultiinstallable" $keywords }}
      {{- $storage_class = $global.storage_class_app | default $storage_class -}}
    {{- end }}
    {{- $storage := $volume.storage -}}
    {{- $accessMode := "ReadWriteOnce" -}}

    {{- if eq $volume.storage_class "workflow" }}
      {{- $storage_class = $global.storage_class_workflow -}}
      {{- if ne $global.storage_class_workflow "kaapana-hostpath-fast-data-dir" }}
        {{- $accessMode = "ReadWriteMany" -}}
      {{- end }}

    {{- else if eq $volume.storage_class "slow" }}
      {{- $storage_class = $global.storage_class_slow -}}
      {{- $storage = $volume.storage | default $global.volume_slow_data -}}
    {{- end }}

    {{- /* Keep existing PVC's requested size. 
           A non-expandable storageclass (e.g. hostpath) forbids resizing.
           So if a chart default grew between ver.s, reconciling an existing claim to the new sizefails the deployment. 
           New PVCs still use the declared size. */}}
    {{- $pvc_name := printf "%s%s-pv-claim" $volume.name $postfix }}
    {{- $existing_pvc := lookup "v1" "PersistentVolumeClaim" $namespace $pvc_name }}
    {{- if $existing_pvc }}
      {{- $storage = $existing_pvc.spec.resources.requests.storage -}}
      {{- /* storageClassName is immutable: a claim created before storage_class_app existed keeps its class. */}}
      {{- $storage_class = $existing_pvc.spec.storageClassName | default $storage_class -}}
    {{- end }}

---
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: {{ $volume.name }}{{ $postfix }}-pv-claim
  namespace: "{{ $namespace }}"
  {{- if not (has "kaapanamultiinstallable" $keywords) }}
  annotations:
    "helm.sh/resource-policy": "keep"
  {{- end }}
spec:
  storageClassName: {{ $storage_class }}
  accessModes:
    - {{ $accessMode }}
  resources:
    requests:
      storage: {{ $storage | default "10Gi" }}
  {{- end }}
{{- end }}  
{{- end }}
