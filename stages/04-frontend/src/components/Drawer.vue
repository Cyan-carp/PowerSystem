<script setup lang="ts">
import { inject, onBeforeUnmount, onMounted, ref } from 'vue'
import { PAGE_ACTIVE } from '../lib/page-cache'
import Icon from './Icon.vue'

defineProps<{ title: string; sub?: string }>()
const emit = defineEmits<{ close: [] }>()

/* 缓存页的实例在失活后仍活着，它的抽屉又挂在 body 上、不随页面子树被搬走。
   不在这里拦一道，缓存页的抽屉就会盖到别的页面上。非缓存页没有提供者，默认可见。 */
const pageActive = inject(PAGE_ACTIVE, ref(true))

const onKey = (event: KeyboardEvent) => {
  if (event.key === 'Escape') emit('close')
}

onMounted(() => document.addEventListener('keydown', onKey))
onBeforeUnmount(() => document.removeEventListener('keydown', onKey))
</script>

<template>
  <Teleport to="body">
    <template v-if="pageActive">
      <div class="scrim" @click="emit('close')"></div>
      <aside class="drawer" role="dialog" aria-modal="true">
        <header class="drawer-head">
          <div>
            <h2>{{ title }}</h2>
            <p v-if="sub" class="sub">{{ sub }}</p>
          </div>
          <button class="icon-btn drawer-close" title="关闭" @click="emit('close')">
            <Icon name="close" :size="17" />
          </button>
        </header>
        <div class="drawer-body">
          <slot />
        </div>
        <footer v-if="$slots.footer" class="drawer-foot">
          <slot name="footer" />
        </footer>
      </aside>
    </template>
  </Teleport>
</template>
