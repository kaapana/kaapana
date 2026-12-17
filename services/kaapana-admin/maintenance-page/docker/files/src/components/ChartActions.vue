<script setup lang="ts">
import { ref } from 'vue'
import type { KaapanaChart } from '@/api/kubeHelm'
import type { ChartState } from '@/utils/charts'
import { isLaunchTemplate } from '@/utils/charts'
import { kaapanaIcons } from '@/utils/icons'

defineProps<{
  chart: KaapanaChart
  label: string
  state: ChartState
  busy: boolean
  installLabel: string
  removeLabel: string
  canCustomize?: boolean
}>()
const emit = defineEmits<{ install: []; remove: []; force: []; customize: [] }>()

const pendingMenu = ref(false)

function force() {
  pendingMenu.value = false
  emit('force')
}
</script>

<template>
  <div class="d-flex justify-center align-center ga-1">
    <template v-if="state === 'available' || isLaunchTemplate(chart)">
      <v-btn
        color="primary"
        variant="text"
        min-width="160px"
        :prepend-icon="kaapanaIcons.start"
        :loading="busy"
        :disabled="busy"
        :aria-label="`${installLabel} ${label}`"
        data-testid="install"
        @click="$emit('install')"
      >
        {{ installLabel }}
      </v-btn>
      <v-btn
        v-if="canCustomize"
        variant="text"
        size="small"
        :disabled="busy"
        :aria-label="`${installLabel} ${label} with custom settings`"
        data-testid="install-custom"
        @click="$emit('customize')"
      >
        Custom…
      </v-btn>
    </template>
    <v-menu v-else-if="state === 'pending'" v-model="pendingMenu" :close-on-content-click="false">
      <template #activator="{ props }">
        <v-btn
          variant="text"
          min-width="160px"
          v-bind="props"
          :append-icon="kaapanaIcons.expand"
          :loading="busy"
          data-testid="pending"
        >
          Pending
        </v-btn>
      </template>
      <v-card max-width="320px" class="text-left" :elevation="5">
        <v-card-title class="text-subtitle-1">Stuck in Pending?</v-card-title>
        <v-card-text class="text-body-2">
          An installation that stays pending usually means an error in the Helm chart. Forcing the
          {{ removeLabel.toLowerCase() }} skips the chart's hooks and clears the release.
        </v-card-text>
        <v-card-actions>
          <v-spacer />
          <v-btn
            color="error"
            :prepend-icon="kaapanaIcons.delete"
            :aria-label="`Force ${removeLabel.toLowerCase()} ${label}`"
            data-testid="force-remove"
            @click="force"
          >
            Force {{ removeLabel.toLowerCase() }}
          </v-btn>
        </v-card-actions>
      </v-card>
    </v-menu>
    <v-btn
      v-else
      color="error"
      variant="text"
      min-width="160px"
      :prepend-icon="kaapanaIcons.delete"
      :loading="busy"
      :disabled="busy"
      :aria-label="`${removeLabel} ${label}`"
      data-testid="remove"
      @click="$emit('remove')"
    >
      {{ removeLabel }}
    </v-btn>
  </div>
</template>
