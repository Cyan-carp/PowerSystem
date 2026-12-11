/**
 * 地址栏 `?id=` 与抽屉选中项之间的唯一解释规则。
 *
 * 健康排行、故障预测、告警中心都把「开着的抽屉」写进 URL 的 `id`。URL 是全局的，
 * 而缓存页即使不可见、它的 watch 仍会跑——同一个 `id` 被三页各自解释一次，
 * 就会出现「在 A 页点一行，B 页的抽屉也弹出来」。所以：
 *
 * 1. 解释只有这一份实现，谁都不许自己 `Number(route.query.id)`；
 * 2. 没有 id 就等于关着——缓存页不会拿上一次的选中项接着显示；
 * 3. 找不到对应行也等于关着，不保留一个已被筛掉的旧对象。
 *
 * 至于「不可见时不渲染」由 `Drawer` + `PAGE_ACTIVE` 负责，两边合起来才是完整的。
 */

/** 只接受正整数：`?id=abc`、`?id=0`、`?id=-1`、`?id=` 一律当作没有 */
export function parseQueryId(raw: unknown): number | null {
  const text = Array.isArray(raw) ? raw[0] : raw
  if (typeof text !== 'string' && typeof text !== 'number') return null
  if (typeof text === 'string' && !/^\d+$/.test(text.trim())) return null
  const id = Number(text)
  return Number.isInteger(id) && id > 0 ? id : null
}

/** 按 `?id=` 在给定行里找选中项；没有 id、id 非法或找不到都返回 null */
export function selectByQueryId<T>(
  rows: readonly T[] | null | undefined,
  raw: unknown,
  key: keyof T,
): T | null {
  const id = parseQueryId(raw)
  if (id == null || !rows) return null
  return rows.find((row) => Number(row[key]) === id) ?? null
}
