# 所有者直接接受发布入口

当前开发阶段默认按[上传规范「开发阶段执行优先级」](../../../../notes/02-工程规范边界与验收治理/项目工程规范/04-生产发布与恢复/01-上传服务器与分级发布规范.md)直接接受发布：不建发布备份、不跑技术门禁与发布前后测试。本目录是该路径的固定入口，每批只需写一份批次 spec，不再逐批重写上传、构建与事务脚本。

本目录**不替代控制器**：`production-stack.py` 仍负责 active/pending 账本、`immutable()` 校验与回退；这里只把"派生构建 → 冻结候选 → 替换 → 核对 → 切换指针 → 重绑 capacity"这段事务固化下来。控制器自身哈希不变，因此已有 `frontend-fast` / `standard-fast` 构件小包不受影响。

## 用法

默认一条命令：

```bash
python stages/04-frontend/deploy/owner-direct/release.py up \
    --name drawer-scope-20261210-r1 \
    --note "Drawer isolation for cached pages"
```

它把手工那一段全部做完，且**不跳过任何门禁**：读服务端 active 作父版、`git rev-parse HEAD` 作 revision、`git diff <父 revision>..HEAD` 限定在目标阶段目录内得出 overlays、继承父批的 `source_tree.accepted_drift` 与 capacity 字段，写出 `artifacts/<批次>/batch.json`，再跑 build → 等 → activate → 等 → 回拉 `source-tree-check.json` 与 `overlays.json`，最后打印构建/切换耗时、镜像、门禁结果与回退条数。

收尾还会读一次公网：`/version.json` 的 revision 是否等于本批、入口 HTML 与入口 JS 直接 import 的分块是否都 200（`（入口可达）` 标明这只是那一条链上的分块，不是镜像内全部资产）。它只报告不阻断——主机侧门禁已经过了，这里的差异属于缓存或 DNS。

- `--dry-run` 只生成 spec 并打印清单，不连服务器。
- 目标阶段里有**未提交**改动时直接停下（`working_tree_dirty`）：overlays 来自已提交历史，这些改动不会进产物，发布看着成功、实际发的是旧字节。确认要发旧版本才加 `--allow-dirty`。
- 失败后修好重跑同一条命令即可：已 `built` 或已 `accepted` 的阶段自动跳过。
- 推断不出的批次（跨两个阶段、或需要改 timers/容量绑定）会直接报 `targets_ambiguous` 停下，此时照 `spec.example.json` 手写 batch.json，原有分步命令照旧可用。

分步用于排障，或需要在两步之间人工确认时：

```bash
python stages/04-frontend/deploy/owner-direct/launch.py build    artifacts/<批次>/batch.json
python stages/04-frontend/deploy/owner-direct/poll.py   build    artifacts/<批次>/batch.json
python stages/04-frontend/deploy/owner-direct/launch.py activate artifacts/<批次>/batch.json
python stages/04-frontend/deploy/owner-direct/poll.py   activate artifacts/<批次>/batch.json
```

`launch.py` 把 spec、`host-identity.json` 与对应 worker 上传到 `/opt/powersystem/runtime/<release>/` 并后台启动；`poll.py` 轮询到终态后把状态文件写回 spec 同目录，作为当批回执。`build` 会创建该目录，`activate` 要求它已存在。

## spec 字段

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `release` / `parent` | 是 | 本批与直接父版本名；`build` 会核对生产 active 等于 `parent` 且无 pending |
| `parent_source` | 是 | 父批 `source-builds/contexts/<sha>` 绝对路径，派生与构建的基线 |
| `revision` / `note` | 是 | 记入 `source-manifest.json` 的特性提交与说明 |
| `overlays` | 是 | 相对仓库根的受审文件清单；上传前检查不得含 `\r` |
| `targets` | 是 | 本批替换的服务，如 `["frontend"]` |
| `tags` | 是 | 服务到镜像标签的映射 |
| `owner_request` | 是 | `request` 与 `reason`，写入候选的 `owner-request.json` |
| `new_file_mode` | 否 | overlay 新增文件的权限，默认 `0o664`（十进制 420） |
| `capacity_inheritance` | 否 | 记入 manifest 的日志与策略继承说明 |
| `timers` | 否 | 替换期间需停启的 systemd timer；留空则完全不碰 systemctl |
| `capacity_configs` | 否 | 需重绑 `active_sha256` 的 capacity 配置；留空则不重绑 |
| `source_tree` | 否 | 来源比对的覆盖范围与例外，见下节；留空则按 `targets` 自动取 |
| `allow_asset_shrink` | 否 | 允许候选少带逻辑分块（默认拒绝），属显式逃生通道，会写进回执 |

`timers` 与 `capacity_configs` 都为空时，事务只做构建、冻结、替换与指针切换，适合纯前端批次。

## 来源核对与产物分块门禁

两处硬检查，都**在动生产之前**失败：

- **来源清单**（build 阶段）：`launch.py build` 从 `git ls-tree` + `git archive` 生成本次 `revision` 的五阶段文件清单（`expected-tree.json`，sha256 口径），随批次上传；`build-worker.py` 派生完立刻与快照 `source-manifest.json` 逐文件比对。只有**能进产物的路径**算硬门禁（`guards.DEFAULT_MUST_MATCH`；非前端服务按 `targets` 整棵取），其余差异只记录在 `source-tree-check.json` 的 `informational` 里，不拦截。
  - 三种差异：`missing`（清单有、快照无）、`extra`（快照有、清单无）、`changed`。
  - 命中即停在构建前，报 `source_tree_drift: <kind>:<path>`，**一个镜像都不会建**。
  - 例外必须逐批写在 spec 的 `source_tree.accepted_drift`，每条带理由；写死的默认豁免不提供。例外失效（差异消失）会在回执里报 `stale_acceptance`，提醒删掉。
- **产物分块**（activate 阶段）：复用控制器的 `missing_chunks()`，比对候选镜像与当前运行镜像的逻辑分块名（剥掉内容哈希）。候选缺少任何一个启动镜像已有的分块即拒绝，报 `frontend_assets_missing:<块名>`，与 `prepare` 同形；结果写入回执 `asset_gate`。
- `activate` 另外要求 `build-status.json` 带 `source_tree.ok === true`。**没有来源证据的批次不许切指针**，报 `source_tree_unverified`。

### 已知来源例外：`LoginView.vue`

当前快照与 HEAD 在这一个文件上不同，且它落在产物路径内。原因是历史选择不同，不是漂移事故：

- 快照版（自 142 批）把演示账号口令内联为常量 `DEMO_ACCOUNT`，登录页打开即带好账号密码。
- HEAD 版改成 `import.meta.env.VITE_DEMO_PASSWORD` 构建期注入；注入源 `.env.local` 被 git 忽略、也不进快照，**按 HEAD 构建而不注入会得到空密码**。

因此本批之后的**每一批前端发布都必须显式声明**这一条，否则会被 `source_tree_drift` 拒绝：

```json
"source_tree": {
  "accepted_drift": {
    "stages/04-frontend/src/views/LoginView.vue": "快照沿用 142 批的内联演示口令；HEAD 改为 VITE_DEMO_PASSWORD 构建期注入，注入源 .env.local 不入快照"
  }
}
```

消除条件（两者之一，都需单独一批）：给 `Dockerfile` 加 `ARG`/`ENV VITE_DEMO_PASSWORD` 让构建能注入；或者取消演示预填，直接采用 HEAD 版。

## 中转脚本 REV 检查

前端镜像更新后，`/version.json` 的 `revision` 会变化。桌面「断网自动中转」的 `switch.py` 从同目录导入 `watch.py`，只有 `watch.py` 的 `REV` 等于生产 `revision` 才建立备用隧道。`release.py up` 在 `frontend` 批次的 build 之前检查两处副本（仓库副本与本机实装 `watch.py`，存在时才查）；不一致直接报 `relay_rev_stale` 停止，不会开始 build 或切换。先只改 `REV` 行并核对两份 SHA-256，再重跑同一命令。本机桌面中转脚本目录被 Git 忽略，不随批次上传。

## 保留的校验

参数化没有放宽任何原有检查：主机身份（hostname、`machine-id` 哈希、runtime 设备号）在 worker 启动时断言；`build` 核对 active 指针、无 pending、无在途构建；`activate` 持部署锁与备份锁，核对父版 manifest、基线镜像、构建回执、capacity 绑定新鲜度、timer 状态、冻结编排与展开结果一致、运行时配置不变量、未变更服务未动、指针未移动，然后才写 `owner-acceptance-without-gates.json` 并切换 active。回执如实登记 `gate_executed: false`、`tests_executed: false`、`new_backup_created: false`、`functional_acceptance: false`，不伪装技术通过。

`host-identity.json` 集中存放当前生产机身份，换机只改这一处。

## 批次目录不是模板库

`artifacts/<批次>/` 里历史留下的 `build-worker.py`、`activate-worker.py`、`launch-*.py` 是**当时的现场**，不是可复制的模板。2026-12-09 的页面缓存批次就是先照 12-08 的副本写了四个临时脚本、做到一半才发现本目录早已存在，最后只有切换那一步用上了入口。要发起新批次，只写一份 `batch.json`。
