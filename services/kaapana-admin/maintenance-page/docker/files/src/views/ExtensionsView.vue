<script setup lang="ts">
import { computed, ref } from 'vue'
import { importContainer, listExtensions, updateExtensions } from '@/api/kubeHelm'
import { useCharts } from '@/composables/useCharts'
import { useNotifyStore } from '@/stores/notify'
import { helmStatusText, kubeStatusText, linkHref } from '@/utils/charts'
import { kaapanaIcons, maintenanceIcons } from '@/utils/icons'
import ChartActions from '@/components/ChartActions.vue'
import ChartParamsDialog from '@/components/ChartParamsDialog.vue'
import ConfirmDialog from '@/components/ConfirmDialog.vue'
import ExtensionUpload from '@/components/ExtensionUpload.vue'
import LoadError from '@/components/LoadError.vue'

const c = useCharts('extension', listExtensions)
type Row = (typeof c.rows.value)[number]
const notify = useNotifyStore()

const DEFAULT_FILTERS = ['Stable', 'Applications', 'Workflows', 'GPU', 'CPU']

const search = ref('')
const selectedFilters = ref<string[]>([...DEFAULT_FILTERS])
const updating = ref(false)
const confirmDownloadOpen = ref(false)

const headers = [
  { title: 'Type', key: 'kind', align: 'center' as const, sortable: false },
  { title: 'Name', key: 'label', align: 'start' as const, sortable: true },
  { title: 'Version', key: 'version', align: 'start' as const, sortable: false },
  { title: 'Maturity', key: 'experimental', align: 'center' as const, sortable: false },
  {
    title: 'Hardware requirement',
    key: 'resourceRequirement',
    align: 'start' as const,
    sortable: false,
  },
  { title: 'Action', key: 'actions', align: 'center' as const, sortable: false },
  { title: 'Ready', key: 'state', align: 'center' as const, sortable: false },
  { title: 'Links', key: 'links', align: 'center' as const, sortable: false },
]

const headerFilters: Record<string, { label: string; testId: string; options: string[] }> = {
  kind: { label: 'Filter by type', testId: 'filter-kind', options: ['Applications', 'Workflows'] },
  experimental: {
    label: 'Filter by maturity',
    testId: 'filter-maturity',
    options: ['Experimental', 'Stable'],
  },
  resourceRequirement: {
    label: 'Filter by hardware requirement',
    testId: 'filter-hardware',
    options: ['CPU', 'GPU'],
  },
}

function hardwareOf(row: Row): string {
  return (row.chart.resourceRequirement ?? 'cpu').toUpperCase()
}

function matchesFilters(row: Row): boolean {
  const filters = selectedFilters.value
  const chart = row.chart
  const maturity = chart.experimental === 'yes' ? 'Experimental' : 'Stable'
  const type =
    chart.kind === 'application' ? 'Applications' : chart.kind === 'dag' ? 'Workflows' : ''
  return filters.includes(maturity) && filters.includes(type) && filters.includes(hardwareOf(row))
}

function searchHaystack(row: Row): string {
  const chart = row.chart
  return [
    chart.kind,
    row.label,
    chart.description,
    chart.name,
    chart.releaseName,
    row.version,
    ...chart.versions,
    chart.experimental === 'yes' ? 'experimental' : 'stable',
    chart.resourceRequirement,
    ...(chart.links ?? []),
  ]
    .filter((value) => value !== null && value !== undefined && value !== '')
    .join(' ')
    .toLowerCase()
}

const filtered = computed(() => {
  const term = (search.value ?? '').trim().toLowerCase()
  return c.rows.value.filter(
    (row) => matchesFilters(row) && (!term || searchHaystack(row).includes(term)),
  )
})

const summaryLine = computed(() => {
  const total = c.rows.value.length
  const shown = filtered.value.length
  if (total === 0) {
    return c.loadError.value ? 'The extension list could not be loaded' : 'No extensions available'
  }
  const noun = total === 1 ? 'extension' : 'extensions'
  return shown === total
    ? `${total} ${noun} available`
    : `${shown} of ${total} ${noun} match the current filters`
})

function clearFilters() {
  search.value = ''
  selectedFilters.value = [...DEFAULT_FILTERS]
}

function statusTooltip(row: Row): string {
  return `Helm status: ${helmStatusText(row.deployment) || '—'} · Kubernetes status: ${kubeStatusText(row.deployment) || '—'}`
}

async function downloadLatest() {
  updating.value = true
  try {
    await updateExtensions()
    notify.success(
      'Download started',
      'The extension catalogue is being pulled from the container registry. The list updates as it completes.',
    )
    void c.refresh()
  } catch (error) {
    notify.failure('Download failed', error, 'Could not download the latest extensions.')
  } finally {
    updating.value = false
  }
}

async function onUploaded(filename: string, extension: string) {
  if (extension !== 'tar') return
  try {
    await importContainer(filename)
    notify.success('Container imported', `${filename} was imported into the platform registry.`)
  } catch (error) {
    notify.failure('Import failed', error, `Could not import ${filename}.`)
  }
}

function docsHref(documentation: string) {
  return `/docs/${documentation}`
}
</script>

<template>
  <div class="extensions-view">
    <div class="d-flex flex-wrap align-start justify-space-between ga-4 mb-4">
      <div>
        <h1 class="text-h4">Applications and workflows</h1>
        <p class="text-body-2 text-medium-emphasis mt-1" data-testid="summary">
          {{ summaryLine }}
        </p>
      </div>
      <v-btn
        color="primary"
        :prepend-icon="kaapanaIcons.refresh"
        :loading="updating"
        :disabled="updating"
        data-testid="update-extensions"
        @click="confirmDownloadOpen = true"
      >
        Download latest extensions
      </v-btn>
    </div>

    <v-card :elevation="2" class="mb-4">
      <v-card-item>
        <v-card-title>Upload an extension</v-card-title>
        <v-card-subtitle>
          Add a Helm chart (.tgz) or a container image (.tar) to this platform.
        </v-card-subtitle>
      </v-card-item>
      <v-card-text>
        <ExtensionUpload @uploaded="onUploaded" />
      </v-card-text>
    </v-card>

    <LoadError
      v-if="c.loadError.value"
      :error="c.loadError.value"
      what="extensions"
      @retry="c.refresh"
    />

    <v-card :elevation="2">
      <v-toolbar color="surface-light" flat density="comfortable">
        <v-text-field
          v-model="search"
          :prepend-inner-icon="kaapanaIcons.search"
          label="Search"
          variant="outlined"
          density="compact"
          hide-details
          clearable
          class="mx-4 extensions-search"
        />
      </v-toolbar>

      <v-divider />

      <v-data-table
        :headers="headers"
        :items="filtered"
        item-value="key"
        :loading="!c.loaded.value"
        loading-text="Loading extensions…"
        :items-per-page="-1"
        hide-default-footer
        :sort-by="[{ key: 'label', order: 'asc' }]"
        data-testid="extensions-table"
      >
        <template v-for="(filter, key) in headerFilters" :key="key" #[`header.${key}`]="{ column }">
          {{ column.title }}
          <v-menu>
            <template #activator="{ props }">
              <v-btn
                icon
                variant="text"
                size="small"
                v-bind="props"
                :data-testid="filter.testId"
                :aria-label="filter.label"
              >
                <v-icon :icon="maintenanceIcons.filter" />
              </v-btn>
            </template>
            <v-card min-width="200px" :elevation="5">
              <v-checkbox
                v-for="option in filter.options"
                :key="option"
                v-model="selectedFilters"
                color="primary"
                density="compact"
                :label="option"
                :value="option"
                hide-details
              />
            </v-card>
          </v-menu>
        </template>

        <template #[`item.kind`]="{ item }">
          <v-tooltip
            location="bottom"
            :text="
              item.chart.kind === 'dag'
                ? 'One or multiple workflows that will trigger Airflow DAGs'
                : 'An application with a user interface'
            "
          >
            <template #activator="{ props }">
              <span v-bind="props" tabindex="0" class="d-inline-flex align-center">
                <v-icon
                  :icon="
                    item.chart.kind === 'dag'
                      ? maintenanceIcons.workflow
                      : maintenanceIcons.application
                  "
                />
                <span class="d-sr-only">{{
                  item.chart.kind === 'dag' ? 'Workflow' : 'Application'
                }}</span>
              </span>
            </template>
          </v-tooltip>
        </template>

        <template #[`item.label`]="{ item }">
          <div class="d-flex align-center ga-2" data-testid="row" :data-release="item.key">
            <v-tooltip location="bottom" :text="item.chart.description">
              <template #activator="{ props }">
                <div class="d-flex flex-column" v-bind="props">
                  <span class="text-body-1 font-weight-medium">{{ item.label }}</span>
                  <span
                    class="text-caption text-medium-emphasis text-truncate extensions-description"
                    >{{ item.chart.description }}</span
                  >
                </div>
              </template>
            </v-tooltip>
            <v-tooltip
              v-if="item.chart.annotations?.documentation"
              location="bottom"
              text="Open the documentation in a new tab"
            >
              <template #activator="{ props }">
                <v-btn
                  v-bind="props"
                  icon
                  variant="text"
                  size="small"
                  color="primary"
                  :href="docsHref(item.chart.annotations.documentation)"
                  target="_blank"
                  rel="noopener"
                  :aria-label="`Documentation for ${item.label} (opens in a new tab)`"
                >
                  <v-icon :icon="kaapanaIcons.help" />
                </v-btn>
              </template>
            </v-tooltip>
          </div>
        </template>

        <template #[`item.version`]="{ item }">
          <span v-if="item.locked || item.chart.versions.length < 2">{{ item.version }}</span>
          <v-select
            v-else
            :model-value="item.version"
            :items="item.chart.versions"
            variant="underlined"
            density="compact"
            hide-details
            :aria-label="`Version of ${item.label}`"
            @update:model-value="(v: string) => c.selectVersion(item.chart, v)"
          />
        </template>

        <template #[`item.experimental`]="{ item }">
          <v-tooltip
            location="bottom"
            :text="
              item.chart.experimental === 'yes' ? 'Experimental extension' : 'Stable extension'
            "
          >
            <template #activator="{ props }">
              <span v-bind="props" tabindex="0" class="d-inline-flex align-center">
                <v-icon
                  v-if="item.chart.experimental === 'yes'"
                  color="warning"
                  :icon="maintenanceIcons.experimental"
                />
                <v-icon v-else color="success" :icon="maintenanceIcons.stable" />
                <span class="d-sr-only">{{
                  item.chart.experimental === 'yes' ? 'Experimental' : 'Stable'
                }}</span>
              </span>
            </template>
          </v-tooltip>
        </template>

        <template #[`item.resourceRequirement`]="{ item }">
          <span>{{ hardwareOf(item) }}</span>
        </template>

        <template #[`item.actions`]="{ item }">
          <ChartActions
            :chart="item.chart"
            :label="item.label"
            :state="item.state"
            :busy="!!c.busy[item.key]"
            :install-label="c.installLabel(item.chart)"
            :remove-label="c.removeLabel(item.chart)"
            @install="c.install(item.chart)"
            @remove="c.remove(item.chart)"
            @force="c.remove(item.chart, true)"
          />
        </template>

        <template #[`item.state`]="{ item }">
          <span data-testid="status">
            <v-tooltip
              v-if="item.state !== 'available'"
              location="right"
              :text="statusTooltip(item)"
            >
              <template #activator="{ props }">
                <v-progress-circular
                  v-if="item.state === 'pending'"
                  v-bind="props"
                  indeterminate
                  color="primary"
                  size="24"
                  aria-label="Installation in progress"
                />
                <span v-else v-bind="props" tabindex="0" class="d-inline-flex align-center">
                  <v-icon v-if="item.state === 'failed'" color="error" :icon="kaapanaIcons.error" />
                  <v-icon v-else color="success" :icon="kaapanaIcons.success" />
                  <span class="d-sr-only"
                    >{{ item.state === 'failed' ? 'Not ready' : 'Ready' }}.
                    {{ statusTooltip(item) }}</span
                  >
                </span>
              </template>
            </v-tooltip>
            <span v-else class="text-medium-emphasis">
              <span aria-hidden="true">—</span>
              <span class="d-sr-only">Not installed</span>
            </span>
          </span>
        </template>

        <template #[`item.links`]="{ item }">
          <v-btn
            v-for="link in item.chart.links ?? []"
            :key="link"
            icon
            variant="text"
            size="small"
            color="primary"
            :href="linkHref(link)"
            target="_blank"
            rel="noopener"
            :aria-label="`Open ${item.label} in a new tab`"
          >
            <v-icon :icon="kaapanaIcons.externalLink" />
          </v-btn>
        </template>

        <template #no-data>
          <div class="py-6 text-center" data-testid="empty-state">
            <template v-if="c.loadError.value">The extensions could not be loaded.</template>
            <template v-else-if="c.charts.value.length > 0">
              <div>No extension matches the search or the filters.</div>
              <v-btn variant="text" class="mt-2" @click="clearFilters">Clear filters</v-btn>
            </template>
            <template v-else>
              kube-helm found no extensions in its chart cache. Use Download latest extensions to
              get them.
            </template>
          </div>
        </template>
      </v-data-table>
    </v-card>

    <ChartParamsDialog
      v-model="c.paramsOpen.value"
      :chart="c.paramsChart.value"
      :version="c.paramsVersion.value"
      :action-label="c.paramsChart.value ? c.installLabel(c.paramsChart.value) : 'Install'"
      require-all
      @submit="c.submitParams"
    />
    <ConfirmDialog
      v-if="c.confirmation.value"
      v-model="c.confirmOpen.value"
      :title="c.confirmation.value.title"
      :text="c.confirmation.value.text"
      :consequence="c.confirmation.value.consequence"
      :confirm-label="c.confirmation.value.confirmLabel"
      :destructive="c.confirmation.value.destructive"
      @confirm="c.onConfirm"
    />
    <ConfirmDialog
      v-model="confirmDownloadOpen"
      title="Download the latest extensions?"
      text="Kaapana pulls the current extension catalogue from the configured container registry. This can take a few minutes. Extensions that are already installed keep running. Only the list of available extensions and versions changes."
      confirm-label="Download"
      :destructive="false"
      @confirm="downloadLatest"
    />
  </div>
</template>

<style scoped>
.extensions-view {
  max-width: 1600px;
}

.extensions-search {
  max-width: 420px;
}

.extensions-description {
  max-width: 24ch;
}
</style>
