import { guides } from './page-guide'

// 同时是允许引用的路由白名单。新增页面必须先核对可以外发的内容。
const prompts: Record<string, string[]> = {
  overview: ['这页有哪些异常值得优先关注？', '从各站设备状态看，哪一站需要先排查？'],
  alarms: ['当前列表里，哪些告警应优先处理？', '第一条告警的实测值超过阈值多少？'],
  devices: ['当前筛选下有哪些设备需要关注？', '从最近接收时间能判断设备离线吗？'],
  'device-detail': ['这台设备的健康分受什么影响？', '帮我解读这台设备的最新遥测。'],
  health: ['当前排行中，哪些设备需要优先排查？', '第一台设备的扣分原因是什么？'],
  predictions: ['列表中有哪些高风险设备？', '如何判断这里的预测结果是否还有效？'],
  'model-quality': ['帮我解读这页的模型表现。', '哪些指标需要结合样本量来看？'],
  reports: ['帮我解读当前报表的主要指标。', '这份报表的统计范围是什么？'],
  schedules: ['页面上有哪些正在运行的任务？', '这些任务下次何时执行？'],
  about: ['页面上哪些数据属于演示数据？', '在哪里看当前版本？', '这个平台适合哪些运维工作？'],
}

export function assistantPage(page: string) {
  if (!Object.hasOwn(prompts, page)) return null
  const { title, question } = guides[page]
  return { page, title, suggestions: question ? [...prompts[page], question] : prompts[page] }
}

export type PageExcerpt = { page: string; title: string; content: string; truncated: boolean }

// 保留指标与单位、表头与行的对应关系。只消费业务容器的文本，不复制 HTML、链接或表单值。
const skip = [
  'script', 'style', 'noscript', 'svg', 'canvas', 'iframe', 'textarea', 'form', 'pre', 'code',
  '[hidden]', '[aria-hidden="true"]', '[contenteditable]', '[data-ai-exclude]', '[role="dialog"]',
  '.field-search', '.error-box', '[role="alert"]', '.card-menu', '.run-panel', '.review-id',
  '.preview-body', '.task-actions', '.btn', '.icon-btn', '.page-actions > a',
  '.seg button:not(.is-on)', '[aria-pressed="false"]', '[aria-selected="false"]',
].join(',')
const group = [
  'tr', '.stat', '.strip-cell', '.tele-cell', '.card-head', '.task-main', '.seg', '.score-row',
  '.fleet-row', '.alarm-row', '.attention-item', '.review', 'li', 'p', 'h1', 'h2', 'h3', 'dd',
].join(',')
const sensitive = /https?:\/\/|www\.|\S+@\S+\.\S+|\b(?:password|token|authorization|bearer|api[_ -]?key|secret|cookie)\b|密码|密钥|令牌|私钥|备注|1[3-9]\d{9}\b/i

// 低于网关及服务的上限，保留 JSON 转义开销。遇到超长行不拼出半个数值。
export function pageExcerpt(page: string, rows: string[]): PageExcerpt | undefined {
  const info = assistantPage(page)
  if (!info) return
  const lines: string[] = []
  let size = 0
  let truncated = false
  for (const row of rows) {
    const line = row.replace(/\s+/g, ' ').trim()
    if (!line || sensitive.test(line)) continue
    if (size + line.length > 2200) {
      truncated = true
      break
    }
    lines.push(line)
    size += line.length + 1
  }
  if (lines.length) return { page, title: info.title, content: lines.join('\n'), truncated }
}

export function readAssistantPage(page: string, root?: HTMLElement): PageExcerpt | undefined {
  if (!root?.isConnected || !assistantPage(page)) return
  const rows: string[] = []
  let line: string[] = []
  const flush = () => {
    if (line.length) rows.push(line.join(' '))
    line = []
  }
  const visit = (node: Node) => {
    if (node.nodeType === Node.TEXT_NODE) {
      const text = node.textContent?.trim()
      if (text) line.push(text)
      return
    }
    if (!(node instanceof HTMLElement) || node.matches(skip)) return
    const style = getComputedStyle(node)
    if (style.display === 'none' || style.visibility !== 'visible' || style.opacity === '0') return
    if (node instanceof HTMLInputElement) {
      if (node.type === 'datetime-local' && node.closest('.filter-field,.range-field')) line.push(node.value)
      return
    }
    if (node instanceof HTMLSelectElement) {
      line.push('已选', node.selectedOptions[0]?.text ?? '')
      return
    }
    const block = node.matches(group)
    if (block && node.tagName !== 'DD') flush()
    if (node.matches('button.is-on,[aria-pressed="true"],[aria-selected="true"]')) line.push('已选')
    if (node.matches('td,th') && line.length) line.push('|')
    if (node.matches('details:not([open])')) {
      const summary = node.querySelector('summary')
      if (summary) visit(summary)
    } else {
      node.childNodes.forEach(visit)
    }
    if (block) flush()
  }
  visit(root)
  flush()
  return pageExcerpt(page, rows)
}
