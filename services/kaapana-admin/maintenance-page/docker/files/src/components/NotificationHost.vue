<script setup lang="ts">
import { computed, watch } from 'vue'
import { useNotifyStore, type Notification } from '@/stores/notify'
import { kaapanaIcons } from '@/utils/icons'

const notify = useNotifyStore()
const timers = new Map<number, number>()

watch(
  () => notify.items.map((item) => item.id),
  (ids) => {
    for (const item of notify.items) {
      if (timers.has(item.id)) continue
      const timeout = item.kind === 'error' ? 10_000 : 5_000
      timers.set(
        item.id,
        window.setTimeout(() => notify.dismiss(item.id), timeout),
      )
    }
    for (const id of [...timers.keys()]) {
      if (!ids.includes(id)) {
        window.clearTimeout(timers.get(id))
        timers.delete(id)
      }
    }
  },
)

const detailsOpen = computed({
  get: () => notify.details !== null,
  set: (open: boolean) => {
    if (!open) notify.details = null
  },
})

const detailsText = computed(() => {
  const detail = notify.details?.detail
  if (!detail) return ''
  return [
    detail.status !== undefined ? `Status: ${detail.status}` : '',
    detail.url ? `Request: ${detail.url}` : '',
    `Message: ${detail.message}`,
    detail.body ? `Response:\n${detail.body}` : '',
  ]
    .filter(Boolean)
    .join('\n')
})

function iconFor(item: Notification) {
  return item.kind === 'error'
    ? kaapanaIcons.error
    : item.kind === 'success'
      ? kaapanaIcons.success
      : kaapanaIcons.info
}

function copyDetails() {
  void navigator.clipboard?.writeText(`${notify.details?.title}\n${detailsText.value}`)
}
</script>

<template>
  <div class="notifications" role="status" aria-live="polite">
    <v-card
      v-for="item in notify.items"
      :key="item.id"
      class="notification mb-2"
      :color="item.kind === 'error' ? 'error' : 'surface-variant'"
      elevation="5"
      data-testid="notification"
      :role="item.detail ? 'button' : undefined"
      :tabindex="item.detail ? 0 : undefined"
      @click="item.detail && notify.showDetails(item)"
      @keydown.enter="item.detail && notify.showDetails(item)"
    >
      <div class="d-flex align-start pa-3 ga-3">
        <v-icon :icon="iconFor(item)" size="small" class="mt-1" />
        <div class="flex-grow-1">
          <div class="text-body-1">{{ item.title }}</div>
          <div v-if="item.text" class="text-body-2">{{ item.text }}</div>
          <div v-if="item.detail" class="text-caption">Select to see the details.</div>
        </div>
        <v-btn
          :icon="kaapanaIcons.close"
          variant="text"
          size="small"
          density="comfortable"
          aria-label="Dismiss notification"
          @click.stop="notify.dismiss(item.id)"
        />
      </div>
    </v-card>
  </div>

  <v-dialog v-model="detailsOpen" max-width="600">
    <v-card v-if="notify.details" data-testid="failure-details">
      <v-card-title class="text-h6 text-wrap">{{ notify.details.title }}</v-card-title>
      <v-card-text>
        <p v-if="notify.details.text" class="text-body-1 mb-3">{{ notify.details.text }}</p>
        <pre class="details text-body-2 pa-3 bg-surface-light rounded">{{ detailsText }}</pre>
      </v-card-text>
      <v-card-actions>
        <v-btn :prepend-icon="kaapanaIcons.copy" variant="text" @click="copyDetails"
          >Copy details</v-btn
        >
        <v-spacer />
        <v-btn variant="text" @click="detailsOpen = false">Close</v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>

<style scoped>
.notifications {
  position: fixed;
  right: 16px;
  bottom: 48px;
  width: 380px;
  max-width: calc(100vw - 32px);
  z-index: 2500;
}
.notification[role='button'] {
  cursor: pointer;
}
.details {
  white-space: pre-wrap;
  word-break: break-word;
  max-height: 320px;
  overflow: auto;
}
</style>
