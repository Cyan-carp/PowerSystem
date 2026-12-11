import { beforeEach, describe, expect, it } from 'vitest'
import {
  activeNames,
  enforceLimit,
  markLoadFailed,
  markLoaded,
  needsRevalidate,
  noteActivate,
  pickVictims,
  pinPage,
  resetPageCache,
  snapshotPageCache,
  unpinPage,
} from './page-cache'
import type { CacheEntry } from './page-cache'

let seq = 0
const entry = (name: string, firstOpenedAt: number, lastActivatedAt: number, weight = 1): CacheEntry => ({
  name,
  firstOpenedAt,
  lastActivatedAt,
  weight,
  seq: ++seq,
})

beforeEach(() => {
  seq = 0
  resetPageCache()
})

describe('pickVictims', () => {
  it('lru 淘汰最久未访问的，当前页永不入选', () => {
    const list = [entry('a', 1, 100), entry('b', 2, 50), entry('c', 3, 10)]
    expect(pickVictims(list, 2, 'lru', 'c')).toEqual(['b'])
  })

  it('fifo 淘汰最早打开的', () => {
    const list = [entry('a', 1, 100), entry('b', 2, 50), entry('c', 3, 10)]
    expect(pickVictims(list, 2, 'fifo', 'c')).toEqual(['a'])
  })

  it('权重一次减到位：淘汰一个重页就够，不再多杀一个', () => {
    const list = [entry('a', 1, 50, 2), entry('b', 2, 90), entry('c', 3, 80)]
    expect(pickVictims(list, 2, 'lru', 'c')).toEqual(['a'])
  })

  it('预算内不淘汰', () => {
    const list = [entry('a', 1, 100), entry('b', 2, 90)]
    expect(pickVictims(list, 2, 'lru', 'b')).toEqual([])
  })

  it('当前页即使最老也不会被选', () => {
    const list = [entry('a', 1, 1), entry('b', 2, 2)]
    expect(pickVictims(list, 1, 'fifo', 'a')).toEqual(['b'])
  })

  it('只剩当前页且它本身就超预算时，返回空数组', () => {
    expect(pickVictims([entry('a', 1, 1, 2)], 1, 'lru', 'a')).toEqual([])
  })

  it('锁定的页面不参与淘汰', () => {
    const list = [entry('a', 1, 10), entry('b', 2, 20), entry('c', 3, 30)]
    expect(pickVictims(list, 2, 'lru', 'c', new Set(['a']))).toEqual(['b'])
  })

  it('同毫秒时按登记顺序兜底，顺序可复现', () => {
    const list = [entry('a', 5, 5), entry('b', 5, 5)]
    expect(pickVictims(list, 1, 'lru', 'c')).toEqual(['a'])
  })
})

describe('enforceLimit', () => {
  it('超预算时摘掉白名单条目并清掉注册表', () => {
    noteActivate('a', 1, 1_000)
    noteActivate('b', 1, 2_000)
    noteActivate('c', 1, 3_000)

    expect(enforceLimit('c', 2)).toEqual(['a'])
    expect(activeNames.value).toEqual(['b', 'c'])
    expect(snapshotPageCache().map((item) => item.name)).toEqual(['b', 'c'])
  })

  it('预算内返回空数组', () => {
    noteActivate('a', 1, 1_000)
    expect(enforceLimit('a', 8)).toEqual([])
  })

  it('钉住的页面即使最老也不会被淘汰', () => {
    noteActivate('a', 1, 1_000)
    noteActivate('b', 1, 2_000)
    noteActivate('c', 1, 3_000)
    pinPage('a')

    expect(enforceLimit('c', 2)).toEqual(['b'])
    expect(activeNames.value).toEqual(['a', 'c'])

    unpinPage('a')
  })
})

describe('needsRevalidate', () => {
  it('ttl 为 0 时不自动刷新', () => {
    expect(needsRevalidate('a', 0, 10_000)).toBe(false)
  })

  it('没打过点视为过期', () => {
    expect(needsRevalidate('a', 100, 10_000)).toBe(true)
  })

  it('未到期不刷，到期才刷', () => {
    markLoaded('a', 1_000)
    expect(needsRevalidate('a', 100, 1_050)).toBe(false)
    expect(needsRevalidate('a', 100, 1_100)).toBe(true)
  })

  it('失败后走短冷却，冷却结束无视 TTL 重试一次', () => {
    markLoaded('a', 1_000)
    markLoadFailed('a', 2_000)

    expect(needsRevalidate('a', 120_000, 2_500)).toBe(false)
    expect(needsRevalidate('a', 120_000, 12_000)).toBe(true)
  })

  it('失败后再次成功会清掉冷却', () => {
    markLoadFailed('a', 2_000)
    markLoaded('a', 3_000)

    expect(needsRevalidate('a', 100, 3_050)).toBe(false)
  })
})

describe('noteActivate', () => {
  it('首次打开时间只记一次，最近访问每次都更新', () => {
    noteActivate('a', 1, 1_000)
    noteActivate('a', 1, 5_000)

    const [item] = snapshotPageCache()
    expect(item.firstOpenedAt).toBe(1_000)
    expect(item.lastActivatedAt).toBe(5_000)
    expect(activeNames.value).toEqual(['a'])
  })
})

describe('resetPageCache', () => {
  it('清空白名单、注册表、锁定与取数打点', () => {
    noteActivate('a', 1, 1_000)
    markLoaded('a', 1_000)
    pinPage('a')
    resetPageCache()

    expect(activeNames.value).toEqual([])
    expect(snapshotPageCache()).toEqual([])
    expect(needsRevalidate('a', 100, 10_000)).toBe(true)

    /* 锁定也要一起清，否则下一轮淘汰会被上一轮的 pin 挡住 */
    noteActivate('a', 1, 20_000)
    noteActivate('b', 1, 21_000)
    expect(enforceLimit('b', 1)).toEqual(['a'])
  })
})
