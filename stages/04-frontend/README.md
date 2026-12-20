# 源网智联 · 前端（第四阶段）

新能源场站云边协同智能运维平台的前端：**浅色控制台**（灰蓝底、白卡片、蓝色主色、环图与面积图）。
Vue 3 + Vite + TypeScript，**不带 UI 组件库与图表库**——`Drawer` / `StatusChip` / `ToastHost` /
`PowerChart` / `DonutGauge` / `Icon` 都是本目录自研。

> 接口按 `stages/02-backend` 的 Gin 路由逐条对齐；本机 Mock 可用合成数据离线联调。
> 逐条对照见 [API-INVENTORY-20261029.md](./API-INVENTORY-20261029.md)，新旧能力差异与逐轮补齐见
> [PARITY-20261029.md](./PARITY-20261029.md)，视觉决策日志见 [DESIGN.md](./DESIGN.md)。
>
> **当前状态**：整站覆盖自 2026-10-30（`ui-cover-20261030-r6`）起上线；当前生产指针、镜像与回退依据见仓库[当前系统状态](../../notes/00-当前系统状态.md)，本页只描述源码行为。

## 快速开始

需要 Node.js 20.19+ 或 22.12+。依赖未安装时，先在 `stages/04-frontend` 运行 `npm ci`。本机系统 Node 22.11 低于 Vite 8 要求时，用托管 Node 22.22 跑构建。

### 日常开发：连接 home-dev API

具备 `home-dev` 的 SSH 访问权限后，按 [home-dev 连接手册](../02-backend/deploy/home-dev/README.md)的方式 A 建立隧道、核对 API 并启动 Vite。打开 <http://127.0.0.1:5173/>，使用开发环境账号登录。

### 离线联调：使用本机 Mock

仅在本机已有 `dev/mock-server.mjs` 时使用以下命令。`dev/` 被 Git 忽略，新检出的仓库不会带这个文件。Vite 的 `/api` 与 `/ws` 默认代理到 `http://127.0.0.1:8080`；从 home-dev 切回时，把 `VITE_API_TARGET` 恢复为该地址后重启 Vite。

```bash
# 终端 1：假后端，监听 127.0.0.1:8080
node dev/mock-server.mjs

# 终端 2：前端，监听 127.0.0.1:5173（已固定 5173，strictPort）
npm run dev
```

打开 <http://127.0.0.1:5173/>，首次可用任意演示账号和非空密码登录；本机 Mock 在内存中记住该账号密码，后续登录会核对，重启 Mock 后重置。改动本机 Mock 后运行 `node --check dev/mock-server.mjs`。

### 演示登录与本地检查

登录页默认预填演示账号 `user`；演示密码从本目录已被 Git 忽略的 `.env.local` 中读取 `VITE_DEMO_PASSWORD`，未配置则密码为空。该变量在开发启动或构建时注入，构建机器须自行配置，不能把实际口令写入源码或提交配置文件。注入后的口令可从浏览器产物读取——这是 2026-12-01 所有者接受并**长期保留**的已知代价，不再要求"演示结束即清除配置并换口令"；但该账号只用于演示，不得承载真实业务数据、不得用于敏感操作，取舍记录见[已知限制与未生效改动](../../notes/06-当前系统状态/04-已知限制与未生效改动.md)。

```bash
npm run typecheck   # vue-tsc --noEmit
npm run build       # 先 typecheck 再 vite build，产物在 dist/
npm run test        # vitest（tests/ 下按模块拆分）
```

## 页面

| 路径 | 内容 |
| --- | --- |
| `/login` | 登录：账号密码 → token 与用户信息落本地，失败留在原页提示 |
| `/` | 场站总览：紧凑统计带、链路状态、功率曲线（可选时段）、场站对比、设备状态环图、告警构成 |
| `/alarms` | 告警中心：状态/级别筛选、分页、详情抽屉（含现场记录）、确认与归档、整行选择批量归档；`?status=&level=&id=` 双向同步 |
| `/devices` | 设备列表：按最近接收时间或编码排序、状态筛选、分页，点行进详情 |
| `/devices/:id` | 设备详情：档案、链路状态、健康评分、最新遥测、历史曲线（自选指标与时段、导出 CSV）、现场记录、该设备告警、失效风险 |
| `/health` | 健康排行：平均分与档位、排名、场站健康、评分依据与采样时间；`?state=scored\|unknown\|offline\|fault` |
| `/predictions` | 故障预测：概率条 + 阈值竖线、风险筛选、概率分布、特征贡献、人工反馈 |
| `/model-quality` | 模型质量：批次速览、指标与混淆矩阵、校准/增益/漂移、模型台账、人工复核统计 |
| `/reports` | 统计报表：可用率 / 告警及时性双页签 + 设备级可用率表；CSV 由浏览器用页面当前这份 JSON 本地生成（`src/lib/report-csv.ts`），**不回调后端重算**——后端 `format=csv` 接口保留但界面不再调用；`?tab=timeliness` |
| `/schedules` | 定期任务：我的任务、方案预演（只读回算命中差异）、最近审查；新建与修改走审批，批准后才生效 |
| `/assistant` | 智能助手：运行事件流、附件上传与引用、动作审批弹窗、产物下载、来源阅读、任务记录、历史会话与归档 |
| `/settings/account` | 账号与安全：本人资料、修改密码；管理员可注册账号并停用他人 |
| `/about` | 关于：版本、数据口径与使用边界 |

页面标题只出现在顶栏一处，页内不再重复大标题。顶栏搜索把关键词带到 `/devices?q=`；
右侧「告警解读」打开抽屉（结论 / 关键事实 / 建议动作 / 局限 / 证据快照，模型不可用时退回模板并标明）。

## 展示业务补充

| 能力 | 前端入口 | 组件 / 模块 | 后端约束 |
| --- | --- | --- | --- |
| 链路状态 | 总览、设备详情 | `TelemetryLinkPanel.vue` | 开关 `POWERSYSTEM_LINK_STATUS`；只读 |
| 现场记录 | 设备详情、告警详情 | `FieldRecords.vue` | 开关 `POWERSYSTEM_FIELD_RECORD_WRITES`；`request_id` 幂等 |
| 预测反馈 | 预测页 | `PredictionReview.vue` | 开关 `POWERSYSTEM_PREDICTION_FEEDBACK_WRITES`；`not_occurred` 窗口结束前提交 400；409 表示反馈版本或提交编号冲突 |
| 助手附件 | 助手输入区 | `lib/useAssistantAttachments.ts` | 开关 `POWERSYSTEM_ASSISTANT_ATTACHMENTS`；5 MiB，支持 pdf/docx/xlsx/csv/txt/log |
| 侧边 AI 助手 | 业务页右侧「问 AI」、指南「问助手」 | `App.vue`、`AssistantView.vue`、`lib/assistant-page.ts`、`lib/assistant-layout.ts` | 复用 `POST /api/v1/agent/runs` 的可选 `page_context` |
| 会话归档 | 助手历史会话 | `AssistantView.vue` | 归档即从默认列表消失，可恢复 |
| 账号与权限 | 账号与安全 | `AccountSettingsView.vue` | 管理员才能注册/停用；原始 user 才能停用管理员 |
| 模型通道与额度 | 顶栏额度、模型面板 | `ModelPanel.vue`、`lib/model-usage.ts` | 仅管理员；五项功能，09/10 余额未接入 |

详细设计与验收记录见[展示业务功能补充](../../notes/01-项目调研规划与开发建设记录/展示业务功能补充/00-索引·展示业务功能补充.md)。

### 侧边提问与当前页引用

业务页与 `/assistant` 共用一份助手视图。指南只预填问题。普通提问在发送时读取允许引用的业务页，`message` 只含问题，摘录单独放入 `page_context`。可先预览或移除引用。账号与安全页、完整助手和附件检索不附带页面内容。

`src/lib/assistant-layout.ts` 根据视口宽度和账号偏好计算布局。大于 900px 时首次默认并排，业务区为右侧面板留出空间，也可切换为悬浮。拖动左边界或聚焦后用方向键调宽，双击恢复自动宽度。最小化时保留当前草稿、对话和业务页筛选，再点「问 AI」恢复。

`localStorage` 的 `ceoc.assistant.layout.<用户 ID>` 只保存 `mode`（`split` 或 `float`）和 `width`（手动宽度或 `null`）。窗口缩窄时只限制显示宽度，重新放大后恢复偏好。存储损坏时回退到默认布局，禁用存储时仍可在当前页调整。

扩展可读页面时，先核对 `src/lib/assistant-page.ts` 的路由名单、字段范围、排除选择器与敏感行过滤，再检查阶段八的 `PAGE_NAMES` 是否接受同一路由。发送时重新取样，预览展开且内容变化时须复核后再次发送。重试沿用原始输入和幂等键。摘录与本轮工具限制见[侧边 AI 助手](../../notes/01-项目调研规划与开发建设记录/展示业务功能补充/13-侧边AI助手/01-侧边AI助手.md)和[阶段八接口](../08-agent-rag/README.md#接口与持久化)。

演示台的“服务器磁盘”卡片读取受演示台登录保护的 `GET /api/v1/demo-console/disk-capacity`，
显示宿主机业务数据盘（/srv/powersystem-data）的使用率、剩余空间和采样时间。页面打开后立即读取，此后每分钟刷新；
使用率达到 80% 提醒、达到 90% 告急。Prometheus 指标缺失、过期或请求失败时显示状态未知，
不沿用旧值；网页请求超过 10 秒会中止并显示未知，下个周期继续刷新。采样与告警规则在生产监控中独立运行；页面提示只在演示台打开时可见。

分项占用由宿主机只读采样器每 5 分钟测量业务盘目录，API 从只读挂载的快照读取，超过 15 分钟即显示未知；页面刷新不启动磁盘扫描。各行的“预期”是固定预算上限，未核定时显示“待建立”。盘级差额列出目录扫描与文件系统已用空间之间的差值，包含文件系统开销和采样期间变化。采样器与预算配置的安装入口见 `deploy/README.md`，是否已在生产启用只认唯一状态页。

## 手机端

壳层、业务页和侧边助手各自按可用宽度调整。

- **≤900px（手机 + 竖屏平板）**：左侧 9 枚图标的竖条隐藏，改为底部四格导航
  （总览 / 告警 / 设备 / 助手）+「更多」底部抽屉（健康 / 预测 / 模型 / 报表 / 任务 / 演示台 / 账号与安全 / 关于）。
  顶栏收缩为「页名 + 额度 / 解读 / 铃铛 / 主题 / 账号」，顶栏搜索让位（设备列表页自带搜索框），
  弹层改为贴视口右上角。规则集中在 `styles/shell.css` 的「手机端壳层」一节，
  底部固定元素统一读 `--mnav-h` / `--safe-b`（`env(safe-area-inset-bottom)`）。
- **各页面 ≤760/900px**：指标卡与表单降为单列或两列，宽表格保留 `min-width` 走横向滑动，
  抽屉占满整屏；助手页会话卡按 `100dvh` 铺满顶栏与导航条之间。
- **侧边助手**在 601–900px 时悬浮，可调宽。600px 及以下铺满屏幕，隐藏分隔条。两种窄屏布局都隐藏桌面模式切换按钮。

配套：`index.html` 带 `viewport-fit=cover` 与主题色，`100dvh` 兜底地址栏伸缩，
`PowerChart` 加 `touch-action: pan-y` 让横向拖动读点、纵向仍可滚动页面。
安卓安装包把本目录的页面装进 WebView，见 `stages/12-android-client/README.md`。

设计与验收记录（第八版）：`notes/01-项目调研规划与开发建设记录/V8.0.0-移动端与安卓客户端/00-索引·V8.0.0-移动端与安卓客户端.md`。

## 接口契约

前端只调 `src/lib/api.ts` 里的方法，每个方法对应真后端 `internal/api/server.go` 的一条路由。

- **有信封**：绝大多数接口返回 `{ code, message, data }`，`code !== 0` 即失败（`request()`）。
- **裸 JSON**：`/agent/runs`、`/agent/schedules`、`/agent/rule-preview`、产物元数据由网关原样透出、
  不套信封（`rawRequest()`）。两类混用会直接白屏，改接口前先看 handler 是 `ok(c, …)` 还是 `c.Data(…)`。
- **鉴权**：除 `POST /auth/login`、`GET /ping` 外都要 `Authorization: Bearer`；401 只有一个出口
  （`lib/auth.ts` 清会话 → 通知 → 带 `redirect` 回登录页）。

| 端点 | 关键约束 |
| --- | --- |
| `POST /auth/login` | 免鉴权；失败回 401，前端不跳转、原地提示 |
| `GET /auth/me` | 只读当前登录账号、姓名与角色，不显示密码哈希 |
| `POST /auth/change-password` | 仅修改本人；新密码 8–72 字节；成功后清除当前登录态，其他设备旧令牌后续请求返回 401 |
| `GET /devices/:id/telemetry` | `metric` 必须合法；`start/end` RFC3339；窗口 ≤ 24h；点数 ≤ 5000 |
| `GET /devices/:id/telemetry/export` | 窗口 ≤ 7 天；CSV 带 UTF-8 BOM、固定 11 列表头 |
| `GET /alarms` | 只返回 `archived = FALSE`；支持 `status/level/origin/device_id/start/end/station_code` |
| `POST /alarms/:id/ack`、`/archive`、`POST /alarm-archive` | 409 = 已被别人处置、404 = 已归档、503 = 维护窗口 |
| `GET /devices/:id/telemetry/link-status`、`GET /dashboard/telemetry-link` | 开关关闭回 503；队列数字可能显示未知 |
| `GET/POST /devices/:id/field-records`、`/alarms/:id/field-records` | 写端开关；`before_id` 分页，`request_id` 幂等 |
| `GET/POST /predictions/:id/feedback` | 状态限 `confirmed_fault/not_occurred/watching`；`confirmed_fault` 必带 `occurred_at`；`not_occurred` 窗口结束前提交 400；409 表示反馈版本或提交编号冲突 |
| `POST /agent/attachments?name=`、`DELETE /agent/attachments/:id`、`POST /agent/attachment-queries` | 5 MiB；六类文本；单次查询最多 3 个附件 |
| `POST /agent/sessions/:id/archive`、`/restore` | 幂等；归档不取消运行或调度 |
| `GET /agent/model-balance` | 仅管理员；按功能返回，未接入项显式标注 |
| `GET /agent/interpretations` | 异步任务：`task_status` 有 `pending/running/completed/degraded`，`attention=true` 只回未读且仍值得看的 |
| `POST /ws-ticket` → `GET /ws/realtime?ticket=` | ticket 48 位 hex、60 秒内一次性消费 |
| 任意分页接口 | `page_size` 上限 100，超出按 100 处理 |

## 目录

```text
├── index.html
├── vite.config.ts        # 端口 5173，代理 /api 与 /ws 到 VITE_API_TARGET（默认 8080）
├── dev/mock-server.mjs   # 假后端（与真后端同契约；不入库）
├── src/
│   ├── main.ts           # 路由 13 条 + 401 唯一出口
│   ├── App.vue           # 图标轨 + 顶栏 + 告警解读/活动告警/账号弹层
│   ├── styles/
│   │   ├── tokens.css    # 色板、文字层级、圆角、壳层尺寸
│   │   └── shell.css     # 壳层与通用类（card/btn/chip/kv/page-head…）
│   ├── lib/              # api/auth/store/format/data + 运行、产物、审批、任务、解读
│   ├── components/       # 33 个：Drawer/StatusChip/ToastHost/Icon/PowerChart/DonutGauge/RunAnswer…
│   └── views/            # 13 个页面
├── PARITY-20261029.md    # 新旧能力对照与逐轮补齐
├── API-INVENTORY-20261029.md  # 前端调用接口逐条对照（2026-10-29 基线；新增接口见上表）
└── DESIGN.md             # 视觉方向决策日志
```

## 假后端

`dev/mock-server.mjs` 按真后端路由实现，不是「只要界面能跑」的桩：

1. **设备与告警**：143 台逆变器 / 5 个场站 / 26 条告警，种子固定（`mulberry32(20261026)`），每次启动一致。
2. **异步时序**：运行、方案预演、告警解读都按真实时序推进（`accepted → progress → tool_* → artifact → completed`），
   `task_status` 有 `pending` 起点——否则界面的「生成中」等状态在本地永远验不到。
3. **写接口事务**：`POST/PUT /agent/schedules` 只登记请求并回 202，**批准时**才落任务表（对齐真后端 `on_accept`）。
4. **时间口径**：凡「按小时算日照」都用北京时间（`beijingHour()`），不依赖进程时区。
5. **侧边提问**有页面摘录时由 Mock 按合成数据模拟回答，移除引用后沿用普通模拟回答。该路径可核对页面摘录和流式展示，无法验证真实模型判断或阶段八工具权限。

`/ws/realtime` 每 5 秒推一帧遥测；`ws-ticket` 一次性消费，重连要重新取票。

## 数据与边界

- 全部为**合成数据**，不作为真实场站运维依据。
- 告警接口只返回 `device_id`，设备编码与名称由前端按台账补齐（`src/lib/data.ts` 的 `deviceIndex()`，
  逐页 100 条翻到底并缓存 60 秒）。
- 时间统一按 `Asia/Shanghai` 显示；设备详情与定期任务的时间输入按 `+08:00` 解析，不跟随浏览器时区。
- 「方案预演」只对历史采样回算阈值命中差异，**不改线上规则、不构成收益或漏报率**；「告警解读」的结论来自后端模型任务的
  `result`，不可用时退回按指标与级别的模板并明确标注。
- 已知待办：会话长内容可读性、`prediction_risk` / `platform_monitor` 两类解读尚无落点。
