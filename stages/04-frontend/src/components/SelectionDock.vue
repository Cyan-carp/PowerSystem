<script setup lang="ts">
import { inject, ref } from 'vue'
import { PAGE_ACTIVE } from '../lib/page-cache'
import Icon from './Icon.vue'

const pageActive = inject(PAGE_ACTIVE, ref(true))

defineProps<{
  count: number
  noun: string
  busy?: boolean
}>()

defineEmits<{
  clear: []
  archive: []
}>()
</script>

<template>
  <Teleport defer to="#business-overlays">
    <Transition name="selection-dock">
      <aside v-if="pageActive && count > 0" class="selection-dock" role="status" aria-live="polite">
        <div class="selection-copy">
          <strong>已选 <span class="num">{{ count }}</span> 条{{ noun }}</strong>
          <span>归档后不再出现在列表</span>
        </div>
        <div class="selection-actions">
          <button class="btn btn-sm" :disabled="busy" @click="$emit('clear')">清空选择</button>
          <button class="btn btn-sm btn-primary" :disabled="busy" @click="$emit('archive')">
            <Icon name="archive" :size="14" />{{ busy ? '归档中…' : '归档所选' }}
          </button>
        </div>
      </aside>
    </Transition>
  </Teleport>
</template>

<style scoped>
.selection-dock {
  position: fixed;
  z-index: 18;
  top: calc(var(--top-h) + 14px);
  left: 50%;
  transform: translateX(-50%);
  width: min(620px, calc(100vw - var(--rail-w) - 40px));
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 20px;
  padding: 11px 14px;
  border: 1px solid var(--brand-line);
  border-radius: var(--r-md);
  background: var(--card);
  box-shadow: 0 12px 30px rgba(12, 35, 77, .18);
  color: var(--ink);
}
.with-assistant .selection-dock {
  left: calc((100% + var(--rail-w) - var(--assistant-width)) / 2);
  width: min(620px, calc(100% - var(--rail-w) - var(--assistant-width) - 32px));
}
.selection-copy { display: grid; gap: 2px; min-width: 0; font-size: 13px; }
.selection-copy strong { color: var(--brand-deep); font-size: 14px; }
.selection-copy span:last-child { color: var(--ink-2); font-size: 11px; }
.selection-actions { display: flex; align-items: center; gap: 8px; flex: none; }
.selection-actions .btn { white-space: nowrap; }
.selection-dock-enter-active, .selection-dock-leave-active { transition: opacity .2s ease, translate .2s ease; }
.selection-dock-enter-from, .selection-dock-leave-to { opacity: 0; translate: 0 -10px; }
@media (max-width: 900px) {
  .selection-dock { left: 50%; width: calc(100vw - 24px); top: calc(var(--top-h) + 10px); }
}
@media (max-width: 540px) {
  .selection-dock { display:grid; gap:8px; padding:10px 12px; }
  .selection-copy > span:last-child { display:none; }
  .selection-copy strong { white-space:nowrap; }
  .selection-actions { justify-content:space-between; gap:8px; }
  .selection-actions .btn { padding-inline:10px; }
}
@media (prefers-reduced-motion: reduce) {
  .selection-dock-enter-active, .selection-dock-leave-active { transition: none; }
}
</style>
