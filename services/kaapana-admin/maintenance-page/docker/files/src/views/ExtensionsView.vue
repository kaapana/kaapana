<script setup lang="ts">
import { computed, ref } from 'vue'
import { listExtensions, updateExtensions } from '@/api/kubeHelm'
import { useCharts } from '@/composables/useCharts'
import { useNotifyStore } from '@/stores/notify'
import { linkHref } from '@/utils/charts'
import { kaapanaIcons, maintenanceIcons } from '@/utils/icons'
import ChartActions from '@/components/ChartActions.vue'
import ChartParamsDialog from '@/components/ChartParamsDialog.vue'
import ChartStatus from '@/components/ChartStatus.vue'
import ConfirmDialog from '@/components/ConfirmDialog.vue'
import LoadError from '@/components/LoadError.vue'

const c = useCharts('extension', listExtensions)
const notify = useNotifyStore()

const ALL_TYPES = ['Applications', 'Workflows']
const ALL_MATURITY = ['Stable', 'Experimental']
const ALL_HARDWARE = ['CPU', 'GPU']

const search = ref('')
const types = ref([...ALL_TYPES])
const maturity = ref([...ALL_MATURITY])
const hardware = ref([...ALL_HARDWARE])
const updating = ref(false)

const headers = [
  { title: 'Type', key: 'kind', sortable: false, width: 64 },
  { title: 'Name', key: 'label', sortable: true },
  { title: 'Version', key: 'version', sortable: false, width: 180 },
  { title: 'Hardware', key: 'hardware', sortable: false },
  { title: 'Status', key: 'state', sortable: false },
  { title: 'Actions', key: 'actions', sortable: false, align: 'end' as const },
]

const filtered = computed(() => {
  const term = search.value.trim().toLowerCase()
  return c.rows.value.filter((row) => {
    const chart = row.chart
    const type =
      chart.kind === 'application' ? 'Applications' : chart.kind === 'dag' ? 'Workflows' : ''
    if (!types.value.includes(type)) return false
    if (!maturity.value.includes(chart.experimental === 'yes' ? 'Experimental' : 'Stable'))
      return false
    if (!hardware.value.includes((chart.resourceRequirement ?? 'cpu').toUpperCase())) return false
    if (!term) return true
    return `${row.label} ${chart.description}`.toLowerCase().includes(term)
  })
})

const filtersActive = computed(
  () =>
    search.value.trim() !== '' ||
    types.value.length < ALL_TYPES.length ||
    maturity.value.length < ALL_MATURITY.length ||
    hardware.value.length < ALL_HARDWARE.length,
)

function clearFilters() {
  search.value = ''
  types.value = [...ALL_TYPES]
  maturity.value = [...ALL_MATURITY]
  hardware.value = [...ALL_HARDWARE]
}

async function update() {
  updating.value = true
  try {
    await updateExtensions()
    notify.success(
      'Extension update started',
      'New extensions appear in the list when the download is done.',
    )
    void c.refresh()
  } catch (error) {
    notify.failure('Could not update the extension list', error)
  } finally {
    updating.value = false
  }
}

function docsHref(documentation: string) {
  return `/docs/${documentation}`
}
</script>

<template>
  <div>
    <div class="d-flex flex-wrap align-center ga-3 mb-4">
      <div class="flex-grow-1">
        <h1 class="text-h4">Extensions</h1>
        <p class="text-body-2 text-medium-emphasis">
          Install and uninstall applications and workflows through kube-helm.
        </p>
      </div>
      <v-btn
        variant="outlined"
        :prepend-icon="kaapanaIcons.refresh"
        :loading="updating"
        data-testid="update-extensions"
        @click="update"
      >
        Update from registry
      </v-btn>
    </div>

    <LoadError
      v-if="c.loadError.value"
      :error="c.loadError.value"
      what="extensions"
      @retry="c.refresh"
    />

    <v-card elevation="2">
      <div class="d-flex flex-wrap ga-3 pa-3">
        <v-text-field
          v-model="search"
          :prepend-inner-icon="kaapanaIcons.search"
          label="Search"
          density="compact"
          hide-details
          clearable
          class="filter"
        />
        <v-select
          v-model="types"
          :items="ALL_TYPES"
          label="Type"
          multiple
          density="compact"
          hide-details
          class="filter-small"
        />
        <v-select
          v-model="maturity"
          :items="ALL_MATURITY"
          label="Maturity"
          multiple
          density="compact"
          hide-details
          class="filter-small"
        />
        <v-select
          v-model="hardware"
          :items="ALL_HARDWARE"
          label="Hardware"
          multiple
          density="compact"
          hide-details
          class="filter-small"
        />
      </div>
      <v-data-table
        :headers="headers"
        :items="filtered"
        item-value="key"
        :loading="!c.loaded.value"
        loading-text="Loading extensions…"
        :items-per-page="50"
        :sort-by="[{ key: 'label', order: 'asc' }]"
        data-testid="extensions-table"
      >
        <template #[`item.kind`]="{ item }">
          <v-icon
            :icon="item.chart.kind === 'dag' ? kaapanaIcons.workflow : maintenanceIcons.application"
            :aria-label="item.chart.kind === 'dag' ? 'Workflow' : 'Application'"
            :title="item.chart.kind === 'dag' ? 'Workflow' : 'Application'"
            color="secondary"
          />
        </template>
        <template #[`item.label`]="{ item }">
          <div class="py-1" data-testid="row" :data-release="item.key">
            <div class="d-flex align-center ga-1">
              <span>{{ item.label }}</span>
              <v-icon
                v-if="item.chart.experimental === 'yes'"
                :icon="maintenanceIcons.experimental"
                size="small"
                color="warning"
                aria-label="Experimental"
                title="Experimental"
              />
              <v-btn
                v-if="item.chart.annotations?.documentation"
                :href="docsHref(item.chart.annotations.documentation)"
                target="_blank"
                rel="noopener"
                :icon="kaapanaIcons.info"
                variant="text"
                size="small"
                density="comfortable"
                :aria-label="`Documentation of ${item.label}`"
              />
              <v-btn
                v-for="link in item.chart.links ?? []"
                :key="link"
                :href="linkHref(link)"
                target="_blank"
                rel="noopener"
                :icon="kaapanaIcons.externalLink"
                variant="text"
                size="small"
                density="comfortable"
                :aria-label="`Open ${item.label} at ${link}`"
              />
            </div>
            <div class="text-body-2 text-medium-emphasis description">
              {{ item.chart.description }}
            </div>
          </div>
        </template>
        <template #[`item.version`]="{ item }">
          <span v-if="item.locked || item.chart.versions.length < 2">{{ item.version }}</span>
          <v-select
            v-else
            :model-value="item.version"
            :items="item.chart.versions"
            density="compact"
            variant="plain"
            hide-details
            :aria-label="`Version of ${item.label}`"
            @update:model-value="(v: string) => c.selectVersion(item.chart, v)"
          />
        </template>
        <template #[`item.hardware`]="{ item }">
          {{ (item.chart.resourceRequirement ?? 'cpu').toUpperCase() }}
        </template>
        <template #[`item.state`]="{ item }">
          <ChartStatus :state="item.state" :deployment="item.deployment" />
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
        <template #no-data>
          <div class="py-6 text-center" data-testid="empty-state">
            <template v-if="c.loadError.value">The extensions could not be loaded.</template>
            <template v-else-if="c.charts.value.length > 0 && filtersActive">
              <div>No extension matches the search or the filters.</div>
              <v-btn variant="text" class="mt-2" @click="clearFilters">Clear filters</v-btn>
            </template>
            <template v-else>
              kube-helm found no extensions in its chart cache. Use Update from registry to download
              them.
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
  </div>
</template>

<style scoped>
.filter {
  max-width: 320px;
  min-width: 200px;
}
.filter-small {
  max-width: 220px;
  min-width: 160px;
}
.description {
  max-width: 60ch;
}
</style>
