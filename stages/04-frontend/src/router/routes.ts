import type { RouteRecordRaw } from 'vue-router'

export const loadAssistant = () => import('../views/AssistantView.vue')
export const assistantCache = { name: 'AssistantView', staleAfterMs: 0, weight: 2 }

/**
 * 路由表。从 main.ts 抽出来的唯一理由：`main.ts` 一 import 就会 mount，
 * 单测没法读路由表；这里可以被 `routes.test.ts` 直接引用，用来断言
 * `meta.cache.name` 与组件自身的 name 一致（改文件名忘了同步 meta 会直接红）。
 *
 * `meta.cache` 的语义见 `lib/page-cache.ts`：不写就是不进页面缓存。
 */
export const routes: RouteRecordRaw[] = [
  {
    path: '/login',
    name: 'login',
    component: () => import('../views/LoginView.vue'),
    meta: { label: '登录', public: true },
  },
  {
    path: '/',
    name: 'overview',
    component: () => import('../views/OverviewView.vue'),
    meta: { label: '场站总览', cache: { name: 'OverviewView', staleAfterMs: 60_000 } },
  },
  {
    path: '/alarms',
    name: 'alarms',
    component: () => import('../views/AlarmsView.vue'),
    meta: { label: '告警中心', cache: { name: 'AlarmsView', staleAfterMs: 30_000 } },
  },
  {
    path: '/devices',
    name: 'devices',
    component: () => import('../views/DevicesView.vue'),
    meta: { label: '设备列表', cache: { name: 'DevicesView', staleAfterMs: 120_000 } },
  },
  {
    /* 详情页不缓存：/:id 共用同一个组件实例，按组件粒度只有一个缓存条目，
       按 id 分条目得给 RouterView 加 key，条目数会随浏览设备数线性膨胀 */
    path: '/devices/:id',
    name: 'device-detail',
    component: () => import('../views/DeviceDetailView.vue'),
    meta: { label: '设备详情' },
  },
  {
    path: '/health',
    name: 'health',
    component: () => import('../views/HealthView.vue'),
    meta: { label: '健康排行', cache: { name: 'HealthView', staleAfterMs: 120_000 } },
  },
  {
    path: '/predictions',
    name: 'predictions',
    component: () => import('../views/PredictionsView.vue'),
    meta: { label: '故障预测', cache: { name: 'PredictionsView', staleAfterMs: 120_000 } },
  },
  {
    /* 两个子面板各自持有取数逻辑，页面上有「刷新」按钮；TTL 需要跨组件传信号，
       收益低于耦合成本，所以只缓存、不自动刷新 */
    path: '/model-quality',
    name: 'model-quality',
    component: () => import('../views/ModelQualityView.vue'),
    meta: { label: '模型质量', cache: { name: 'ModelQualityView', staleAfterMs: 0 } },
  },
  {
    /* 报表不缓存：`lib/report-state.ts` 已经保证「只有按刷新数字才变」，
       缓存会让 onBeforeUnmount 不触发、首页快照交接被跳过，两套机制打架 */
    path: '/reports',
    name: 'reports',
    component: () => import('../views/ReportsView.vue'),
    meta: { label: '统计报表' },
  },
  {
    path: '/schedules',
    name: 'schedules',
    component: () => import('../views/SchedulesView.vue'),
    meta: { label: '定期任务', cache: { name: 'SchedulesView', staleAfterMs: 120_000, weight: 2 } },
  },
  {
    path: '/assistant',
    name: 'assistant',
    component: loadAssistant,
    meta: { label: '智能助手', cache: assistantCache },
  },
  { path: '/about', name: 'about', component: () => import('../views/AboutView.vue'), meta: { label: '关于' } },
  {
    path: '/settings/account',
    name: 'account-settings',
    component: () => import('../views/AccountSettingsView.vue'),
    meta: { label: '账号与安全' },
  },
  { path: '/:pathMatch(.*)*', redirect: '/' },
]
