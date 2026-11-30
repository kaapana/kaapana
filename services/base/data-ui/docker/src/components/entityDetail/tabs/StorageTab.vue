<script setup lang="ts">
import { isAxiosError } from 'axios'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import type { DataEntity } from '@/types/domain'
import type { StorageFile, StorageLocation } from '@/types/storage'
import {
  buildStorageFileUrl,
  buildStorageLocationDownloadUrl,
  fetchStorageFileBlob,
  fetchStorageFiles,
  fetchStorageLocations,
} from '@/services/api'

interface TreeItem {
  id: string
  title: string
  size?: number | null
  readable?: boolean
  children?: TreeItem[]
}

type Preview = { kind: 'text'; text: string } | { kind: 'image'; url: string }

const props = defineProps<{
  entity: DataEntity
  formatSize: (size?: number | null) => string
  formatDateTime: (value?: string | null) => string
}>()

const PREVIEW_MAX_BYTES = 1024 * 1024
const TEXT_EXTENSIONS = ['txt', 'json', 'csv', 'yaml', 'yml', 'log']
// No SVG: an SVG can carry script.
const IMAGE_TYPES = new Map([
  ['png', 'image/png'],
  ['jpg', 'image/jpeg'],
  ['jpeg', 'image/jpeg'],
  ['gif', 'image/gif'],
  ['webp', 'image/webp'],
])
const STORE_ICONS: Record<string, string> = {
  s3: 'mdi-bucket-outline',
  pacs: 'mdi-hospital-box-outline',
}

const locations = ref<StorageLocation[] | null>(null)
const locationsError = ref<string | null>(null)
const noDataRead = ref(false)
const selectedLocationId = ref<string | null>(null)
const files = ref<StorageFile[] | null>(null)
const filesError = ref<string | null>(null)
const activated = ref<string[]>([])
const preview = ref<Preview | null>(null)
const previewLoading = ref(false)
const previewError = ref<string | null>(null)
// Bumped by every load; an older load's answer is dropped.
let locationsSeq = 0
let filesSeq = 0
let previewSeq = 0

const topPrecedence = computed(() => {
  const ranks = (locations.value ?? [])
    .map((location) => location.download_precedence)
    .filter((rank): rank is number => rank !== null)
  return ranks.length ? Math.max(...ranks) : null
})

// storage-api refuses to download an entity with a location in a store it no longer has.
const storeMissing = computed(() =>
  (locations.value ?? []).some((location) => location.type === null),
)

const tree = computed(() => buildTree(files.value ?? []))

const selectedFile = computed<StorageFile | null>(() => {
  const list = files.value
  if (list?.length === 1) {
    return list[0]!
  }
  return list?.find((file) => file.path === activated.value[0]) ?? null
})

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error ? error.message : fallback
}

function fileName(path: string): string {
  return path.slice(path.lastIndexOf('/') + 1)
}

function extensionOf(path: string): string {
  const name = fileName(path)
  const dot = name.lastIndexOf('.')
  return dot > 0 ? name.slice(dot + 1).toLowerCase() : ''
}

function previewKind(file: StorageFile): Preview['kind'] | null {
  if (!file.readable || file.size === null || file.size > PREVIEW_MAX_BYTES) {
    return null
  }
  const extension = extensionOf(file.path)
  if (TEXT_EXTENSIONS.includes(extension)) {
    return 'text'
  }
  return IMAGE_TYPES.has(extension) ? 'image' : null
}

function buildTree(list: StorageFile[]): TreeItem[] {
  const roots: TreeItem[] = []
  const folders = new Map<string, TreeItem>()
  for (const file of list) {
    const parts = file.path.split('/')
    let level = roots
    for (let depth = 1; depth < parts.length; depth += 1) {
      // A trailing slash keeps a folder's id apart from any file path.
      const id = `${parts.slice(0, depth).join('/')}/`
      let folder = folders.get(id)
      if (!folder) {
        folder = { id, title: parts[depth - 1]!, children: [] }
        folders.set(id, folder)
        level.push(folder)
      }
      level = folder.children!
    }
    level.push({
      id: file.path,
      title: parts[parts.length - 1]!,
      size: file.size,
      readable: file.readable,
    })
  }
  return roots
}

function isFolder(item: unknown): boolean {
  return (item as TreeItem).children !== undefined
}

function isUnreadable(item: unknown): boolean {
  return (item as TreeItem).readable === false
}

function sizeOf(item: unknown): number | null {
  return (item as TreeItem).size ?? null
}

function storeIcon(location: StorageLocation): string {
  return STORE_ICONS[location.type ?? ''] ?? 'mdi-help-circle-outline'
}

function locatorSummary(location: StorageLocation): string {
  const { locator } = location
  if (location.type === 's3') {
    return String(locator.key)
  }
  if (location.type === 'pacs') {
    return `Study ${String(locator.study_uid)} · Series ${String(locator.series_uid)}`
  }
  return Object.entries(locator)
    .map(([key, value]) => `${key}: ${String(value)}`)
    .join(' · ')
}

function servesDownloads(location: StorageLocation): boolean {
  return (
    !storeMissing.value &&
    location.download_precedence !== null &&
    location.download_precedence === topPrecedence.value
  )
}

function locationDownloadUrl(location: StorageLocation): string {
  return buildStorageLocationDownloadUrl(props.entity.id, location.id)
}

function fileUrl(file: StorageFile): string {
  return buildStorageFileUrl(props.entity.id, selectedLocationId.value!, file.path)
}

async function loadLocations() {
  const seq = ++locationsSeq
  try {
    const listed = await fetchStorageLocations(props.entity.id)
    if (seq === locationsSeq) {
      locations.value = listed
      selectedLocationId.value = listed[0]?.id ?? null
    }
  } catch (error) {
    if (seq === locationsSeq) {
      if (isAxiosError(error) && error.response?.status === 403) {
        noDataRead.value = true
      } else {
        locationsError.value = errorMessage(error, 'Failed to load the locations')
      }
    }
  }
}

async function loadFiles(locationId: string) {
  const seq = ++filesSeq
  try {
    const listed = await fetchStorageFiles(props.entity.id, locationId)
    if (seq === filesSeq) {
      files.value = listed
    }
  } catch (error) {
    if (seq === filesSeq) {
      filesError.value = errorMessage(error, 'Failed to list the files')
    }
  }
}

async function loadPreview(file: StorageFile, kind: Preview['kind']) {
  const seq = previewSeq
  previewLoading.value = true
  try {
    const blob = await fetchStorageFileBlob(props.entity.id, selectedLocationId.value!, file.path)
    let text = kind === 'text' ? await blob.text() : ''
    if (seq !== previewSeq) {
      return
    }
    if (kind === 'image') {
      // Served as application/octet-stream; the image needs its own type to render.
      const image = new Blob([blob], { type: IMAGE_TYPES.get(extensionOf(file.path)) })
      preview.value = { kind, url: URL.createObjectURL(image) }
      return
    }
    if (extensionOf(file.path) === 'json') {
      try {
        text = JSON.stringify(JSON.parse(text), null, 2)
      } catch {
        // shown as it is
      }
    }
    preview.value = { kind, text }
  } catch (error) {
    if (seq === previewSeq) {
      previewError.value = errorMessage(error, 'Failed to load the preview')
    }
  } finally {
    if (seq === previewSeq) {
      previewLoading.value = false
    }
  }
}

function clearPreview() {
  previewSeq += 1
  if (preview.value?.kind === 'image') {
    URL.revokeObjectURL(preview.value.url)
  }
  preview.value = null
  previewError.value = null
  previewLoading.value = false
}

watch(
  () => props.entity.id,
  () => {
    locations.value = null
    locationsError.value = null
    noDataRead.value = false
    selectedLocationId.value = null
    void loadLocations()
  },
  { immediate: true },
)

watch(selectedLocationId, (locationId) => {
  filesSeq += 1
  files.value = null
  filesError.value = null
  activated.value = []
  if (locationId) {
    void loadFiles(locationId)
  }
})

watch(selectedFile, (file) => {
  clearPreview()
  const kind = file && previewKind(file)
  if (file && kind) {
    void loadPreview(file, kind)
  }
})

onBeforeUnmount(clearPreview)
</script>

<template>
  <div class="storage-tab">
    <v-alert v-if="noDataRead" type="info" variant="tonal" density="compact">
      You can see this entity but not its files: that needs the data read right in its project.
    </v-alert>
    <v-alert v-else-if="locationsError" type="error" variant="tonal" density="compact">
      Could not load the storage locations: {{ locationsError }}
    </v-alert>
    <div v-else-if="!locations" class="d-flex justify-center py-6">
      <v-progress-circular indeterminate color="primary" />
    </div>
    <v-empty-state
      v-else-if="!locations.length"
      icon="mdi-database-off-outline"
      title="No locations recorded"
      text="storage-api records where the entity's files lie once they are uploaded or registered."
    />
    <div v-else class="storage-tab__panes">
      <section>
        <v-alert v-if="storeMissing" type="warning" variant="tonal" density="compact" class="mb-3">
          A location's store is not configured; downloads of this entity fail.
        </v-alert>
        <div class="text-subtitle-1 mb-2">Locations</div>
        <v-list density="comfortable" lines="three" class="location-list">
          <v-list-item
            v-for="location in locations"
            :key="location.id"
            class="location-row"
            color="primary"
            :active="location.id === selectedLocationId"
            @click="selectedLocationId = location.id"
          >
            <template #prepend>
              <v-icon :icon="storeIcon(location)" />
            </template>
            <v-list-item-title class="d-flex align-center flex-wrap ga-2">
              <span class="location-row__store font-weight-medium">{{ location.store }}</span>
              <v-chip size="x-small" variant="tonal">
                {{ location.type ?? 'store not configured' }}
              </v-chip>
              <v-chip size="x-small" variant="outlined">
                precedence {{ location.download_precedence ?? '—' }}
              </v-chip>
              <v-chip
                v-if="servesDownloads(location)"
                size="x-small"
                color="success"
                prepend-icon="mdi-download-circle-outline"
              >
                Serves downloads
              </v-chip>
            </v-list-item-title>
            <v-list-item-subtitle class="location-row__locator">
              {{ locatorSummary(location) }}
            </v-list-item-subtitle>
            <v-list-item-subtitle>
              Recorded {{ formatDateTime(location.created_at) }}
            </v-list-item-subtitle>
            <template #append>
              <v-btn
                icon="mdi-download"
                variant="text"
                size="small"
                color="primary"
                :href="locationDownloadUrl(location)"
                target="_blank"
                rel="noopener"
                aria-label="Download location"
                @click.stop
              />
            </template>
          </v-list-item>
        </v-list>
      </section>

      <section class="storage-tab__content">
        <v-alert v-if="filesError" type="error" variant="tonal" density="compact">
          Could not list the files: {{ filesError }}
        </v-alert>
        <div v-else-if="!files" class="d-flex justify-center py-6">
          <v-progress-circular indeterminate color="primary" />
        </div>
        <div v-else-if="!files.length" class="text-medium-emphasis">No files in this location</div>
        <template v-else>
          <v-treeview
            v-if="files.length > 1"
            v-model:activated="activated"
            :items="tree"
            item-value="id"
            item-title="title"
            activatable
            active-strategy="single-leaf"
            open-on-click
            density="compact"
            class="file-tree"
          >
            <template #prepend="{ item }">
              <v-icon
                :icon="isFolder(item) ? 'mdi-folder-outline' : 'mdi-file-outline'"
                size="small"
              />
            </template>
            <template #append="{ item }">
              <template v-if="!isFolder(item)">
                <v-icon
                  v-if="isUnreadable(item)"
                  icon="mdi-alert-outline"
                  size="small"
                  color="warning"
                  class="mr-1"
                />
                <span class="text-caption text-medium-emphasis">
                  {{ formatSize(sizeOf(item)) }}
                </span>
              </template>
            </template>
          </v-treeview>

          <v-card v-if="selectedFile" variant="outlined" class="file-detail">
            <v-card-item>
              <v-card-title class="file-detail__name">
                {{ fileName(selectedFile.path) }}
              </v-card-title>
              <v-card-subtitle>
                {{ selectedFile.path }} · {{ formatSize(selectedFile.size) }}
              </v-card-subtitle>
              <template v-if="selectedFile.readable" #append>
                <v-btn
                  variant="text"
                  size="small"
                  color="primary"
                  prepend-icon="mdi-download"
                  :href="fileUrl(selectedFile)"
                  target="_blank"
                  rel="noopener"
                >
                  Download
                </v-btn>
              </template>
            </v-card-item>
            <v-card-text>
              <div v-if="!selectedFile.readable" class="text-caption text-warning">
                This file's name is not a safe path, so it can't be served.
              </div>
              <v-progress-linear v-else-if="previewLoading" indeterminate color="primary" />
              <v-alert v-else-if="previewError" type="error" variant="tonal" density="compact">
                Could not load the preview: {{ previewError }}
              </v-alert>
              <pre v-else-if="preview?.kind === 'text'" class="file-preview file-preview--text">{{
                preview.text
              }}</pre>
              <img
                v-else-if="preview?.kind === 'image'"
                :src="preview.url"
                :alt="fileName(selectedFile.path)"
                class="file-preview file-preview--image"
              />
              <div v-else class="text-caption text-medium-emphasis">
                No preview: only text and image files of a known size up to 1 MiB are shown here.
              </div>
            </v-card-text>
          </v-card>
          <div v-else class="text-medium-emphasis mt-3">Select a file to see it.</div>
        </template>
      </section>
    </div>
  </div>
</template>

<style scoped>
.storage-tab__panes {
  display: grid;
  grid-template-columns: minmax(0, 2fr) minmax(0, 3fr);
  gap: 24px;
}

@media (max-width: 900px) {
  .storage-tab__panes {
    grid-template-columns: minmax(0, 1fr);
  }
}

.storage-tab__content {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-width: 0;
}

.location-list {
  padding: 0;
  background: transparent;
}

.location-row__locator {
  font-family:
    'Fira Code', 'SFMono-Regular', Menlo, Monaco, Consolas, 'Liberation Mono', 'Courier New',
    monospace;
  overflow-wrap: anywhere;
}

.file-tree {
  max-height: 320px;
  overflow: auto;
}

.file-detail__name {
  word-break: break-all;
  white-space: normal;
}

.file-preview {
  display: block;
  max-height: 420px;
}

.file-preview--text {
  margin: 0;
  padding: 12px;
  overflow: auto;
  border-radius: 8px;
  background: rgba(var(--v-theme-on-surface), 0.04);
  font-family:
    'Fira Code', 'SFMono-Regular', Menlo, Monaco, Consolas, 'Liberation Mono', 'Courier New',
    monospace;
  font-size: 0.8rem;
}

.file-preview--image {
  max-width: 100%;
  object-fit: contain;
}
</style>
