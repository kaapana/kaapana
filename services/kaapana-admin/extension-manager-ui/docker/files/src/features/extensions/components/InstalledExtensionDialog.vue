<script setup lang="ts">
import { computed, ref } from 'vue'
import { ConfirmDialog } from '@kaapana/base-ui'
import BaseDetailDialog from '@/shared/components/BaseDetailDialog.vue'
import DetailMetaLine from '@/shared/components/DetailMetaLine.vue'
import ExtensionManifestDetails from '@/shared/components/ExtensionManifestDetails.vue'
import SourceDetailsSection, {
  type SourceDetailsRow,
} from '@/shared/components/SourceDetailsSection.vue'
import StatusIndicator from '@/shared/components/StatusIndicator.vue'
import type { InstalledExtension } from '@/shared/types/apiSchemas'
import { plural, presentExtensionStatus, UNINSTALLABLE_STATUSES } from '@/shared/utils/status'

const props = defineProps<{
  extension: InstalledExtension | null
  uninstalling: boolean
}>()

const emit = defineEmits<{
  (event: 'close'): void
  (event: 'uninstall'): void
}>()

const showUninstallConfirm = ref(false)

const status = computed(() =>
  props.extension ? presentExtensionStatus(props.extension.status) : null,
)
const canBeUninstalled = computed(() =>
  Boolean(props.extension && UNINSTALLABLE_STATUSES.includes(props.extension.status)),
)
const showsUninstall = computed(() => props.extension?.status !== 'uninstalled')
const pendingUpdateText = computed(() => {
  const target = props.extension?.pending_update?.manifest.version
  if (!target) return null
  if (props.extension?.status !== 'update_failed') return `Updating to version ${target}.`
  return `The update to version ${target} failed. Contents with an older installed version below were not updated; retry the update from the catalog or upload the archive again.`
})
const repositoryName = computed(() => props.extension?.repository_name ?? '')
const detached = computed(() => Boolean(props.extension && !props.extension.repository_id))

const uninstallTitle = computed(() => `Uninstall "${props.extension?.manifest.displayName ?? ''}"?`)
const uninstallText = computed(() => {
  const extension = props.extension
  if (!extension) return ''
  const contents = extension.contents.map((content) => content.name)
  const what = contents.length
    ? `the ${plural(contents.length, 'item')} it installed (${contents.join(', ')})`
    : 'everything it installed'
  return `Version ${extension.manifest.version} from ${repositoryName.value} and ${what} are removed from the platform. Workflows it provided can no longer be started.`
})

const sourceRows = computed<SourceDetailsRow[]>(() => {
  const extension = props.extension
  if (!extension) return []
  return [
    { label: 'Repository', value: repositoryName.value },
    { label: 'URL', value: extension.repository_url },
    { label: 'Tag', value: extension.tag },
  ]
})

const advancedSourceRows = computed<SourceDetailsRow[]>(() => {
  const extension = props.extension
  if (!extension) return []
  const rows: SourceDetailsRow[] = []
  if (extension.repository_id) rows.push({ label: 'Repository ID', value: extension.repository_id })
  rows.push({ label: 'Installation ID', value: extension.id })
  return rows
})
</script>

<template>
  <BaseDetailDialog :open="Boolean(props.extension)" @close="emit('close')">
    <template v-if="props.extension" #header>
      <div class="text-h6 text-wrap">{{ props.extension.manifest.displayName }}</div>
      <DetailMetaLine
        class="text-body-2 text-medium-emphasis"
        :items="[repositoryName, props.extension.manifest.version]"
      />
      <v-alert
        v-if="detached"
        type="warning"
        variant="tonal"
        density="compact"
        class="mt-2 text-body-2"
        data-testid="detached-note"
      >
        Detached: its repository was removed. It stays installed and can be uninstalled, but not
        reinstalled or updated.
      </v-alert>
    </template>

    <template v-if="props.extension && status" #sticky>
      <div class="d-flex flex-wrap align-center ga-3 px-6 py-3">
        <StatusIndicator :status="status" class="flex-grow-1 text-body-1" />
        <v-btn
          v-if="showsUninstall"
          color="error"
          variant="tonal"
          :loading="props.uninstalling"
          :disabled="props.uninstalling || !canBeUninstalled"
          data-testid="uninstall"
          @click="showUninstallConfirm = true"
        >
          Uninstall
        </v-btn>
      </div>
      <p
        v-if="showsUninstall && !canBeUninstalled"
        class="px-6 pb-3 text-body-2 text-medium-emphasis"
        data-testid="uninstall-unavailable"
      >
        Uninstall becomes available once the current operation has finished.
      </p>
      <p
        v-if="pendingUpdateText"
        class="px-6 pb-3 text-body-2 text-medium-emphasis"
        data-testid="pending-update"
      >
        {{ pendingUpdateText }}
      </p>
    </template>

    <template v-if="props.extension" #body>
      <div class="d-flex flex-column ga-6">
        <SourceDetailsSection :rows="sourceRows" :advanced-rows="advancedSourceRows" />
        <ExtensionManifestDetails
          :extension-manifest="props.extension.manifest"
          :installed-contents="props.extension.contents"
        />
      </div>
    </template>
  </BaseDetailDialog>

  <ConfirmDialog
    v-model="showUninstallConfirm"
    color="error"
    :title="uninstallTitle"
    :text="uninstallText"
    confirm-text="Uninstall extension"
    @confirm="emit('uninstall')"
  />
</template>
