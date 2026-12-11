/**
 * 窗口收整点规则的边界：够不够 1 小时、收口方向对不对。
 */
import { describe, expect, it } from 'vitest'
import { HOUR, alignReportWindow } from './report-window'

const at = (iso: string) => Date.parse(iso)

describe('alignReportWindow', () => {
  it('两端都在整点时原样返回', () => {
    const start = at('2026-12-01T11:00:00Z')
    const end = at('2026-12-08T11:00:00Z')
    expect(alignReportWindow(start, end)).toEqual({ start, end })
  })

  it('起点向上取整、终点向下取整', () => {
    expect(alignReportWindow(at('2026-12-01T11:48:00Z'), at('2026-12-08T11:48:00Z'))).toEqual({
      start: at('2026-12-01T12:00:00Z'),
      end: at('2026-12-08T11:00:00Z'),
    })
  })

  it('非整点区间收口后仍够 1 小时时放行', () => {
    expect(alignReportWindow(at('2026-12-01T11:59:00Z'), at('2026-12-01T13:01:00Z'))).toEqual({
      start: at('2026-12-01T12:00:00Z'),
      end: at('2026-12-01T13:00:00Z'),
    })
  })

  it('收口后正好 1 小时放行', () => {
    expect(alignReportWindow(at('2026-12-01T11:30:00Z'), at('2026-12-01T13:30:00Z'))).toEqual({
      start: at('2026-12-01T12:00:00Z'),
      end: at('2026-12-01T13:00:00Z'),
    })
  })

  it('收口后落在同一个整点（空区间）拦下', () => {
    expect(alignReportWindow(at('2026-12-01T11:30:00Z'), at('2026-12-01T12:30:00Z'))).toBeNull()
  })

  it('收口后不足 1 小时拦下', () => {
    expect(alignReportWindow(at('2026-12-01T11:10:00Z'), at('2026-12-01T11:50:00Z'))).toBeNull()
  })

  it('整点起止但跨不满 1 小时拦下', () => {
    expect(alignReportWindow(at('2026-12-01T11:00:00Z'), at('2026-12-01T11:59:59Z'))).toBeNull()
  })

  it('起止倒置拦下', () => {
    expect(alignReportWindow(at('2026-12-08T11:00:00Z'), at('2026-12-01T11:00:00Z'))).toBeNull()
  })

  it('收口结果恒为整点', () => {
    const result = alignReportWindow(at('2026-12-01T11:48:17Z'), at('2026-12-08T11:48:43Z'))
    expect(result).not.toBeNull()
    expect(result!.start % HOUR).toBe(0)
    expect(result!.end % HOUR).toBe(0)
  })
})
