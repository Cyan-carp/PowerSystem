/**
 * 报表窗口的两端收整点规则。
 *
 * 为什么必须收整点：小时汇总表 `availability_hourly` 只覆盖已封闭的整点，窗口两端
 * 一旦落在半个桶上，后端就要对每台设备首尾各补一次原始区间查询（143 台 × 2 次，
 * 实测 5.2–5.6 秒）；两端都在整点上时同一区间约 0.15 秒。
 *
 * 规则只有一条：收整点之后区间必须至少 1 小时，否则返回 null 由调用方拦下。
 */
export const HOUR = 3_600_000

export interface AlignedWindow {
  /** 起点向上取整到整点（毫秒） */
  start: number
  /** 终点向下取整到整点（毫秒） */
  end: number
}

/** 按整点收口；收口后不足 1 小时（含空区间）返回 null */
export const alignReportWindow = (start: number, end: number): AlignedWindow | null => {
  const from = Math.ceil(start / HOUR) * HOUR
  const to = Math.floor(end / HOUR) * HOUR
  return to - from >= HOUR ? { start: from, end: to } : null
}
