<script setup lang="ts">
import { computed, ref } from 'vue'
import { useReturnFocus } from '@/composables/useReturnFocus'

const props = defineProps<{
  modelValue: boolean
  title: string
  text: string
  consequence?: string
  confirmLabel: string
  cancelLabel?: string
  destructive?: boolean
}>()
const emit = defineEmits<{ 'update:modelValue': [boolean]; confirm: [] }>()

const open = computed({
  get: () => props.modelValue,
  set: (value: boolean) => emit('update:modelValue', value),
})
const cancelButton = ref<{ $el: HTMLElement } | null>(null)
const restoreFocus = useReturnFocus(open)

function confirm() {
  open.value = false
  emit('confirm')
}
</script>

<template>
  <v-dialog
    v-model="open"
    max-width="400"
    @after-enter="cancelButton?.$el.focus()"
    @after-leave="restoreFocus"
  >
    <v-card data-testid="confirm-dialog">
      <v-card-title class="text-h6 text-wrap">{{ title }}</v-card-title>
      <v-card-text>
        <p class="text-body-1">{{ text }}</p>
        <p v-if="consequence" class="text-body-2 text-medium-emphasis mt-2">{{ consequence }}</p>
      </v-card-text>
      <v-card-actions>
        <v-spacer />
        <v-btn ref="cancelButton" variant="text" @click="open = false">
          {{ cancelLabel ?? 'Cancel' }}
        </v-btn>
        <v-btn
          :color="destructive ? 'error' : 'primary'"
          :variant="destructive ? 'text' : 'flat'"
          data-testid="confirm"
          @click="confirm"
        >
          {{ confirmLabel }}
        </v-btn>
      </v-card-actions>
    </v-card>
  </v-dialog>
</template>
