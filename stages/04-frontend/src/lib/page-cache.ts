import { onActivated, onDeactivated, provide, ref, type InjectionKey, type Ref } from 'vue'
import { useRoute } from 'vue-router'

/**
 * 页面缓存调度：白名单、淘汰、TTL、滚动位置。
 *
 * 三层分工：
 * - 承载层（App.vue）：`<KeepAlive :include="activeNames">`，白名单由这里维护；
 * - 调度层（本文件）：登记访问、超预算选victim、TTL 判定、滚动存取；
 * - 适配层（各视图）：定时器搬 activated/deactivated，激活时按 TTL 静默刷新。
 *
 * 三条硬约束，改代码前先看一眼：
 * 1. `noteActivate` 必须在导航渲染前同步执行，否则当次渲染的 include 里没有这个
 *    name，KeepAlive 根本不会缓存这一页；
 * 2. 淘汰只在 `nextTick` 之后发生：那时新页已挂载，剔除别人不会误伤当前页；
 * 3. 不设 `KeepAlive max`。Vue 内置 LRU 与本注册表是两套账，混用会让注册表里
 *    留下已被 Vue 悄悄销毁的条目，状态漂移。
 */

export type EvictionPolicy = 'lru' | 'fifo'

export interface CacheEntry {
  name: string
  /** 首次打开时间：FIFO 依据；LRU 下仅作诊断 */
  firstOpenedAt: number
  /** 最近一次进入时间：LRU 依据 */
  lastActivatedAt: number
  weight: number
  /** 单调递增序号：同一毫秒内切换时给排序兜底，保证顺序可复现 */
  seq: number
}

export interface PageCacheMeta {
  /** KeepAlive include 用的组件名，必须与组件 defineOptions({ name }) 完全一致 */
  name: string
  /** 回到本页时，距上次取数超过该毫秒数则静默刷新；0 = 不自动刷新 */
  staleAfterMs?: number
  /** 权重：助手 / 任务这类重页给 2，普通列表页 1 */
  weight?: number
}

export interface PageCacheConfig {
  /** 权重上限，不是页数 */
  limit: number
  policy: EvictionPolicy
  /** 窄屏（≤760px）权重上限 */
  compactLimit: number
  /** 取数失败后的最短冷却：冷却期内切回来不重试，过冷却期无视 TTL 重试一次 */
  failureCooldownMs: number
}

export const pageCacheConfig: PageCacheConfig = {
  limit: 8,
  policy: 'lru',
  compactLimit: 3,
  failureCooldownMs: 10_000,
}

declare module 'vue-router' {
  interface RouteMeta {
    cache?: PageCacheMeta
  }
}

/** KeepAlive 的 include：进入过的页面名，淘汰与登出时移除 */
export const activeNames = ref<string[]>([])

/**
 * 「所属页面此刻是否可见」。由 `useCachedPage` 注入，`Drawer` 读取。
 *
 * 为什么需要它：KeepAlive 只是把 DOM 搬到隐藏容器，组件实例连同它的
 * `Teleport to="body"` 内容都还活着。抽屉的目标是 body，不在被搬走的子树里，
 * 于是缓存页的抽屉会一直盖在**别人**的页面上——点哪行都先弹出另一页的详情。
 * 所以抽屉必须自己判断：页面不可见就整块不渲染。
 */
export const PAGE_ACTIVE: InjectionKey<Ref<boolean>> = Symbol('page-active')

const entries = new Map<string, CacheEntry>()
const loadedAt = new Map<string, number>()
const failures = new Map<string, number>()
const positions = new Map<string, number>()
/** 正在后台干活、不能被淘汰的页面（例如助手页正在流式输出） */
const locked = new Set<string>()
let scroller: HTMLElement | null = null
let counter = 0

const COMPACT_QUERY = '(max-width: 760px)'
const NO_LOCK: ReadonlySet<string> = new Set()

/**
 * 预算的默认来源：窄屏读 compactLimit，其余读 limit。
 * 单测/特殊场景直接给 `enforceLimit` 传第二个参数覆盖，不依赖视口。
 */
function currentBudget(): number {
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    if (window.matchMedia(COMPACT_QUERY).matches) return pageCacheConfig.compactLimit
  }
  return pageCacheConfig.limit
}

/** 导航进入某页：登记首次打开时间、刷新最近访问时间、并入白名单。必须同步调用。 */
export function noteActivate(name: string, weight = 1, now = Date.now()): void {
  const entry = entries.get(name)
  if (entry) {
    entry.lastActivatedAt = now
    entry.weight = weight
  } else {
    entries.set(name, { name, firstOpenedAt: now, lastActivatedAt: now, weight, seq: ++counter })
  }
  if (!activeNames.value.includes(name)) activeNames.value = [...activeNames.value, name]
}

/** 暂定某页不参与淘汰（流式输出期间用）；unpin 必须与 pin 成对，登出时统一清空 */
export function pinPage(name: string): void {
  locked.add(name)
}

export function unpinPage(name: string): void {
  locked.delete(name)
}

/**
 * 纯函数：挑出该淘汰的名字。keep 与 locked 永不入选；按权重累减到预算以内。
 * 权重可能一次超两个，所以返回数组。
 */
export function pickVictims(
  list: readonly CacheEntry[],
  budget: number,
  policy: EvictionPolicy,
  keep: string,
  pinned: ReadonlySet<string> = NO_LOCK,
): string[] {
  let excess = list.reduce((sum, item) => sum + item.weight, 0) - budget
  if (excess <= 0) return []
  const order = list
    .filter((item) => item.name !== keep && !pinned.has(item.name))
    .sort((a, b) => {
      const delta =
        policy === 'fifo'
          ? a.firstOpenedAt - b.firstOpenedAt
          : a.lastActivatedAt - b.lastActivatedAt
      return delta || a.seq - b.seq
    })
  const victims: string[] = []
  for (const item of order) {
    if (excess <= 0) break
    victims.push(item.name)
    excess -= item.weight
  }
  return victims
}

/** 超预算就淘汰，返回本次淘汰名单。调用点必须在 nextTick 之后。 */
export function enforceLimit(keep: string, budget = currentBudget()): string[] {
  const victims = pickVictims(snapshotPageCache(), budget, pageCacheConfig.policy, keep, locked)
  if (!victims.length) return []
  const drop = new Set(victims)
  activeNames.value = activeNames.value.filter((name) => !drop.has(name))
  for (const name of victims) {
    entries.delete(name)
    loadedAt.delete(name)
    failures.delete(name)
    positions.delete(name)
    locked.delete(name)
  }
  return victims
}

/** 取数成功打点，TTL 以此为基准 */
export function markLoaded(name: string, now = Date.now()): void {
  loadedAt.set(name, now)
  failures.delete(name)
}

/**
 * 取数失败打点：只做「短冷却」，不复用长 TTL。
 * 否则接口闪断一次，用户会在整段 TTL 内都卡在错误态，切回来也不重试。
 */
export function markLoadFailed(name: string, now = Date.now()): void {
  failures.set(name, now)
}

/** 是否该重取：失败页按冷却期判定，其余按 TTL；staleAfterMs <= 0 表示不自动刷 */
export function needsRevalidate(name: string, staleAfterMs: number, now = Date.now()): boolean {
  const failedAt = failures.get(name)
  if (failedAt != null) return now - failedAt >= pageCacheConfig.failureCooldownMs
  if (staleAfterMs <= 0) return false
  const at = loadedAt.get(name)
  if (at == null) return true
  return now - at >= staleAfterMs
}

/** 清空注册表 + 白名单 + 滚动位置 + 锁定，登出时调 */
export function resetPageCache(): void {
  entries.clear()
  loadedAt.clear()
  failures.clear()
  positions.clear()
  locked.clear()
  activeNames.value = []
}

/** 内部状态快照，dev 模式可挂到 window.__pageCache 走查 */
export function snapshotPageCache(): CacheEntry[] {
  return [...entries.values()].map((item) => ({ ...item }))
}

/* ---------------- 滚动位置 ---------------- */

/** App.vue 把 <main class="page"> 的 ref 交进来 */
export function bindPageScroller(el: HTMLElement | null): void {
  scroller = el
}

/** 离开时按「组件 name」存：一个实例只有一个滚动位置，按 fullPath 存会让切筛选跳回顶部 */
export function saveScroll(name: string): void {
  if (!name || !scroller) return
  positions.set(name, scroller.scrollTop)
}

/** 进入后写回；没有记录就回到顶部 */
export function restoreScroll(name: string): void {
  if (!scroller) return
  scroller.scrollTop = positions.get(name) ?? 0
}

/** 非缓存页没有位置可恢复，明确归零：滚动容器是共用的，不清就会停在上一个页面的位置 */
export function resetScroll(): void {
  if (!scroller) return
  scroller.scrollTop = 0
}

/* ---------------- 页面侧组合式 ---------------- */

export interface CachedPageOptions {
  /** 判定过期后的重新取数入口 */
  refresh?: () => unknown
  /** 覆盖路由 meta 里的 TTL；一般不用传，单页特殊才写 */
  staleAfterMs?: number
  /** TTL 之外的额外过期条件，例如「地址栏参数变了」 */
  isStale?: () => boolean
  /** 从缓存恢复时调用（首次挂载不触发，启动逻辑仍写在 onMounted 里） */
  onShow?: () => void
  /** 离开页面时调用，用来暂停定时器 */
  onHide?: () => void
}

/**
 * 页面生命周期适配。首次 onActivated 直接跳过——它在初次挂载时也会触发，
 * 不加这个闸门每个页面都会多发一遍请求。
 */
export function useCachedPage(name: string, options: CachedPageOptions = {}) {
  const route = useRoute()
  const active = ref(true)
  /** 后代组件（抽屉一类挂在 body 上的浮层）靠这个值判断自己该不该渲染 */
  provide(PAGE_ACTIVE, active)
  /** 首次加载还在飞时不再触发刷新，避免「切走再切回」打两发 */
  let inFlight = false
  let first = true

  onActivated(() => {
    active.value = true
    if (first) {
      first = false
      return
    }
    options.onShow?.()
    if (inFlight) return
    /* useRoute() 在没有装路由的测试环境里是 undefined，这里保持可空 */
    const ttl = options.staleAfterMs ?? route?.meta?.cache?.staleAfterMs ?? 0
    const stale = needsRevalidate(name, ttl) || options.isStale?.() === true
    if (stale && options.refresh) void options.refresh()
  })

  onDeactivated(() => {
    active.value = false
    options.onHide?.()
  })

  return {
    /** 给既有 watcher 加闸门，例如 shell.alarmRevision 的监听 */
    active,
    /** 每次取数开始前调一次 */
    markStarted: () => {
      inFlight = true
    },
    /** 取数成功后调 */
    markLoaded: (now?: number) => {
      inFlight = false
      markLoaded(name, now)
    },
    /** 取数失败后调：进短冷却，别让用户整段 TTL 都卡在错误态 */
    markFailed: (now?: number) => {
      inFlight = false
      markLoadFailed(name, now)
    },
  }
}
