<script setup lang="ts">
import { computed } from 'vue'
import type { EntityLink } from '@/types/domain'

// A row of its own so that it renders only when its props change: a list item with slots
// renders again with every render of the tab, which made long link lists slow to refresh.
const props = defineProps<{
  link: EntityLink
  outgoing: boolean
  removable: boolean
  removing: boolean
}>()

const emit = defineEmits<{
  (e: 'navigate', id: string): void
  (e: 'remove', link: EntityLink): void
}>()

// The other end, which the row shows and opens.
const peerId = computed(() => (props.outgoing ? props.link.target_id : props.link.source_id))

const propertiesPreview = computed(() =>
  Object.keys(props.link.properties ?? {}).length
    ? JSON.stringify(props.link.properties)
    : undefined,
)
</script>

<template>
  <v-list-item :subtitle="propertiesPreview" class="link-row">
    <template #prepend>
      <v-icon color="primary" class="mr-2">
        {{ outgoing ? 'mdi-arrow-right-bold' : 'mdi-arrow-left-bold' }}
      </v-icon>
    </template>
    <v-list-item-title class="link-id" @click="emit('navigate', peerId)">
      {{ peerId }}
    </v-list-item-title>
    <template #append>
      <v-btn icon variant="text" color="primary" size="small" @click="emit('navigate', peerId)">
        <v-icon>mdi-open-in-new</v-icon>
      </v-btn>
      <v-btn
        v-if="removable"
        icon
        variant="text"
        color="error"
        size="small"
        :loading="removing"
        @click="emit('remove', link)"
      >
        <v-icon>mdi-delete</v-icon>
      </v-btn>
    </template>
  </v-list-item>
</template>

<style scoped>
.link-id {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  cursor: pointer;
  font-size: 0.9rem;
}
</style>
