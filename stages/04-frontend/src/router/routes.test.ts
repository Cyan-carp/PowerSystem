import { describe, expect, it } from 'vitest'
import { routes } from './routes'

/**
 * meta.cache.name 是 KeepAlive 的匹配键，写错不会报错、只会静默不缓存。
 * 这里把每条缓存路由的懒加载组件真的取出来，断言它自报的 name 与 meta 一致。
 */
const cached = routes.filter((route) => route.meta?.cache)

describe('路由缓存元数据', () => {
  it('至少有一条缓存路由', () => {
    expect(cached.length).toBeGreaterThan(0)
  })

  for (const route of cached) {
    const cache = route.meta?.cache
    if (!cache) continue
    it(`${cache.name} 与组件 name 一致`, async () => {
      const load = route.component as unknown as () => Promise<{ default: { name?: string } }>
      const mod = await load()
      expect(mod.default.name).toBe(cache.name)
    })
  }
})
