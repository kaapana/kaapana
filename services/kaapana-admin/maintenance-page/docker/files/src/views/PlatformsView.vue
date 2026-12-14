<script setup lang="ts">
import { computed, ref } from 'vue'
import { listPlatforms } from '@/api/kubeHelm'
import { useCharts } from '@/composables/useCharts'
import { hasParams, linkHref } from '@/utils/charts'
import { kaapanaIcons, maintenanceIcons } from '@/utils/icons'
import ChartActions from '@/components/ChartActions.vue'
import ChartParamsDialog from '@/components/ChartParamsDialog.vue'
import ChartStatus from '@/components/ChartStatus.vue'
import ConfirmDialog from '@/components/ConfirmDialog.vue'
import LoadError from '@/components/LoadError.vue'
import RegistryDialog from '@/components/RegistryDialog.vue'

const c = useCharts('platform', listPlatforms)

const search = ref('')
const maturity = ref<'All' | 'Stable' | 'Experimental'>('Stable')
const registryOpen = ref(false)

const headers = [
  { title: 'Name', key: 'label', sortable: true },
  { title: 'Version', key: 'version', sortable: false, width: 180 },
  { title: 'Description', key: 'description', sortable: false },
  { title: 'Status', key: 'state', sortable: false },
  { title: 'Actions', key: 'actions', sortable: false, align: 'end' as const },
]

const filtered = computed(() => {
  const term = search.value.trim().toLowerCase()
  return c.rows.value.filter((row) => {
    if (maturity.value === 'Stable' && row.chart.experimental === 'yes') return false
    if (maturity.value === 'Experimental' && row.chart.experimental !== 'yes') return false
    if (!term) return true
    return `${row.label} ${row.chart.description}`.toLowerCase().includes(term)
  })
})

const filtersActive = computed(() => search.value.trim() !== '' || maturity.value !== 'All')

function clearFilters() {
  search.value = ''
  maturity.value = 'All'
}
</script>

<template>
  <div>
    <div class="d-flex flex-wrap align-center ga-3 mb-4">
      <div class="flex-grow-1">
        <h1 class="text-h4">Platforms</h1>
        <p class="text-body-2 text-medium-emphasis">
          Install and uninstall Kaapana platforms. This page works while the platform itself is
          unavailable.
        </p>
      </div>
      <v-btn
        variant="outlined"
        :prepend-icon="maintenanceIcons.registry"
        data-testid="open-registry"
        @click="registryOpen = true"
      >
        Check registry
      </v-btn>
    </div>

    <LoadError
      v-if="c.loadError.value"
      :error="c.loadError.value"
      what="platforms"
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
          v-model="maturity"
          :items="['All', 'Stable', 'Experimental']"
          label="Maturity"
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
        loading-text="Loading platforms…"
        :items-per-page="-1"
        hide-default-footer
        :sort-by="[{ key: 'label', order: 'asc' }]"
        data-testid="platforms-table"
      >
        <template #[`item.label`]="{ item }">
          <div class="d-flex align-center ga-1" data-testid="row" :data-release="item.key">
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
              v-for="link in (item.deployment?.links ?? []).slice(0, 2)"
              :key="link"
              :href="linkHref(link)"
              target="_blank"
              rel="noopener"
              :icon="kaapanaIcons.externalLink"
              variant="text"
              size="small"
              density="comfortable"
              :aria-label="`Open ${link}`"
            />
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
        <template #[`item.description`]="{ item }">
          <span class="text-body-2">{{ item.chart.description }}</span>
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
            :can-customize="hasParams(item.chart)"
            @install="c.install(item.chart)"
            @remove="c.remove(item.chart)"
            @force="c.remove(item.chart, true)"
            @customize="c.installCustom(item.chart)"
          />
        </template>
        <template #no-data>
          <div class="py-6 text-center" data-testid="empty-state">
            <template v-if="c.loadError.value">The platforms could not be loaded.</template>
            <template v-else-if="c.charts.value.length > 0 && filtersActive">
              <div>No platform matches the search or the maturity filter.</div>
              <v-btn variant="text" class="mt-2" @click="clearFilters">Clear filters</v-btn>
            </template>
            <template v-else> kube-helm found no platform charts in its chart cache. </template>
          </div>
        </template>
      </v-data-table>
    </v-card>

    <RegistryDialog v-model="registryOpen" />
    <ChartParamsDialog
      v-model="c.paramsOpen.value"
      :chart="c.paramsChart.value"
      :version="c.paramsVersion.value"
      action-label="Install"
      changed-only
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
  max-width: 200px;
  min-width: 160px;
}
</style>
