import { onBeforeUnmount, onMounted } from 'vue'

export function usePolling(task: () => Promise<unknown>, intervalMs: number) {
  let timer: number | undefined
  let running = false

  async function tick() {
    if (running) return
    running = true
    try {
      await task()
    } finally {
      running = false
    }
  }

  onMounted(() => {
    void tick()
    timer = window.setInterval(() => void tick(), intervalMs)
  })
  onBeforeUnmount(() => window.clearInterval(timer))

  return { refresh: tick }
}
