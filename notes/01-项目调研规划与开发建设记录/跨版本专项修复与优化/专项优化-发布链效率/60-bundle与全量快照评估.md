---
tags: [源网智联, 工程治理, 发布, 评估]
status: 现行
scope: 跨版本
updated: 2026-12-09
---

# `git bundle` 与全量快照替代派生链评估

> 对象：现在"上一批快照 + 若干 overlay"的派生方式（卡点 2 的根因）。问题是：换成"从提交全量导出"值不值，用哪条路。
> 全文结论基于 2026-12-09 的实测数字，不用估值。

## 一、要回答什么

派生链的代价不是慢，是**说不清**：`source-manifest.json` 里写着 `revision`，但那份快照实际只对若干个 overlay 成立。R2 已经把产物路径锁住，可它锁不住"某天要改一个非产物文件、以为生效了其实没有"。真正的解法只有一条：**让快照等于提交**。可选路径有四种，比的是代价。

## 二、实测数据

| 项 | 数值 | 怎么测的 |
| --- | --- | --- |
| 派生（现状，一例） | 15 个 overlay 共 276 KB | `page-cache` 批次的 `overlays.json` + 文件字节 |
| 派生后的漂移 | `expected=808 actual=721`，其中产物路径 1 处 | R2 的 `source-tree-check.json`（2026-12-09 探针） |
| **range bundle**（`a1f0f0d0..HEAD`，9 个提交） | **230,493 B（225 KiB）** | `git bundle create x <base>..HEAD` |
| **full bundle**（`--all`） | **21,405,175 B（20.4 MiB）** | 同上，一次性引导用 |
| 五阶段全量 tar | 7,352,320 B（7.0 MiB） | `git archive <rev> -- stages/{02,04,08,09,10}` |
| 五阶段全量 gzip -9 | **1,796,387 B（1.7 MiB）** | 同上 + gzip |
| 单阶段 `04-frontend` gzip | **743,692 B（726 KiB）** | 同上，只取前端 |
| 单阶段 `02-backend` gzip | 489,208 B（478 KiB） | 同上 |
| 归档等价性 | **3/3 字节一致** | 从 bundle 克隆出 bare 仓库，`git archive` 与主仓逐文件比 sha256：`Dockerfile`、`OverviewView.vue`、本会话新增的 `guards.py` |
| 服务端前置条件 | `git 2.39.5` 在 `/usr/bin/git`；可用盘 130.3 GiB | 生产机实查 |

关键一条：**bundle 解出来的仓库，`git archive` 产出的字节与主仓完全一致**——包括本会话才新增的文件。这就是"快照等于提交"的可验证基础。

## 三、四条路的比较

| 路径 | 每批传输 | 能否消灭漂移 | 改动面 | 新增失败模式 |
| --- | --- | --- | --- | --- |
| A 现状：派生 + 硬核对 | 276 KB | **否**，只锁产物路径 | 已落地 | 非产物文件"以为生效"（已在 `informational` 里可见） |
| B range bundle | **225 KB** | **是** | 中：`export()` 支持 bare、build 阶段上传与校验、回执加 bundle 摘要 | bundle 需要 base 提交在服务端；仓库损坏要重传全量 |
| C 每批五阶段全量 | 1.7 MiB gzip | **是** | 小：去掉派生，直接导出上传 | 上传走 QGA 分片，1.7 MiB 约 8 片，慢且易卡；每批都要传 |
| D 每批单阶段全量 | 726 KiB（前端） | **是** | 中：快照从"五阶段一体"变成"按 target 拆" | `ops-agent` 需要 08/10 契约，跨阶段来源被拆散；恢复材料不再是一份 |

## 四、结论

**现在不换，但把触发条件写死。** 理由：

1. R2 已经把"会出错"的那部分（产物路径）变成了硬门禁，目前 `blocking=0`；剩下的 109 条 `informational` 全在 `deploy/`、文档与其他阶段，它们进不了前端镜像。**风险已知且可见**，不是黑箱。
2. 换 B 要动 `source-build.export()`——它属于控制器共用的构件工具，改它等于改 `prepare` 与 owner-direct 两条路径。在"当前没有真实事故"的阶段做这种改动，收益是理论上的。
3. C 和 D 都不划算：C 比 B 大 8 倍还每批都传；D 会把五阶段一体的快照拆散，而 `ops-agent` 恰恰依赖跨阶段契约。

**触发条件（任一成立就换 B）**：

- 出现一次"改了非产物路径、以为生效、实际没进快照"的真实误判（哪怕只是白排查一轮）；
- 下一次要发 **api/gateway** 批次，且改动落在 `internal/retention`、`cmd/capacity-retention`、`deploy/postgres` 这些**当前确实缺在快照里**的路径上——那时 A 的"整棵锁"会把发布卡住，正好是换 B 的时机；
- `informational` 计数连续三批不降反升。

## 五、若要做，改哪些地方

| 位置 | 改什么 | 为什么必须改 |
| --- | --- | --- |
| `source-build.export()` | bare 仓库下跳过 `git status --porcelain` 脏检查（`git rev-parse --is-bare-repository`） | `export()` 现在假定有工作区，bare 里 `git status` 直接报错 |
| `owner-direct/launch.py build` | 上传 range bundle（base 用上一批的 `revision`），并跑 `git bundle verify` | 残缺或错 base 的 bundle 必须在上传侧就拒 |
| `owner-direct/build-worker.py` | 解到 `runtime/<批次>/repo`（`--bare`），保留供下批当 base；导出仍走 `git archive` | 派生逻辑整体替换，overlay 只保留"受审例外"语义 |
| 回执 | 新增 `bundle_sha256`、`base_revision`；`source_tree` 从"比对报告"变成"相等断言" | 否则又是"标签式"的记账 |
| 恢复链 | 不变：`source-builds/contexts/<digest>` 仍是恢复材料 | 这是选 B 而不是 C/D 的主要原因之一 |

## 六、遗留风险（做之前要认）

- **range bundle 依赖 base**：服务端仓库必须含上一批的 `revision`；换机、清盘、仓库损坏就得回退到 full bundle（20.4 MiB）。
- **git 成为部署前置依赖**：现在服务端跑发布不需要 git，改成 B 之后需要，且版本要跟本地兼容（当前 2.39.5 够用）。
- **仓库生命周期未定**：`runtime/<批次>/repo` 保留几批？保留太多占盘（每批增量），太少则 base 断裂。这一条必须在下手前定数。

相关：[[00-索引·发布链效率优化]] · [[10-现状诊断与卡点]] · [[40-改造清单与优先级]]
