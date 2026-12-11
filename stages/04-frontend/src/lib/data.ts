/**
 * 组合查询：告警接口只给 device_id，设备编码与名称需要在前端按台账补齐。
 * 真实后端 /devices 的 page_size 上限是 100，这里按页取全量并缓存 60 秒。
 * 首屏只先取第 1 页拿到 total，其余页并发取：公网单次往返约 430ms，串行翻页会把等待翻倍。
 */
import { api } from './api'
import type { Alarm, Device } from './api'

export interface AlarmView extends Alarm {
  device_code: string
  device_name: string
  station_code: string
}

const PAGE_SIZE = 100
const MAX_PAGES = 20
const CACHE_TTL_MS = 60_000

let cache: { at: number; rows: Device[] } | null = null

export async function deviceIndex(): Promise<Map<number, Device>> {
  if (cache && Date.now() - cache.at < CACHE_TTL_MS) return new Map(cache.rows.map((item) => [item.id, item]))
  const first = await api.devices({ page: 1, pageSize: PAGE_SIZE })
  const rows: Device[] = [...first.list]
  const pages = Math.min(MAX_PAGES, Math.ceil(first.total / PAGE_SIZE))
  if (pages > 1) {
    const rest = await Promise.all(
      Array.from({ length: pages - 1 }, (_, offset) => api.devices({ page: offset + 2, pageSize: PAGE_SIZE })),
    )
    for (const payload of rest) rows.push(...payload.list)
  }
  cache = { at: Date.now(), rows }
  return new Map(rows.map((item) => [item.id, item]))
}

export async function fetchAlarmViews(limit = 100): Promise<{ list: AlarmView[]; total: number }> {
  const [page, index] = await Promise.all([api.alarms({ page: 1, pageSize: Math.min(100, limit) }), deviceIndex()])
  return {
    total: page.total,
    list: page.list.map((alarm) => {
      const device = index.get(alarm.device_id)
      return {
        ...alarm,
        device_code: device?.device_code || `#${alarm.device_id}`,
        device_name: device?.name || '',
        station_code: device?.station_code || '',
      }
    }),
  }
}

/** 预测因子名 → 中文，未收录的保留原名，避免编造语义。 */
export const FEATURE_CN: Record<string, string> = {
  temperature_last: '窗口末温度',
  temperature_mean: '平均温度',
  temperature_std: '温度标准差',
  temperature_slope: '温度变化率',
  temperature_residual_last: '温度残差',
  temperature_residual_slope: '温度残差变化率',
  temperature_rising_minutes: '温度残差上升次数',
  power_last: '窗口末功率',
  power_mean: '平均功率',
  power_std: '功率标准差',
  power_slope: '功率变化率',
  voltage_mean: '平均电压',
  voltage_std: '电压标准差',
  current_mean: '平均电流',
  current_std: '电流标准差',
  temperature_mean_1h: '近 1 小时平均温度',
  power_drop_ratio: '功率跌落比例',
  voltage_std_1h: '近 1 小时电压标准差',
  current_mean_1h: '近 1 小时平均电流',
  fault_code_24h: '24 小时故障码次数',
}

export const FEATURE_UNIT: Record<string, string> = {
  temperature_last: '℃',
  temperature_mean: '℃',
  temperature_std: '℃',
  temperature_slope: '℃/min',
  temperature_residual_last: '℃',
  temperature_residual_slope: '℃/min',
  // features.extract 实际计数相邻有效采样的残差上升，不是连续持续分钟数。
  temperature_rising_minutes: '次',
  power_last: 'kW',
  power_mean: 'kW',
  power_std: 'kW',
  power_slope: 'kW/min',
  voltage_mean: 'V',
  voltage_std: 'V',
  current_mean: 'A',
  current_std: 'A',
  temperature_mean_1h: '℃',
  power_drop_ratio: '无量纲',
  voltage_std_1h: 'V',
  current_mean_1h: 'A',
  fault_code_24h: '次',
}
