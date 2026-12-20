import { describe, expect, it } from 'vitest'
import { panelLayout } from '../src/lib/assistant-layout'

const defaults = { mode: 'split', width: null } as const

describe('侧边助手布局', () => {
  it.each([
    [901, 373],
    [1280, 400],
    [1440, 432],
    [1920, 520],
  ])('首次在 %i px 桌面打开时并排并为业务区留空间', (viewport, width) => {
    expect(panelLayout(viewport, defaults)).toMatchObject({ desktop: true, split: true, width })
  })

  it('悬浮时可占用更多空间，切回并排只临时限制显示宽度', () => {
    const preferred = { mode: 'split', width: 680 } as const
    expect(panelLayout(1024, preferred).width).toBe(496)
    expect(panelLayout(1024, { ...preferred, mode: 'float' })).toMatchObject({ split: false, width: 680 })
    expect(panelLayout(1440, preferred).width).toBe(680)
  })

  it('平板悬浮、手机全屏，不改写桌面偏好', () => {
    const preferred = { mode: 'split', width: 720 } as const
    expect(panelLayout(900, preferred)).toMatchObject({ desktop: false, split: false, fullscreen: false })
    expect(panelLayout(601, preferred)).toMatchObject({ split: false, fullscreen: false, width: 505 })
    expect(panelLayout(600, preferred)).toMatchObject({ split: false, fullscreen: true, width: 600 })
    expect(panelLayout(320, preferred).width).toBe(320)
    expect(panelLayout(1600, preferred)).toMatchObject({ split: true, width: 720 })
  })

  it('限制用户指定的面板宽度', () => {
    expect(panelLayout(1920, { ...defaults, width: 200 }).width).toBe(360)
    expect(panelLayout(1920, { ...defaults, width: 900 }).width).toBe(720)
  })
})
