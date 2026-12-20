import { describe, expect, it } from 'vitest'
import { assistantPage, pageExcerpt, readAssistantPage } from '../src/lib/assistant-page'

describe('侧边助手页面引用', () => {
  it('仅业务白名单提供页面名和提问建议', () => {
    expect(assistantPage('alarms')?.title).toBe('告警中心')
    expect(assistantPage('devices')?.suggestions.length).toBeGreaterThan(0)
    for (const page of ['account-settings', 'login', 'assistant', 'constructor', 'unknown']) {
      expect(assistantPage(page)).toBeNull()
      expect(pageExcerpt(page, ['测试'])).toBeUndefined()
    }
    expect(readAssistantPage('alarms')).toBeUndefined()
  })

  it('保留当前筛选、表头、数值和单位，跳过敏感行', () => {
    const result = pageExcerpt('alarms', [
      ' 已选  未处理 ', '设备 | 实测值 | 阈值', 'A-01 | 82 °C | 75 °C',
      'https://example.org/', '账号 a@example.org', 'token: example', '备注：内部信息',
      '   ', '联系电话 13800000000', 'API_KEY=example', 'Cookie: example',
    ])
    expect(result).toEqual({
      page: 'alarms', title: '告警中心', truncated: false,
      content: '已选 未处理\n设备 | 实测值 | 阈值\nA-01 | 82 °C | 75 °C',
    })
    expect(pageExcerpt('alarms', [' ', '密钥'])).toBeUndefined()
  })

  it('按完整行限制摘录大小，明确说明截断', () => {
    const line = '站'.repeat(2199)
    expect(pageExcerpt('overview', [line, '32 kW'])).toMatchObject({ content: line, truncated: true })
    expect(pageExcerpt('overview', [line + '点'])?.truncated).toBe(false)
  })
})
