<script setup lang="ts">
import type { KaapanaChart } from '@/api/kubeHelm'
import type { ChartState } from '@/utils/charts'
import { isLaunchTemplate } from '@/utils/charts'

defineProps<{
  chart: KaapanaChart
  label: string
  state: ChartState
  busy: boolean
  installLabel: string
  removeLabel: string
  canCustomize?: boolean
}>()
defineEmits<{ install: []; remove: []; force: []; customize: [] }>()
</script>

<template>
  <div class="d-flex justify-end ga-1">
    <v-btn
      v-if="state === 'available' || isLaunchTemplate(chart)"
      color="primary"
      variant="text"
      :loading="busy"
      :aria-label="`${installLabel} ${label}`"
      data-testid="install"
      @click="$emit('install')"
    >
      {{ installLabel }}
    </v-btn>
    <v-btn
      v-if="(state === 'available' || isLaunchTemplate(chart)) && canCustomize"
      variant="text"
      size="small"
      :loading="busy"
      :aria-label="`${installLabel} ${label} with custom settings`"
      data-testid="install-custom"
      @click="$emit('customize')"
    >
      Custom…
    </v-btn>
    <v-btn
      v-else-if="state === 'pending'"
      color="error"
      variant="text"
      :loading="busy"
      :aria-label="`Force ${removeLabel.toLowerCase()} ${label}`"
      data-testid="force-remove"
      @click="$emit('force')"
    >
      Force {{ removeLabel.toLowerCase() }}
    </v-btn>
    <v-btn
      v-else
      color="error"
      variant="text"
      :loading="busy"
      :aria-label="`${removeLabel} ${label}`"
      data-testid="remove"
      @click="$emit('remove')"
    >
      {{ removeLabel }}
    </v-btn>
  </div>
</template>
