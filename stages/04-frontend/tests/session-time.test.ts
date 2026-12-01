import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { sessionUpdated } from '../src/lib/format'

// 固定「现在」= 北京时间 2026-11-28 12:00，避免用例随真实时间漂移。
const NOW = Date.parse('2026-11-28T04:00:00Z')
const HOUR = 60 * 60 * 1000

describe('sessionUpdated', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date(NOW))
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  it('24 小时内沿用相对时间', () => {
    expect(sessionUpdated(new Date(NOW - 3 * 1000).toISOString())).toBe('刚刚更新')
    expect(sessionUpdated(new Date(NOW - 10 * 60 * 1000).toISOString())).toBe('10 分前更新')
    expect(sessionUpdated(new Date(NOW - 5 * HOUR).toISOString())).toBe('5 小时前更新')
    expect(sessionUpdated(new Date(NOW - 23 * HOUR).toISOString())).toBe('23 小时前更新')
  })

  it('24 小时到 3 天按天显示', () => {
    expect(sessionUpdated(new Date(NOW - 24 * HOUR).toISOString())).toBe('1 天前更新')
    expect(sessionUpdated(new Date(NOW - 25 * HOUR).toISOString())).toBe('1 天前更新')
    expect(sessionUpdated(new Date(NOW - 50 * HOUR).toISOString())).toBe('2 天前更新')
    expect(sessionUpdated(new Date(NOW - 72 * HOUR).toISOString())).toBe('3 天前更新')
  })

  it('超过 3 天按北京时间日期显示', () => {
    // 73 小时前 = 北京时间 2026-11-25 11:00
    expect(sessionUpdated(new Date(NOW - 73 * HOUR).toISOString())).toBe('2026.11.25')
    // 40 天前 = 北京时间 2026-10-19 12:00，验证跨月与两位补零
    expect(sessionUpdated(new Date(NOW - 40 * 24 * HOUR).toISOString())).toBe('2026.10.19')
  })

  it('缺失或非法时间给占位符', () => {
    expect(sessionUpdated(null)).toBe('—')
    expect(sessionUpdated(undefined)).toBe('—')
    expect(sessionUpdated('')).toBe('—')
    expect(sessionUpdated('not-a-time')).toBe('—')
  })

  it('时钟偏差导致的将来时间按刚刚处理', () => {
    expect(sessionUpdated(new Date(NOW + 20 * 60 * 1000).toISOString())).toBe('刚刚更新')
  })
})
