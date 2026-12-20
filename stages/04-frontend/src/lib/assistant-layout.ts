import { computed, onBeforeUnmount, onMounted, ref, watch, type Ref } from 'vue'

export type PanelMode = 'split' | 'float'
type Preference = { mode: PanelMode; width: number | null }

export const minPanelWidth = 360
const maxPanelWidth = 720

// 只存用户明确选过的宽度。视口临时缩小或切换模式时，仅限制显示值。
export function panelLayout(viewport: number, preference: Preference) {
  const desktop = viewport > 900
  const fullscreen = viewport <= 600
  const split = desktop && preference.mode === 'split'
  // 并排时为导航轨和业务区保留空间；悬浮时露出一部分原页。
  const max = Math.max(minPanelWidth, Math.min(maxPanelWidth, viewport - (split ? 528 : 96)))
  const auto = Math.max(400, Math.min(520, Math.round(viewport * 0.3)))
  const width = fullscreen ? viewport : Math.min(max, Math.max(minPanelWidth, preference.width ?? auto))
  return { desktop, fullscreen, split, width, max }
}

function readPreference(key: string): Preference {
  const defaults: Preference = { mode: 'split', width: null }
  try {
    const item = key && localStorage.getItem(key)
    if (!item) return defaults
    const { mode, width } = JSON.parse(item)
    return {
      mode: mode === 'float' ? 'float' : 'split',
      width: Number.isInteger(width) && width >= minPanelWidth && width <= maxPanelWidth ? width : null,
    }
  } catch {
    return defaults
  }
}

export function useAssistantLayout(userID: Ref<number | undefined>, open: Ref<boolean>) {
  const key = computed(() => userID.value ? `ceoc.assistant.layout.${userID.value}` : '')
  const preference = ref(readPreference(key.value))
  const viewport = ref(window.innerWidth)
  const layout = computed(() => panelLayout(viewport.value, preference.value))
  const save = () => {
    try {
      if (key.value) localStorage.setItem(key.value, JSON.stringify(preference.value))
    } catch {
      // 本地存储被禁用或已满时，仍可调整当前布局。
    }
  }

  const drag = ref<{ id: number; x: number; width: number } | null>(null)
  const preview = ref<number | null>(null)
  const width = computed(() => preview.value ?? layout.value.width)
  const clamp = (value: number) => Math.max(minPanelWidth, Math.min(layout.value.max, Math.round(value)))
  const cancelDrag = () => {
    drag.value = null
    preview.value = null
  }
  const startDrag = (event: PointerEvent) => {
    if (event.button !== 0 || !event.isPrimary || drag.value) return
    const handle = event.currentTarget as HTMLElement
    handle.setPointerCapture(event.pointerId)
    handle.focus({ preventScroll: true })
    drag.value = { id: event.pointerId, x: event.clientX, width: width.value }
  }
  const resize = (event: PointerEvent) => {
    const start = drag.value
    if (start?.id === event.pointerId) preview.value = clamp(start.width + start.x - event.clientX)
  }
  const finishDrag = (event: PointerEvent) => {
    if (drag.value?.id !== event.pointerId) return
    resize(event)
    if (width.value !== drag.value.width) {
      preference.value.width = width.value
      save()
    }
    cancelDrag()
  }
  const resizeByKey = (event: KeyboardEvent) => {
    if (drag.value) return
    const step = event.shiftKey ? 48 : 16
    let next: number
    switch (event.key) {
      case 'ArrowLeft': next = clamp(width.value + step); break
      case 'ArrowRight': next = clamp(width.value - step); break
      case 'Home': next = minPanelWidth; break
      case 'End': next = layout.value.max; break
      default: return
    }
    event.preventDefault()
    if (next === width.value) return
    preference.value.width = next
    save()
  }
  const resetWidth = () => {
    preference.value.width = null
    save()
  }
  const toggleMode = () => {
    if (!layout.value.desktop) return
    cancelDrag()
    preference.value.mode = layout.value.split ? 'float' : 'split'
    save()
  }

  const onResize = () => { viewport.value = window.innerWidth }
  onMounted(() => window.addEventListener('resize', onResize))
  onBeforeUnmount(() => window.removeEventListener('resize', onResize))
  watch([viewport, open], cancelDrag)
  watch(key, (value) => {
    cancelDrag()
    preference.value = readPreference(value)
  })

  return {
    layout, width, dragging: computed(() => !!drag.value), toggleMode,
    startDrag, resize, finishDrag, cancelDrag, resizeByKey, resetWidth,
  }
}
