<script setup lang="ts">
import vueFilePond from 'vue-filepond'
import FilePondPluginFileValidateType from 'filepond-plugin-file-validate-type'
import 'filepond/dist/filepond.min.css'

const FilePond = vueFilePond(FilePondPluginFileValidateType)

const ACCEPTED_FILE_TYPES = [
  'application/x-compressed',
  'application/x-tar',
  'application/gzip',
  'application/x-compressed-tar',
]

const emit = defineEmits<{ uploaded: [filename: string, extension: string] }>()

const server = { url: '/kube-helm-api/filepond-upload' }

function onBeforeAddFile(file: {
  relativePath: string
  filename: string
  setMetadata: (k: string, v: string) => void
}) {
  file.setMetadata('filepath', file.relativePath === '' ? file.filename : file.relativePath)
  return true
}

function onProcessFile(error: unknown, file: { filename: string; fileExtension: string }) {
  if (error !== null) return
  emit('uploaded', file.filename, file.fileExtension)
}
</script>

<template>
  <FilePond
    allow-multiple="true"
    credits="false"
    label-idle="Upload chart (.tgz) or container (.tar) files"
    label-tap-to-undo="Remove from list"
    :accepted-file-types="ACCEPTED_FILE_TYPES"
    :server="server"
    :chunk-uploads="true"
    :chunk-force="true"
    :chunk-size="1024 * 1024"
    :before-add-file="onBeforeAddFile"
    data-testid="extension-upload"
    @processfile="onProcessFile"
  />
</template>

<style scoped>
:deep(.filepond--root) {
  font-family: inherit;
  margin-bottom: 0;
}

:deep(.filepond--panel-root) {
  background-color: rgb(var(--v-theme-surface-light));
  border: 1px dashed rgba(var(--v-border-color), var(--v-border-opacity));
  border-radius: 8px;
}

:deep(.filepond--drop-label),
:deep(.filepond--drop-label label) {
  color: rgb(var(--v-theme-on-surface));
  font-size: inherit;
}

:deep(.filepond--label-action) {
  text-decoration-color: rgb(var(--v-theme-primary));
}

:deep(.filepond--item-panel) {
  background-color: rgb(var(--v-theme-surface-variant));
}

:deep(.filepond--file) {
  color: rgb(var(--v-theme-on-surface-variant));
}
</style>
