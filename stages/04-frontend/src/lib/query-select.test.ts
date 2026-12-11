import { describe, expect, it } from 'vitest'
import { parseQueryId, selectByQueryId } from './query-select'

describe('parseQueryId', () => {
  it('接受正整数与纯数字字符串', () => {
    expect(parseQueryId('42')).toBe(42)
    expect(parseQueryId(42)).toBe(42)
    expect(parseQueryId(' 7 ')).toBe(7)
  })

  it('数组只取第一个元素：vue-router 对重复参数给数组', () => {
    expect(parseQueryId(['9', '10'])).toBe(9)
  })

  it('缺省、空串、非数字、零与负数都算没有 id', () => {
    for (const raw of [undefined, null, '', 'abc', '12abc', '0', '-3', 0, -1, [], '1.5']) {
      expect(parseQueryId(raw)).toBeNull()
    }
  })
})

describe('selectByQueryId', () => {
  const rows = [
    { device_id: 7, name: 'A' },
    { device_id: 8, name: 'B' },
  ]

  it('按指定键找到同一行', () => {
    expect(selectByQueryId(rows, '8', 'device_id')).toEqual({ device_id: 8, name: 'B' })
  })

  it('没有 id 就是关着——缓存页不能沿用上一次的选中项', () => {
    expect(selectByQueryId(rows, undefined, 'device_id')).toBeNull()
  })

  it('id 在别的页面成立、在本页找不到时也算关着', () => {
    expect(selectByQueryId(rows, '9', 'device_id')).toBeNull()
    expect(selectByQueryId([], '7', 'device_id')).toBeNull()
    expect(selectByQueryId(null, '7', 'device_id')).toBeNull()
  })

  it('键不同也可以复用：告警页的 id 是告警号，不是设备号', () => {
    const alarms = [{ id: 3, metric: 'temperature' }, { id: 7, metric: 'voltage' }]
    expect(selectByQueryId(alarms, '7', 'id')).toEqual({ id: 7, metric: 'voltage' })
  })
})
