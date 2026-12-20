<script setup lang="ts">
import FieldRecords from '../components/FieldRecords.vue'
import { computed, onMounted, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import Icon from '../components/Icon.vue'
import Drawer from '../components/Drawer.vue'
import Pager from '../components/Pager.vue'
import StatusChip from '../components/StatusChip.vue'
import SelectionDock from '../components/SelectionDock.vue'
import { api, alarmWriteError } from '../lib/api'
import type { AlarmStatistics } from '../lib/api'
import { fetchAlarmViews } from '../lib/data'
import type { AlarmView } from '../lib/data'
import type { Alarm } from '../lib/api'
import { shell } from '../lib/store'
import { askConfirm, toast } from '../lib/toast'
import { useCachedPage } from '../lib/page-cache'
import { selectByQueryId } from '../lib/query-select'
import {
  ALARM_STATE_CN, LEVEL_CN, METRIC_CN, METRIC_DIGITS, METRIC_UNIT,
  clock, n, span, stamp, toneOf,
} from '../lib/format'

/** 读数单位与小数位：风险是 0–1 概率，其余按工程量纲。 */
const unitOf = (metric: string) => METRIC_UNIT[metric] ?? ''
const digitsOf = (metric: string) => METRIC_DIGITS[metric] ?? 1

defineOptions({ name: 'AlarmsView' })

type StatusKey = 'all' | 'active' | 'unhandled' | 'acked' | 'recovered'
type LevelKey = 'all' | 'urgent' | 'major' | 'minor'

const route = useRoute()
const router = useRouter()

const all = ref<AlarmView[]>([])
const loading = ref(true)
const failed = ref('')
const statusFilter = ref<StatusKey>('all')
const levelFilter = ref<LevelKey>('all')
const keyword = ref('')
const page = ref(1)
const pageSize = 8
const selected = ref<AlarmView | null>(null)
/** 写操作共用一把锁：确认、单条归档、批量归档不并发，按钮同时置灰 */
const busy = ref(false)
const picked = ref<number[]>([])
const batchMode = ref(false)

const statusTabs: { key: StatusKey; label: string }[] = [
  { key: 'all', label: '全部' },
  { key: 'active', label: '活动' },
  { key: 'unhandled', label: '未处理' },
  { key: 'acked', label: '已确认' },
  { key: 'recovered', label: '已恢复' },
]

const levelTabs: { key: LevelKey; label: string }[] = [
  { key: 'all', label: '全部级别' },
  { key: 'urgent', label: '紧急' },
  { key: 'major', label: '重要' },
  { key: 'minor', label: '次要' },
]

/** 列表取最近 100 条（后端 page_size 上限），四格统计走 /alarms/statistics 全量聚合 */
const stats = ref<{ level: AlarmStatistics | null; status: AlarmStatistics | null }>({ level: null, status: null })

/**
 * 取数与对齐。
 * - `full`：首屏与手动刷新，显示载入态；
 * - `quiet`：写操作后与实时广播触发，不闪载入态。
 * 取完把勾选集与已打开的详情跟最新列表对齐——归档后的告警不在列表里（后端固定 archived=FALSE），
 * 对应的勾选与抽屉必须一起撤掉，否则会出现「按钮作用于一条已经看不见的告警」。
 */
const load = async (mode: 'full' | 'quiet' = 'full') => {
  if (mode === 'full') loading.value = true
  cached.markStarted()
  let ok = false
  try {
    const [payload, level, status] = await Promise.all([
      fetchAlarmViews(100),
      api.alarmStatistics('level').catch(() => null),
      api.alarmStatistics('status').catch(() => null),
    ])
    all.value = payload.list
    stats.value = { level, status }
    failed.value = ''
    prune()
    ok = true
  } catch (error) {
    failed.value = String(error)
  } finally {
    loading.value = false
    /* 成功续 TTL，失败进短冷却：接口闪断时不会让用户整段 TTL 都卡在错误态 */
    if (ok) cached.markLoaded()
    else cached.markFailed()
  }
}

const prune = () => {
  const alive = new Set(all.value.map((item) => item.id))
  picked.value = picked.value.filter((id) => alive.has(id))
  if (!selected.value) return
  const id = selected.value.id
  if (!alive.has(id)) {
    selected.value = null
    syncQuery()
    return
  }
  selected.value = all.value.find((item) => item.id === id) ?? null
}

/* ---------------- 地址栏与页面缓存 ---------------- */

const queryKey = () => JSON.stringify(route.query)
let appliedQuery = ''

/** 顶栏铃铛点「最新告警」进来时只有 id；列表已加载就选中它 */
const selectFromQuery = () => {
  const found = selectByQueryId(all.value, route.query.id, 'id')
  if (found && selected.value?.id !== found.id) selected.value = found
}

/**
 * 首屏与缓存命中共用：按地址栏还原筛选并取数。
 * 缓存命中后 onMounted 不再执行，深链（?status= / ?level= / ?id=）必须在这里重放。
 */
const applyQuery = async () => {
  appliedQuery = queryKey()
  const query = route.query
  if (typeof query.status === 'string' && ['active', 'unhandled', 'acked', 'recovered'].includes(query.status)) {
    statusFilter.value = query.status as StatusKey
  }
  if (typeof query.level === 'string' && ['urgent', 'major', 'minor'].includes(query.level)) {
    levelFilter.value = query.level as LevelKey
  }
  await load()
  selectFromQuery()
}

onMounted(applyQuery)

/**
 * 地址栏参数变化要重取，其余按路由 meta 里的 30 秒 TTL。
 * 页面自己改地址栏时（syncQuery）会同步 appliedQuery，避免每次筛选都多打一次接口。
 */
const cached = useCachedPage('AlarmsView', {
  refresh: applyQuery,
  isStale: () => queryKey() !== appliedQuery,
})

/* 同路由只改 query（顶栏「最新告警」）不会触发 activated，这里补一条；
   缓存页失活时 watch 仍在跑，别的页面（健康排行、故障预测）写 `?id=` 不能打开本页抽屉 */
watch(() => route.query.id, () => {
  if (!cached.active.value) return
  selectFromQuery()
})

const filtered = computed(() => {
  const key = keyword.value.trim().toLowerCase()
  return all.value.filter((item) => {
    if (statusFilter.value === 'active' && item.status === 'recovered') return false
    if (statusFilter.value !== 'all' && statusFilter.value !== 'active' && item.status !== statusFilter.value) return false
    if (levelFilter.value !== 'all' && item.level !== levelFilter.value) return false
    if (!key) return true
    return [item.device_code, item.device_name, item.station_code, String(item.id)]
      .filter(Boolean)
      .some((field) => String(field).toLowerCase().includes(key))
  })
})

const totalPages = computed(() => Math.max(1, Math.ceil(filtered.value.length / pageSize)))
const paged = computed(() => filtered.value.slice((page.value - 1) * pageSize, page.value * pageSize))

watch(filtered, () => {
  if (page.value > totalPages.value) page.value = totalPages.value
})

const sumGroups = (payload: AlarmStatistics | null) =>
  (payload?.groups ?? []).reduce<Record<string, number>>((acc, row) => {
    acc[row.key] = row.count
    return acc
  }, {})

const counts = computed(() => {
  const byLevel = stats.value.level ? sumGroups(stats.value.level) : null
  const byStatus = stats.value.status ? sumGroups(stats.value.status) : null
  const fallback = all.value
  const count = (source: Record<string, number> | null, key: string, compute: () => number) =>
    source ? source[key] ?? 0 : compute()
  return {
    total: stats.value.level?.total_events ?? fallback.length,
    unhandled: count(byStatus, 'unhandled', () => fallback.filter((item) => item.status === 'unhandled').length),
    urgent: count(byLevel, 'urgent', () => fallback.filter((item) => item.level === 'urgent').length),
    major: count(byLevel, 'major', () => fallback.filter((item) => item.level === 'major').length),
    recovered: count(byStatus, 'recovered', () => fallback.filter((item) => item.status === 'recovered').length),
  }
})

const strip = computed(() => {
  const total = Math.max(1, counts.value.total)
  const share = (value: number) => `${Math.round((value / total) * 100)}%`
  return [
    { key: 'unhandled', label: '未处理', value: counts.value.unhandled, note: '', color: 'var(--brand)' },
    { key: 'urgent', label: '紧急', value: counts.value.urgent, note: `占全部 ${share(counts.value.urgent)}`, color: 'var(--bad)' },
    { key: 'major', label: '重要', value: counts.value.major, note: `占全部 ${share(counts.value.major)}`, color: 'var(--warn)' },
    { key: 'recovered', label: '已恢复', value: counts.value.recovered, note: `占全部 ${share(counts.value.recovered)}`, color: 'var(--ok)' },
  ]
})

const duration = (alarm: Alarm) => {
  const end = alarm.recovered_at ? Date.parse(alarm.recovered_at) : Date.now()
  return span(Math.max(0, (end - Date.parse(alarm.triggered_at)) / 1000))
}

const dayOf = (iso: string) =>
  new Date(iso).toLocaleDateString('zh-CN', { timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit' })

/* ---------------- 选中与地址同步 ---------------- */

const syncQuery = () => {
  const query: Record<string, string> = {}
  if (statusFilter.value !== 'all') query.status = statusFilter.value
  if (levelFilter.value !== 'all') query.level = levelFilter.value
  if (selected.value) query.id = String(selected.value.id)
  /* 这一笔是本页自己写的，记下来；否则切走再回来会误判「地址栏变了」而重取一次 */
  appliedQuery = JSON.stringify(query)
  router.replace({ path: '/alarms', query })
}

watch([statusFilter, levelFilter], () => {
  page.value = 1
  syncQuery()
})

const open = (alarm: AlarmView) => {
  selected.value = alarm
  syncQuery()
}

const close = () => {
  selected.value = null
  syncQuery()
}

/* ---------------- 选择与处置 ---------------- */

const canAck = (alarm: AlarmView) => alarm.status === 'unhandled' && !alarm.recovered_at
const ackLabel = (alarm: AlarmView) =>
  canAck(alarm) ? '确认告警' : alarm.status === 'recovered' ? '已恢复' : '已确认'

const togglePick = (id: number) => {
  if (busy.value || !batchMode.value) return
  picked.value = picked.value.includes(id)
    ? picked.value.filter((item) => item !== id)
    : [...picked.value, id]
}

const toggleBatchMode = () => {
  if (busy.value) return
  batchMode.value = !batchMode.value
  if (!batchMode.value) picked.value = []
}

const clearPicks = () => {
  picked.value = []
  batchMode.value = false
}

const handleRow = (alarm: AlarmView) => batchMode.value ? togglePick(alarm.id) : open(alarm)

/** 确认：后端只接受「未处理且未恢复」，被别人抢先时会回 409，这里顺手把页面拉回真实状态 */
const ack = async (alarm: AlarmView) => {
  if (busy.value || !canAck(alarm)) return
  busy.value = true
  try {
    await api.ackAlarm(alarm.id)
    toast('ok', `告警 #${alarm.id} 已确认`)
    await load('quiet')
  } catch (error) {
    toast('bad', alarmWriteError(error))
    await load('quiet')
  } finally {
    busy.value = false
  }
}

const archiveOne = async (alarm: AlarmView) => {
  if (busy.value) return
  const go = await askConfirm({
    title: `归档告警 #${alarm.id}`,
    body: '归档后这条告警不再出现在列表中，历史记录保留；目前没有撤销入口。',
    confirmText: '确认归档',
    danger: true,
  })
  if (!go) return
  busy.value = true
  try {
    await api.archiveAlarm(alarm.id)
    toast('ok', `告警 #${alarm.id} 已归档`)
    await load('quiet')
  } catch (error) {
    toast('bad', alarmWriteError(error))
    await load('quiet')
  } finally {
    busy.value = false
  }
}

const archivePicked = async () => {
  if (busy.value || !picked.value.length) return
  const ids = [...picked.value]
  const go = await askConfirm({
    title: `归档 ${ids.length} 条告警`,
    body: '归档只打标记，不删除告警事实与规则快照。归档后这些告警不再出现在列表里，目前没有撤销入口。',
    confirmText: `归档 ${ids.length} 条`,
    danger: true,
  })
  if (!go) return
  busy.value = true
  try {
    const result = await api.archiveAlarms(ids)
    if (result.failed.length) {
      toast('warn', `已归档 ${result.archived} 条，${result.failed.length} 条未找到（可能已被删除）`)
    } else {
      toast('ok', `已归档 ${result.archived} 条告警`)
    }
    clearPicks()
    await load('quiet')
  } catch (error) {
    toast('bad', alarmWriteError(error))
    await load('quiet')
  } finally {
    busy.value = false
  }
}

/* 别的标签页处置后，本页跟着刷新；自己正在写、或页面已被缓存挂起时不插手 */
watch(
  () => shell.alarmRevision,
  () => {
    if (busy.value || !cached.active.value) return
    void load('quiet')
  },
)

/* ---------------- 详情 ---------------- */

const gauge = computed(() => {
  const alarm = selected.value
  if (!alarm) return { value: 0, threshold: 0 }
  const ceiling = Math.max(alarm.value, alarm.threshold) * 1.25 || 1
  return {
    value: Math.min(100, (alarm.value / ceiling) * 100),
    threshold: Math.min(100, (alarm.threshold / ceiling) * 100),
  }
})

const overflow = computed(() => {
  const alarm = selected.value
  if (!alarm || !alarm.threshold) return '—'
  return `${(((alarm.value - alarm.threshold) / alarm.threshold) * 100).toFixed(1)}%`
})

const timeline = computed(() => {
  const alarm = selected.value
  if (!alarm) return []
  return [
    { key: 'trigger', label: '触发', at: alarm.triggered_at, done: true },
    { key: 'ack', label: '确认', at: alarm.acked_at, done: !!alarm.acked_at },
    { key: 'recover', label: '恢复', at: alarm.recovered_at, done: !!alarm.recovered_at },
  ]
})
</script>

<template>
  <div class="page-head">
    <div class="page-actions">
      <button class="btn" :disabled="loading" @click="load('full')">
        <Icon name="refresh" :size="15" />刷新
      </button>
    </div>
  </div>

  <div v-if="failed" class="error-box">告警数据未取到：{{ failed }}</div>

  <!-- 概览条 -->
  <section class="card strip">
    <div v-for="item in strip" :key="item.key" class="strip-cell">
      <span class="strip-label"><i :style="{ background: item.color }"></i>{{ item.label }}</span>
      <span class="strip-value num">{{ item.value }}</span>
      <span v-if="item.note" class="strip-note">{{ item.note }}</span>
    </div>
  </section>

  <!-- 列表 -->
  <section class="card">
    <div class="card-head">
      <span class="card-title">告警列表</span>
      <span class="card-sub">{{ filtered.length }} 条匹配</span>
      <div class="card-tools">
        <label class="field-search">
          <Icon name="search" :size="14" />
          <input v-model="keyword" type="text" placeholder="设备编码 / 名称 / 编号" />
        </label>
      </div>
    </div>

    <div class="filters">
      <div class="seg">
        <button
          v-for="tab in statusTabs"
          :key="tab.key"
          :class="{ 'is-on': statusFilter === tab.key }"
          @click="statusFilter = tab.key"
        >
          {{ tab.label }}
        </button>
      </div>
      <div class="seg">
        <button
          v-for="tab in levelTabs"
          :key="tab.key"
          :class="{ 'is-on': levelFilter === tab.key }"
          @click="levelFilter = tab.key"
        >
          {{ tab.label }}
        </button>
      </div>
      <button class="btn batch-toggle" :class="{ 'is-on': batchMode }" :aria-pressed="batchMode" :disabled="busy || loading" @click="toggleBatchMode">
        <Icon name="archive" :size="17" />{{ batchMode ? '退出批量' : '批量归档' }}
      </button>
    </div>

    <p v-if="batchMode" class="batch-hint">点击告警行选择或取消；可翻页继续选择。</p>

    <div v-if="loading" class="loading">读取告警…</div>
    <div v-else class="table-wrap">
      <table class="table alarm-table">
        <colgroup>
          <col style="width: 8%" />
          <col style="width: 30%" />
          <col style="width: 11%" />
          <col style="width: 15%" />
          <col style="width: 11%" />
          <col style="width: 9%" />
          <col style="width: 12%" />
          <col style="width: 4%" />
        </colgroup>
        <thead>
          <tr>
            <th>级别</th>
            <th>设备</th>
            <th>指标</th>
            <th class="r">实测 / 阈值</th>
            <th>状态</th>
            <th class="r">持续</th>
            <th>触发时刻</th>
            <th aria-label="操作"></th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="row in paged"
            :key="row.id"
            class="is-click"
            :class="{ 'is-picked': picked.includes(row.id), 'is-selectable': batchMode }"
            :aria-selected="batchMode ? picked.includes(row.id) : undefined"
            tabindex="0"
            @click="handleRow(row)"
            @keydown.enter.prevent="handleRow(row)"
            @keydown.space.prevent="handleRow(row)"
          >
            <td>
              <StatusChip :tone="toneOf(row.level)" :label="LEVEL_CN[row.level]" />
            </td>
            <td>
              <div class="cell-stack">
                <div class="cell-name">{{ row.device_name || row.device_code || `#${row.device_id}` }}</div>
                <div class="cell-note">
                  {{ row.device_code }} · {{ row.station_code }}
                  <span v-if="row.origin === 'simulation'" class="sim">仿真</span>
                </div>
              </div>
            </td>
            <td>{{ METRIC_CN[row.metric] || row.metric }}</td>
            <td class="r num">
              <b class="over">{{ n(row.value, digitsOf(row.metric)) }}</b>
              <span class="muted"> / {{ n(row.threshold, digitsOf(row.metric) > 1 ? 2 : 0) }} {{ unitOf(row.metric) }}</span>
            </td>
            <td>
              <StatusChip :tone="toneOf(row.status)" :label="ALARM_STATE_CN[row.status]" />
            </td>
            <td class="r num">{{ duration(row) }}</td>
            <td class="tight">
              <span class="num">{{ clock(row.triggered_at) }}</span>
              <span class="day">{{ dayOf(row.triggered_at) }}</span>
            </td>
            <td class="archive-cell">
              <span v-if="batchMode" class="select-mark" :class="{ 'is-on': picked.includes(row.id) }" aria-hidden="true"><Icon v-if="picked.includes(row.id)" name="check" :size="12" /></span>
              <button v-else class="archive-action" :disabled="busy" title="归档告警" :aria-label="`归档告警 #${row.id}`" @click.stop="archiveOne(row)">
                <Icon name="archive" :size="17" />
              </button>
            </td>
          </tr>
          <tr v-if="!paged.length">
            <td colspan="8" class="empty">当前筛选下没有告警。</td>
          </tr>
        </tbody>
      </table>
    </div>

    <Pager
      v-model:page="page"
      :total-pages="totalPages"
      :total="filtered.length"
      :page-size="pageSize"
    />
  </section>

  <SelectionDock :count="picked.length" noun="告警" :busy="busy" @clear="clearPicks" @archive="archivePicked" />

  <!-- 详情 -->
  <Drawer
    v-if="selected"
    :title="`告警 #${selected.id}`"
    :sub="`${METRIC_CN[selected.metric] || selected.metric} · ${selected.device_name || selected.device_code || ''}`"
    @close="close"
  >
    <div class="detail-tags">
      <StatusChip :tone="toneOf(selected.level)" :label="LEVEL_CN[selected.level]" />
      <StatusChip :tone="toneOf(selected.status)" :label="ALARM_STATE_CN[selected.status]" />
      <span class="chip is-plain">{{ selected.origin === 'simulation' ? '仿真数据' : '正常采集' }}</span>
    </div>

    <div class="metric-panel">
      <div class="metric-head">
        <span>
          实测值 <b class="num">{{ n(selected.value, digitsOf(selected.metric)) }}</b>
          <span class="metric-unit">{{ unitOf(selected.metric) }}</span>
        </span>
        <span class="muted">
          阈值 <b class="num">{{ n(selected.threshold, digitsOf(selected.metric) > 1 ? 2 : 0) }}</b>
          <span class="metric-unit">{{ unitOf(selected.metric) }}</span>
        </span>
      </div>
      <div class="metric-track">
        <span class="thr" :style="{ left: `${gauge.threshold}%` }"></span>
        <i class="fill" :style="{ width: `${gauge.value}%` }"></i>
      </div>
      <div class="metric-foot">
        <span>超阈值 {{ overflow }}</span>
        <span class="muted">触发后持续 {{ duration(selected) }}</span>
      </div>
    </div>

    <h3 class="block-title">报警上下文</h3>
    <dl class="kv">
      <dt>设备</dt>
      <dd>{{ selected.device_name || '—' }}</dd>
      <dt>设备编码</dt>
      <dd>{{ selected.device_code || `#${selected.device_id}` }}</dd>
      <dt>所属场站</dt>
      <dd>{{ selected.station_code || '—' }}</dd>
      <dt>触发时间</dt>
      <dd class="num">{{ stamp(selected.triggered_at) }}</dd>
      <dt>规则版本</dt>
      <dd class="num">{{ selected.rule_version }}</dd>
      <dt>关闭原因</dt>
      <dd>{{ selected.close_reason || '—' }}</dd>
    </dl>

    <h3 class="block-title">处置时间线</h3>
    <ol class="timeline">
      <li v-for="step in timeline" :key="step.key" :class="{ 'is-done': step.done }">
        <span class="node"></span>
        <div>
          <div class="step-label">{{ step.label }}</div>
          <div class="step-time num">{{ step.at ? stamp(step.at) : '未发生' }}</div>
        </div>
      </li>
    </ol>

    <p class="panel-note">
      仅可确认尚未恢复的未处理告警。
      归档后移出列表，历史保留，无法撤销。
    </p>

    <FieldRecords target="alarms" :target-id="selected.id" />

    <template #footer>
      <RouterLink class="btn btn-sm" :to="`/devices?device=${selected.device_id}`" @click="close">
        <Icon name="arrowUpRight" :size="14" />查看设备
      </RouterLink>
      <span class="grow"></span>
      <button class="btn btn-sm" @click="close">关闭</button>
      <button class="btn btn-sm" :disabled="busy" @click="archiveOne(selected)">
        <Icon name="inbox" :size="14" />归档
      </button>
      <button
        class="btn btn-sm btn-primary"
        :disabled="busy || !canAck(selected)"
        :title="canAck(selected) ? '标记为已确认' : '仅未处理且未恢复的告警可以确认'"
        @click="ack(selected)"
      >
        <Icon name="check" :size="14" />{{ ackLabel(selected) }}
      </button>
    </template>
  </Drawer>
</template>

<style scoped>
.archive-cell { padding-left:4px; padding-right:4px; }
.archive-action { display:grid; place-items:center; width:32px; height:34px; border-radius:var(--r-sm); color:var(--ink-3); }
.archive-action:hover { color:var(--brand); background:var(--brand-soft); }
.archive-action:focus-visible { outline:2px solid var(--brand); }
.archive-action:disabled { opacity:.4; cursor:wait; }

/* ---------- 概览条 ---------- */

.strip {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
}

.strip-cell {
  padding: 15px 18px 14px;
  border-left: 1px solid var(--line-soft);
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.strip-cell:first-child {
  border-left: 0;
}

.strip-label {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-size: 12px;
  color: var(--ink-3);
}

.strip-label i {
  width: 7px;
  height: 7px;
  border-radius: 50%;
}

.strip-value {
  font-size: 24px;
  font-weight: 700;
  letter-spacing: -0.02em;
  color: var(--ink);
  line-height: 1.25;
}

.strip-note {
  font-size: 11px;
  color: var(--ink-4);
}

/* ---------- 筛选 ---------- */

.filters {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  padding: 0 18px 14px;
}

.alarm-table {
  table-layout: fixed;
}

.alarm-table td {
  padding-top: 9px;
  padding-bottom: 9px;
  overflow: hidden;
}

.sim {
  margin-left: 6px;
  padding: 0 5px;
  border-radius: var(--r-pill);
  background: var(--violet-soft);
  border: 1px solid var(--violet-line);
  color: var(--chip-violet-ink);
  font-size: 9.5px;
  line-height: 15px;
  display: inline-block;
}

.over {
  color: var(--bad);
  font-weight: 650;
}

.day {
  margin-left: 7px;
  font-size: 10.5px;
  color: var(--ink-4);
}

/* ---------- 批量模式 ---------- */
.batch-toggle { margin-left:auto; min-width:132px; height:44px; padding:0 18px; font-size:14px; }
.batch-toggle.is-on { color:var(--brand-deep); border-color:var(--brand-line); background:var(--brand-soft); }
.batch-hint { margin:0; padding:0 18px 12px; color:var(--ink-2); font-size:12px; }
.alarm-table tbody tr td { transition:background-color .22s ease, box-shadow .22s ease; }
.alarm-table tbody tr.is-selectable:hover td { background:color-mix(in srgb, var(--brand-soft) 58%, var(--card)); }
.alarm-table tbody tr.is-picked td,
.alarm-table tbody tr.is-picked:hover td { background:var(--brand-soft); }
.alarm-table tbody tr.is-picked td:first-child { box-shadow:inset 3px 0 var(--brand); }
.alarm-table tbody tr:focus-visible { outline:2px solid var(--brand); outline-offset:-2px; }
@media (prefers-reduced-motion:reduce) { .alarm-table tbody tr td { transition:none; } }

/* ---------- 抽屉 ---------- */

.detail-tags {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.metric-panel {
  margin-top: 16px;
  padding: 14px;
  border-radius: var(--r-md);
  background: var(--card-soft);
  border: 1px solid var(--line-soft);
}

.metric-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  font-size: 12px;
  color: var(--ink-2);
}

.metric-head b {
  font-size: 17px;
  color: var(--ink);
  margin-left: 3px;
}

.metric-unit {
  margin-left: 2px;
  font-size: 11px;
  color: var(--ink-3);
}

.metric-track {
  position: relative;
  height: 9px;
  margin: 12px 0 9px;
  border-radius: var(--r-pill);
  background: var(--track-bg);
}

.metric-track .fill {
  display: block;
  height: 100%;
  border-radius: var(--r-pill);
  background: linear-gradient(90deg, #f87171, #ef4444);
}

.metric-track .thr {
  position: absolute;
  top: -4px;
  bottom: -4px;
  width: 2px;
  border-radius: 2px;
  background: var(--ink-2);
  z-index: 1;
}

.metric-foot {
  display: flex;
  justify-content: space-between;
  font-size: 11px;
  color: var(--bad-deep);
}

.metric-foot .muted {
  color: var(--ink-3);
}

.block-title {
  margin: 20px 0 10px;
  font-size: 12px;
  font-weight: 650;
  color: var(--ink-2);
}

.timeline {
  list-style: none;
  margin: 0;
  padding: 0 0 0 4px;
  display: flex;
  flex-direction: column;
  gap: 0;
}

.timeline li {
  position: relative;
  display: flex;
  gap: 12px;
  padding: 0 0 16px 14px;
  border-left: 1px solid var(--line);
}

.timeline li:last-child {
  padding-bottom: 0;
  border-left-color: transparent;
}

.timeline .node {
  position: absolute;
  left: -4.5px;
  top: 3px;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--field-bg);
  border: 2px solid var(--line-strong);
}

.timeline li.is-done .node {
  border-color: var(--brand);
  background: var(--brand);
}

.step-label {
  font-size: 12.5px;
  color: var(--ink-2);
  font-weight: 550;
}

.timeline li.is-done .step-label {
  color: var(--ink);
}

.step-time {
  font-size: 11px;
  color: var(--ink-3);
  margin-top: 1px;
}

@container business (max-width: 1100px) {
  .alarm-table {
    min-width: 960px;
  }
}

.table .num.tight,
.alarm-table td:nth-child(6) {
  white-space: nowrap;
}

@container business (max-width: 900px) {
  .strip {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .strip-cell:nth-child(3) {
    border-left: 0;
    border-top: 1px solid var(--line-soft);
  }

  .strip-cell:nth-child(4) {
    border-top: 1px solid var(--line-soft);
  }
}

@container business (max-width: 680px) {
  .alarm-table {
    min-width: 760px;
  }
}

/* 并排时优先保留数值和操作列，空间不足再在表格内横滚。 */
@container business (max-width: 960px) {
  .with-assistant .alarm-table { min-width: 824px; }
  .with-assistant .alarm-table :is(th, td) { padding-inline: 7px; }
  .with-assistant .alarm-table :is(th, td):first-child { padding-left: 10px; padding-right: 0; }
  .with-assistant .alarm-table :is(th, td):last-child { padding-inline: 0; }
  .with-assistant .day { display: block; margin-left: 0; }
}
</style>
