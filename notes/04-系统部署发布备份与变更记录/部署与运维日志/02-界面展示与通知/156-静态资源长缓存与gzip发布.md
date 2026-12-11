---
tags: [部署运维, 前端, 性能, 缓存]
status: 现行
scope: 部署运维
updated: 2026-12-08
---

# 156 · 静态资源长缓存与 gzip 发布

北京时间 2026-12-08 12:41:21（`2026-12-08T04:41:21Z`）`ops-static-cache-20261208-r1` 激活，父 `ops-observation-on-demand-20261208-r1`，**只换 frontend 一个容器**，20 个非目标容器身份不变。当前活动指针 = `ops-static-cache-20261208-r1`，pending=false。

## 为什么要改

用户反馈「改名之后整站切页面变卡」，实测把原因拆成三层：

| 测点 | 结果 | 含义 |
| --- | --- | --- |
| VM 内部取 `index-*.js`（110 KB） | TTFB 2 ms | 服务端不慢 |
| 公网取同一文件 | TTFB 434–519 ms，传输 60 ms | 慢在链路往返，不是带宽 |
| 6 个同类请求并发 | 全部 0.53–0.59 s | 带宽充足，无排队 |
| 静态资源响应头 | 只有 `ETag`/`Last-Modified` | 没有 `Cache-Control`，浏览器不能长期缓存 |
| nginx 压缩 | `#gzip  on;` 被注释 | 868 KB 全部裸传 |

结论：**卡在「每个请求都要走一次 430 ms 的链路往返」，且静态资源没有缓存策略**，切换每个页面都要回源。改名本身没有增加体积——主站 bundle 改前改后都是 109,979 B（「演示台」→「观测台」字节数相同），只有文件名 hash 变化，导致浏览器原有缓存作废。

## 本批改动

只改 `stages/04-frontend/deploy/nginx.conf` 一个文件（即镜像内 `/etc/nginx/conf.d/default.conf`）：

- `gzip on` + `gzip_types text/plain text/css application/javascript application/json application/xml image/svg+xml`，`gzip_proxied any`；
- `location ^~ /assets/` 加 `Cache-Control: public, max-age=31536000, immutable`；
- `location = /index.html` 与 `location = /demo/index.html` 加 `Cache-Control: no-cache`。

`immutable` 只给带内容哈希的构建产物；入口与独立静态页保持每次校验，改版后立刻可见。

## 来源与固定身份

| 项 | 值 |
| --- | --- |
| 仓库提交 | `820b6262177fdefafdcee84e1cd107f0d5dd4fcb` |
| 来源快照 | `cd7a7d00…`（父 `352b6fd1…`，703 文件，覆盖 1 个） |
| 覆盖文件 | `deploy/nginx.conf`（`4f35af31…`，2,150 B，LF） |
| manifest SHA256 | `e84cf755…` |
| 新镜像 | frontend `06fcdef2…`（父 `1a627f35…`） |
| 新容器 | frontend `023f5db5…`，healthy，重启 0，`json-file 20m×5` 保留 |
| CAP 重绑 | `capacity-fast-20261207-r2/config.json` `58f27436…`→`f729c9a2…`、`capacity-fast-resources-20261207-r1/installation.json` `fc5218cf…`→`07c7a8c1…`，仅改 `active_sha256`；两 timer active |

## 实测结果

- **VM 侧（127.0.0.1:18080）**：`/assets/*.js`、`/assets/*.css`、`/`、`/demo/` 全部 `Content-Encoding: gzip`；assets 带 `immutable`，`/` 与 `/demo/` 带 `no-cache`，四者均带 `Vary: Accept-Encoding`。
- **公网（`https://www.cyancarp.cn`）**：`/` 压缩后 1,345 B、`/demo/` 压缩后 24,948 B，均带 `Content-Encoding: gzip` 与 `Cache-Control: no-cache`；`/assets/index-BNXottxJ.js` 带 `immutable` 但**仍然 109,979 B 未压缩**。
- 页面 200、76,757 B、SHA256 `9f1d0414…` 等于镜像内文件（内容仍是父批的用户版观测台，本批未改页面）。
- 公网入口 `/`、`/demo/`、assets 均 200，TTFB 0.42–0.44 s（RTT 未变）。

**公网 gzip 只对 HTML 生效**：VM 侧四个路径都压缩了，但经云端 Nginx 后只有 HTML 保留压缩，js/css 回到原始长度。这说明压缩决策在云端：它要么不向上游传 `Accept-Encoding`，要么按自己的 `gzip_types` 重压（默认只含 `text/html`）。**本批在 VM 侧开的 gzip 对公网 js/css 无效**，要补齐须改云端 Nginx 的 `gzip_types`（加入 `text/javascript application/javascript text/css application/json`），本次没有改动云端配置。

## 顺带修好的账本故障

父批 `ops-observation-on-demand-20261208-r1` 的 manifest 把两个**每分钟刷新**的主机采样快照写进了 `private_references`：

- `/var/lib/powersystem-capacity/dashboard/disk-breakdown.json`
- `/var/lib/powersystem-capacity/dashboard/queue-snapshot.json`

正常批次是 62 条私有引用，父批是 64 条。文件内容一变哈希就变，于是 `production-stack.py` 的 `ps.active()` 直接抛 `private_configuration_changed`——**该批发布后，任何 `status`/`publish`/`rollback` 都会失败**，我的切换脚本第一次跑就是死在这一步（生产未被改动）。

本批派生时从父 manifest 复制后移除了这两条，并把过程写进新 manifest 的 `private_reference_repair`，`ps.active()` 现已恢复（实测返回本批、62 条引用）。副作用：**回退到父批仍会失败**，因为父批自己的 manifest 没有修；要回退须先修它的 `private_references` 并同步 `previous-active.json` 的摘要，或直接回退到更早的 `ops-console-rename-20261208-r1`。

## 风险与已知限制

1. **公网压缩不完整**：js/css 仍以原始体积传输，首屏 868 KB 未压缩；弱网与手机端受益有限。补齐需改云端 Nginx，属跨主机改动，未执行。
2. **RTT 没变**：430 ms 的往返是云 Nginx→FRP→VM 的物理链路决定，本批只消除了「重复往返」，没有降低单次往返。
3. **`immutable` 依赖构建哈希**：若以后有发布只换文件内容而没换文件名（例如手工覆盖镜像内文件），浏览器一年内不会更新。构建走 Vite 自动哈希，正常发布不触发。
4. **父批不可回退**：见上节。回退路径只剩 `ops-console-rename-20261208-r1`。
5. 门禁/生产测试/新备份仍未执行；登录后人工视觉走查未做；CAP 完整技术验收仍为 false。

## 证据与恢复

- `artifacts/ops-static-cache-20261208-r1/`：`remote.py`、`launch-build.py`、`build-worker.py`、`status.py`、`launch-activate.py`、`activate-worker.py`、`activation-status.py`、`verify-live.py`，回执 `launch.json`、`build-status.json`、`launch-activate.json`、`activation-status.json`、`verify-live.json`、`ledger-repair.json`。
- 服务器侧：`/opt/powersystem/runtime/ops-static-cache-20261208-r1/`（`source-builds/contexts/cd7a7d00…`、`ledger-repair.json`、`capacity-bindings-refreshed.json`）与 `runtime/production-stack/releases/ops-static-cache-20261208-r1/`。
- 回退：`rollback` 到 `ops-console-rename-20261208-r1`（跳过坏账本的父批），只退页面与 nginx 策略，api 不动。

## 后续（2026-12-08 13:03 北京时间）

用户仍反馈「打开要等、切页面顿」。带令牌逐接口实测后确认：主因不是静态资源，而是 `/reports/availability` 单次 5.5 秒（服务端 `aggregation_state=warming` 走逐台裸查）与 `deviceIndex()` 串行翻页 2×430 ms；另有本批把 `/demo/index.html` 设成 `no-cache` 引入的回归——此前该页无 `Cache-Control`，浏览器用启发式缓存，点开是瞬间出现。三处已在 [[157-首屏阻塞与设备台账并发发布]] 修正：报表不阻塞、设备台账并发、demo 页改 `max-age=30 + stale-while-revalidate`。本批的 assets 缓存与 gzip 结论不变。

## 关联

- 父批 [[155-运行观测台按需采集发布]]
- 上一批 [[154-运行观测台更名与提示精简发布]]
- 上传落点 [[2026-12-08-静态资源缓存上传定位卡]]
