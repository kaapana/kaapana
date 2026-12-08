<script setup lang="ts">
import { computed } from 'vue'
import type { ExtensionManifest } from '@/shared/types/apiSchemas'
import { presentMaturity, presentRequirements } from '@/shared/utils/manifest'

const props = defineProps<{
  manifest: ExtensionManifest
}>()

const maturity = computed(() => presentMaturity(props.manifest.maturity))
const requirements = computed(() => presentRequirements(props.manifest))
</script>

<template>
  <div class="d-flex flex-wrap ga-2">
    <v-chip size="small" label variant="tonal" :color="maturity.color" data-testid="maturity">
      {{ maturity.label }}
    </v-chip>
    <v-chip
      v-for="requirement in requirements"
      :key="requirement"
      size="small"
      label
      variant="tonal"
      data-testid="requirement"
    >
      {{ requirement }}
    </v-chip>
  </div>
</template>
