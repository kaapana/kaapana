import { defineStore } from 'pinia'
import { errorDetail, backendMessage, type ErrorDetail } from '@/api/http'

export interface Notification {
  id: number
  kind: 'success' | 'error' | 'info'
  title: string
  text?: string
  detail?: ErrorDetail
}

let nextId = 1

export const useNotifyStore = defineStore('notify', {
  state: () => ({
    items: [] as Notification[],
    details: null as Notification | null,
  }),
  actions: {
    push(item: Omit<Notification, 'id'>) {
      this.items.push({ ...item, id: nextId++ })
    },
    success(title: string, text?: string) {
      this.push({ kind: 'success', title, text })
    },
    failure(title: string, error: unknown, hint?: string) {
      this.push({
        kind: 'error',
        title,
        text: hint ?? backendMessage(error),
        detail: errorDetail(error),
      })
    },
    dismiss(id: number) {
      this.items = this.items.filter((item) => item.id !== id)
    },
    showDetails(item: Notification) {
      this.details = item
      this.dismiss(item.id)
    },
  },
})
