<script setup lang="ts">
import { computed } from 'vue'
import { backendMessage, errorDetail } from '@/api/http'
import { kaapanaIcons } from '@/utils/icons'

const props = defineProps<{ error: unknown; what: string }>()
defineEmits<{ retry: [] }>()

const detail = computed(() => {
  const d = errorDetail(props.error)
  return [
    d.status !== undefined ? `Status: ${d.status}` : '',
    d.url ? `Request: ${d.url}` : '',
    d.message,
    d.body ?? '',
  ]
    .filter(Boolean)
    .join('\n')
})
</script>

<template>
  <v-alert type="error" variant="tonal" class="mb-4" data-testid="load-error">
    <div>
      Could not load the {{ what }}.
      {{ backendMessage(error) ?? 'kube-helm did not answer. It retries every 5 seconds.' }}
    </div>
    <details class="mt-2">
      <summary class="text-body-2">Technical details</summary>
      <pre class="text-caption details">{{ detail }}</pre>
    </details>
    <template #append>
      <v-btn variant="text" :prepend-icon="kaapanaIcons.refresh" @click="$emit('retry')"
        >Retry</v-btn
      >
    </template>
  </v-alert>
</template>

<style scoped>
.details {
  white-space: pre-wrap;
  word-break: break-word;
}
</style>
