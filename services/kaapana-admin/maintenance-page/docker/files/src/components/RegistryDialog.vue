<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { availablePlatformVersions } from '@/api/kubeHelm'
import { backendMessage, errorDetail } from '@/api/http'
import { useReturnFocus } from '@/composables/useReturnFocus'
import ConfirmDialog from './ConfirmDialog.vue'

const props = defineProps<{ modelValue: boolean }>()
const emit = defineEmits<{ 'update:modelValue': [boolean] }>()

const open = computed({
  get: () => props.modelValue,
  set: (value: boolean) => emit('update:modelValue', value),
})
const restoreFocus = useReturnFocus(open)

function emptyForm() {
  return {
    container_registry_url: '',
    container_registry_username: '',
    container_registry_password: '',
    platform_name: 'kaapana-admin-chart',
    auth_url: '',
  }
}

const fields = reactive(emptyForm())
const initial = JSON.stringify(emptyForm())
const form = ref<{ validate: () => Promise<{ valid: boolean }> } | null>(null)
const loading = ref(false)
const versions = ref<string[] | null>(null)
const failure = ref<{ text: string; detail: string } | null>(null)
const discardOpen = ref(false)
const advanced = ref(false)

watch(open, (isOpen) => {
  if (!isOpen) return
  Object.assign(fields, emptyForm())
  advanced.value = false
  versions.value = null
  failure.value = null
})

const dirty = computed(() => advanced.value && JSON.stringify(fields) !== initial)

const urlRules = [
  (v: string) =>
    v.trim().length > 0 || 'Enter the registry address, for example registry.example.com/kaapana.',
  (v: string) =>
    !/^https?:\/\//.test(v.trim()) ||
    'Leave out http:// or https://, for example registry.example.com/kaapana.',
]

function requestClose() {
  if (dirty.value && versions.value === null) discardOpen.value = true
  else open.value = false
}

async function submit() {
  if (advanced.value) {
    const result = await form.value?.validate()
    if (!result?.valid) return
  }
  loading.value = true
  failure.value = null
  versions.value = null
  try {
    versions.value = await availablePlatformVersions(
      advanced.value
        ? {
            container_registry_url: fields.container_registry_url.trim(),
            platform_name: fields.platform_name.trim() || 'kaapana-admin-chart',
            encoded_auth: base64Utf8(
              `${fields.container_registry_username}:${fields.container_registry_password}`,
            ),
            auth_url: fields.auth_url.trim() || undefined,
          }
        : { platform_name: 'kaapana-admin-chart' },
    )
  } catch (error) {
    const detail = errorDetail(error)
    failure.value = {
      text:
        backendMessage(error) ?? 'Check the registry address and the credentials, then try again.',
      detail: [detail.status ? `Status: ${detail.status}` : '', detail.message, detail.body ?? '']
        .filter(Boolean)
        .join('\n'),
    }
  } finally {
    loading.value = false
  }
}

function base64Utf8(text: string): string {
  return btoa(
    Array.from(new TextEncoder().encode(text), (byte) => String.fromCharCode(byte)).join(''),
  )
}
</script>

<template>
  <v-dialog
    v-model="open"
    max-width="600"
    persistent
    scrollable
    @click:outside="requestClose"
    @after-leave="restoreFocus"
  >
    <v-card data-testid="registry-dialog" @keydown.esc.stop="requestClose">
      <v-card-title class="text-h6">Check the registry for platform versions</v-card-title>
      <v-card-text>
        <p class="text-body-2 text-medium-emphasis mb-4">
          Lists the versions of kaapana-admin-chart in this platform's own registry. Nothing is
          downloaded or installed.
        </p>
        <v-btn
          v-if="!advanced"
          variant="text"
          size="small"
          class="mb-2"
          data-testid="registry-advanced-toggle"
          @click="advanced = true"
        >
          Check a different registry…
        </v-btn>
        <v-form v-if="advanced" ref="form" @submit.prevent="submit">
          <v-text-field
            v-model="fields.container_registry_url"
            label="Registry address"
            hint="Host and path, for example registry.example.com/kaapana"
            persistent-hint
            :rules="urlRules"
            class="mb-3"
            autofocus
          />
          <v-text-field
            v-model="fields.container_registry_username"
            label="Username"
            autocomplete="off"
            class="mb-3"
          />
          <v-text-field
            v-model="fields.container_registry_password"
            label="Password or token"
            type="password"
            autocomplete="off"
            class="mb-3"
          />
          <v-text-field
            v-model="fields.platform_name"
            label="Platform chart name"
            hint="Default: kaapana-admin-chart"
            persistent-hint
            class="mb-3"
          />
          <v-text-field
            v-model="fields.auth_url"
            label="Token service URL (optional)"
            hint="Leave empty to use the one the registry names"
            persistent-hint
          />
        </v-form>

        <v-alert
          v-if="failure"
          type="error"
          variant="tonal"
          class="mt-4"
          data-testid="registry-error"
        >
          <div>Could not list the versions. {{ failure.text }}</div>
          <details class="mt-2">
            <summary class="text-body-2">Technical details</summary>
            <pre class="text-caption details">{{ failure.detail }}</pre>
          </details>
        </v-alert>

        <div v-if="versions" class="mt-4" data-testid="registry-versions">
          <div class="text-subtitle-1 mb-2">
            {{
              versions.length === 0
                ? 'The registry has no versions of this chart.'
                : `${versions.length} versions found`
            }}
          </div>
          <v-chip v-for="tag in versions" :key="tag" class="mr-2 mb-2" size="small">{{
            tag
          }}</v-chip>
        </div>
      </v-card-text>
      <v-card-actions>
        <v-spacer />
        <v-btn variant="text" @click="requestClose">{{ versions ? 'Close' : 'Cancel' }}</v-btn>
        <v-btn
          color="primary"
          variant="flat"
          :loading="loading"
          data-testid="registry-submit"
          @click="submit"
        >
          {{ advanced ? 'List versions' : 'Check current registry' }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>

  <ConfirmDialog
    v-model="discardOpen"
    title="Discard your changes?"
    text="The values you entered are lost."
    cancel-label="Keep editing"
    confirm-label="Discard"
    destructive
    @confirm="open = false"
  />
</template>

<style scoped>
.details {
  white-space: pre-wrap;
  word-break: break-word;
}
</style>
