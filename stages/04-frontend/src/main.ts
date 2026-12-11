import { createApp, nextTick } from 'vue'
import { createRouter, createWebHistory } from 'vue-router'
import App from './App.vue'
import { routes } from './router/routes'
import { authToken, setUnauthorizedHandler } from './lib/auth'
import { toast } from './lib/toast'
import { watchDensity } from './lib/density'
import { watchTheme } from './lib/theme'
import { captureIcpNotice } from './lib/site'
import {
  enforceLimit,
  noteActivate,
  resetScroll,
  restoreScroll,
  saveScroll,
  snapshotPageCache,
} from './lib/page-cache'
import './styles/tokens.css'
import './styles/shell.css'

/* 低像素密度屏（1080p 级）把页面内容收紧一档，抵消固定 px 被放大后的「字大、贴边」 */
watchDensity()

/* 主题标记要在挂载前就打上：晚一步会先闪一帧白底 */
watchTheme()

const router = createRouter({
  history: createWebHistory(),
  routes,
})

/** 站内跳转白名单：只认单斜杠开头的路径，挡掉 //evil.com 这类协议相对地址 */
function safeRedirect(raw: unknown): string {
  if (typeof raw !== 'string' || !raw.startsWith('/') || raw.startsWith('//')) return '/'
  if (raw.startsWith('/login')) return '/'
  return raw
}

router.beforeEach((to, from) => {
  /* 离开前先记滚动位置：此刻旧页还挂在文档里，scrollTop 才是对的 */
  const fromName = from.meta.cache?.name
  if (fromName) saveScroll(fromName)

  if (to.meta.public === true) {
    /* 已登录还去登录页：直接回它原来想去的页面 */
    if (to.name === 'login' && authToken.value) return { path: safeRedirect(to.query.redirect) }
    return true
  }
  if (!authToken.value) {
    return { path: '/login', query: to.fullPath === '/' ? {} : { redirect: to.fullPath } }
  }
  return true
})

router.afterEach(async (to, _from, failure) => {
  if (failure) return
  const label = (to.meta.label as string) || '控制台'
  document.title = `${label} · 源网智联`

  const cache = to.meta.cache
  /* 必须在第一个 await 之前同步进白名单：本次渲染的 include 里没有它，
     KeepAlive 就不会缓存这一页（缓存是在挂载那一刻决定的，事后补不回来）。 */
  if (cache) noteActivate(cache.name, cache.weight)

  /* 等新页挂载完再淘汰：此刻它已在 cache 里，剔除别人不会误伤当前页 */
  await nextTick()

  /* 快速连点时本次导航可能已被后一次取代：淘汰与滚动都不能再按这一页执行，
     否则会用上一页的位置覆盖当前页，甚至把刚打开的页面淘汰掉 */
  if (router.currentRoute.value.fullPath !== to.fullPath) return

  if (!cache) {
    /* 非缓存页没有位置可恢复，必须明确归零：滚动容器是共用的 */
    resetScroll()
    return
  }

  const victims = enforceLimit(cache.name)
  if (import.meta.env.DEV && victims.length) {
    console.info('[page-cache] 淘汰：', victims.join('、'))
  }
  restoreScroll(cache.name)
})

/* 401 的唯一出口：清会话（auth 层已做）→ toast → 带 redirect 回登录页。
   这里用地址栏而不是 router.currentRoute：首屏 401 时路由首次导航还没落定，currentRoute 仍是 '/'，
   用它会把用户送回首页而不是他打开的那一页。 */
setUnauthorizedHandler(() => {
  const here = `${window.location.pathname}${window.location.search}`
  if (here.startsWith('/login')) return
  toast('warn', '登录已失效，请重新登录')
  void router.replace({ path: '/login', query: here === '/' ? {} : { redirect: here } })
})

/* 域名入口会在 HTML 末尾注入备案页脚：启动时把它从文档流摘出来、内容留进 icpNotice，
   再由页面在滚动到底时渲染成普通页脚（IP 入口无页脚，不受影响）。 */
captureIcpNotice()

/* 开发期走查用：控制台执行 __pageCache() 看当前缓存条目与权重 */
if (import.meta.env.DEV) {
  ;(window as Window & { __pageCache?: typeof snapshotPageCache }).__pageCache = snapshotPageCache
}

createApp(App).use(router).mount('#app')
