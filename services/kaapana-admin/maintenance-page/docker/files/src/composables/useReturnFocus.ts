import { watch, type Ref } from 'vue'

export function useReturnFocus(open: Ref<boolean>) {
  let opener: HTMLElement | null = null
  watch(
    open,
    (isOpen) => {
      if (isOpen) opener = document.activeElement as HTMLElement | null
    },
    { immediate: true },
  )
  return function restoreFocus() {
    if (opener && document.contains(opener)) opener.focus()
    opener = null
  }
}
