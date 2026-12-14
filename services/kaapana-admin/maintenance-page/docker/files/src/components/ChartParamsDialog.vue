<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { ExtensionParam, KaapanaChart } from '@/api/kubeHelm'
import { initialParamValues } from '@/utils/charts'
import { kaapanaIcons } from '@/utils/icons'
import { useReturnFocus } from '@/composables/useReturnFocus'
import ConfirmDialog from './ConfirmDialog.vue'

const props = defineProps<{
  modelValue: boolean
  chart: KaapanaChart | null
  version: string
  actionLabel: string
  requireAll?: boolean
  changedOnly?: boolean
}>()
const emit = defineEmits<{
  'update:modelValue': [boolean]
  submit: [values: Record<string, unknown>]
}>()

const open = computed({
  get: () => props.modelValue,
  set: (value: boolean) => emit('update:modelValue', value),
})
const restoreFocus = useReturnFocus(open)

const params = computed<Record<string, ExtensionParam>>(() => props.chart?.extension_params ?? {})
const values = ref<Record<string, unknown>>({})
const initial = ref('')
const form = ref<{ validate: () => Promise<{ valid: boolean }> } | null>(null)
const discardOpen = ref(false)

watch(open, (isOpen) => {
  if (!isOpen) return
  values.value = initialParamValues(params.value)
  initial.value = JSON.stringify(values.value)
})

function changedValues(): Record<string, unknown> {
  const start = JSON.parse(initial.value) as Record<string, unknown>
  return Object.fromEntries(
    Object.entries(values.value).filter(
      ([key, value]) => JSON.stringify(value ?? null) !== JSON.stringify(start[key] ?? null),
    ),
  )
}

const dirty = computed(() => JSON.stringify(values.value) !== initial.value)

function label(key: string, param: ExtensionParam) {
  return param.definition ? `${param.definition} (${key})` : key
}

function isRequired(param: ExtensionParam) {
  return props.requireAll || param.required === true
}

function rules(key: string, param: ExtensionParam) {
  if (!isRequired(param)) return []
  const name = label(key, param)
  if (param.type === 'list_multi') {
    return [
      (v: unknown) =>
        (Array.isArray(v) && v.length > 0) || `Choose at least one value for ${name}.`,
    ]
  }
  if (param.type === 'list_single') {
    return [
      (v: unknown) => (v !== null && v !== undefined && v !== '') || `Choose a value for ${name}.`,
    ]
  }
  return [(v: unknown) => String(v ?? '').trim().length > 0 || `Enter a value for ${name}.`]
}

function requestClose() {
  if (dirty.value) discardOpen.value = true
  else open.value = false
}

async function submit() {
  const result = await form.value?.validate()
  if (!result?.valid) return
  open.value = false
  emit('submit', props.changedOnly ? changedValues() : { ...values.value })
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
    <v-card data-testid="params-dialog" @keydown.esc.stop="requestClose">
      <v-card-title class="text-h6 text-wrap">
        {{ actionLabel }} {{ chart?.name }} {{ version }}
      </v-card-title>
      <v-card-text>
        <v-alert
          v-if="changedOnly"
          type="info"
          variant="tonal"
          density="compact"
          class="mb-4"
          data-testid="changed-only-note"
        >
          The fields start with the chart's defaults. Only the fields you change are sent, all other
          settings keep their current values on this server.
        </v-alert>
        <v-form ref="form" @submit.prevent="submit">
          <template v-for="(param, key) in params" :key="key">
            <div v-if="param.type === 'group_name'" class="text-subtitle-1 mt-2 mb-2">
              {{ param.default }}
            </div>
            <div v-else-if="param.type === 'doc'" class="mb-4">
              <div class="text-h6 mb-1">{{ param.title }}</div>
              <div v-if="param.html" class="text-body-2" v-html="param.html" />
            </div>
            <v-text-field
              v-else-if="param.type === 'string'"
              v-model="values[key]"
              :label="label(String(key), param)"
              :rules="rules(String(key), param)"
              clearable
              class="mb-2"
            >
              <template v-if="param.help" #append>
                <v-tooltip location="end" max-width="360">
                  <template #activator="{ props: tip }">
                    <v-icon
                      v-bind="tip"
                      :icon="kaapanaIcons.help"
                      :aria-label="`Help for ${key}`"
                    />
                  </template>
                  <div v-html="param.help" />
                </v-tooltip>
              </template>
            </v-text-field>
            <v-checkbox
              v-else-if="param.type === 'bool' || param.type === 'boolean'"
              v-model="values[key]"
              :label="label(String(key), param)"
              hide-details
              class="mb-2"
            >
              <template v-if="param.help" #append>
                <v-tooltip location="end" max-width="360">
                  <template #activator="{ props: tip }">
                    <v-icon
                      v-bind="tip"
                      :icon="kaapanaIcons.help"
                      :aria-label="`Help for ${key}`"
                    />
                  </template>
                  <div v-html="param.help" />
                </v-tooltip>
              </template>
            </v-checkbox>
            <v-select
              v-else-if="param.type === 'list_single' || param.type === 'list_multi'"
              v-model="values[key]"
              :items="Array.isArray(param.value) ? param.value : []"
              :label="label(String(key), param)"
              :rules="rules(String(key), param)"
              :multiple="param.type === 'list_multi'"
              :chips="param.type === 'list_multi'"
              :closable-chips="param.type === 'list_multi'"
              clearable
              class="mb-2"
            >
              <template v-if="param.help" #append>
                <v-tooltip location="end" max-width="360">
                  <template #activator="{ props: tip }">
                    <v-icon
                      v-bind="tip"
                      :icon="kaapanaIcons.help"
                      :aria-label="`Help for ${key}`"
                    />
                  </template>
                  <div v-html="param.help" />
                </v-tooltip>
              </template>
            </v-select>
          </template>
        </v-form>
      </v-card-text>
      <v-card-actions>
        <v-spacer />
        <v-btn variant="text" @click="requestClose">Cancel</v-btn>
        <v-btn color="primary" variant="flat" data-testid="params-submit" @click="submit">
          {{ actionLabel }}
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
