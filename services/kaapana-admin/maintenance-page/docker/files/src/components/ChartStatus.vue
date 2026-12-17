<script setup lang="ts">
import { computed } from 'vue'
import type { HelmDeployment } from '@/api/kubeHelm'
import { helmStatusText, kubeStatusText, stateLabel, type ChartState } from '@/utils/charts'
import { kaapanaIcons } from '@/utils/icons'

const props = defineProps<{ state: ChartState; deployment?: HelmDeployment }>()

const detail = computed(() => {
  const parts: string[] = []
  const helm = helmStatusText(props.deployment)
  const kube = kubeStatusText(props.deployment)
  if (helm) parts.push(`Helm: ${helm}`)
  if (kube) parts.push(`Kubernetes: ${kube}`)
  return parts.join(' · ')
})
</script>

<template>
  <div data-testid="status" class="py-1">
    <div class="d-flex align-center ga-2">
      <v-progress-circular
        v-if="state === 'pending'"
        indeterminate
        size="16"
        width="2"
        color="primary"
      />
      <v-icon
        v-else-if="state === 'ready'"
        :icon="kaapanaIcons.success"
        color="success"
        size="small"
      />
      <v-icon
        v-else-if="state === 'failed'"
        :icon="kaapanaIcons.error"
        color="error"
        size="small"
      />
      <span :class="state === 'available' ? 'text-medium-emphasis' : ''">{{
        stateLabel(state)
      }}</span>
    </div>
    <div v-if="detail" class="text-caption text-medium-emphasis" data-testid="status-detail">
      {{ detail }}
    </div>
  </div>
</template>
