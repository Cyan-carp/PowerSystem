---
tags: [源网智联, 专项修复, 遥测可靠性, 容量治理, 验收交接]
status: 现行
scope: 跨版本
updated: 2026-12-12
---

# 04 · CAP容量治理验收与交接

> 本页记录 P0 验收基线与 P1/P2 实际交付边界。PG 命令见[后端 capacity-retention README](../../../../../stages/02-backend/cmd/capacity-retention/README.md)；非 PG 命令见[capacity CLI README](../../../../../stages/04-frontend/deploy/capacity/README.md)。两者均不构成生产操作授权。

## 一、范围与当前结论

P0 文档及 P1/P2 受控交付沿用既有回执。B 精确重置、固定 API/SIM、143 设备水位衔接、PG17 补缺及三套真实恢复已完成。12-07 容量快速上线见 [[148-CAP遥测重置与固定写入端上线]]。12-12 已补齐完整日生产写入观察，CAP 总体验收仍未通过，剩余 30 天分项预算、清退版本绑定恢复及有合格候选时的实际清退验证等事项。现场结果见 [[165-CAP生产持续写入与清退核验]]，当前状态见 [[00-当前系统状态]]。

| 阶段 | 当前结论 | 边界 |
| --- | --- | --- |
| P0 | 已复核只读 schema、主机路径检查与报告/计划底座 | apply 未实现；project ownership 未证 |
| P1 | OWNER、EXECUTION-CLOSE 与 LARGE-DIR-SAFETY 已交付；主控复核及本地受控验收通过 | OWNER 初交 Windows 108 项：98 通过、10 跳过；Linux 108 项：106 通过、2 跳过。EXECUTION-CLOSE dev 原版 Windows 156 项：144 通过、12 跳过；Ubuntu WSL 156 项：153 通过、3 跳过。主控后续修正 Windows 全套 157 项：145 通过、12 跳过。LARGE-DIR-SAFETY WSL 全套 172 项：169 通过、3 跳过；Windows 新增安全回归 3/3。属于不同轮次和范围，不合并。 |
| P2 | PG 实现、适配器接线及受控续跑复核通过 | WSL PG CLI 3/3、主控入口探针5/5沿用；本轮另补独立PG17.6过期清退/迟到栅栏与回滚续跑2/2。生产首次自然过期清退、压力与断电恢复未验证。 |
| P3 | 快速上线已生效，完整技术验收挂起 | 日志轮转、PG/SIM保留及统一timer启用；runtime_releases全保留，预算/全天观察/扩大测试不作上线前置 |

## 历史现场结论（2026-12-07 所有者提速后）

- active仍为`telemetry-reset-20261206-r1`，07:57现场21/21 running、带healthcheck者均healthy；全部日志20m×5，SIM内置7天保留打开。free净增20.59 GiB含同期其他变化，日志逻辑回收19.46 GiB。
- 08:00 dev一次只读回执：PG及统一资源两timer active；PG最新`no_candidate_day`、零删除，统一资源`no_op/maintenance_not_due`。首次维护曾`resource_evidence_incomplete`、无可执行候选且存在保护/缺证资源，并非已清理成功；不解除保留保护或追加验收轮次。
- 截至当日上午，三套本地备份及真实恢复均保留，尚未外传（同日补传见 [[2026-12-07-备份密文副目标补传上传定位卡]]）；旧backup生成timer仍inactive。runtime_releases全部跳过，缺有效sidecar的旧备份保护、缺应用日志根如实记录；default共享builder仅可再生缓存按7天/2GiB允许清理。未完成预算、全天观察、技术验收和下一正式发布持久化源码上传均记风险，不冒充通过。

## 历史现场结论（2026-12-06 R3）

- R3 report/plan覆盖1/7，仅保护性扫描`container_logs`；`all_resources_scanned=false`。`scan_complete=true`只表示分页结束。plan `actions=[]`，未批准、未apply；未进入扩大。
- R3仍有应用日志根缺失、4处`parent_gate_missing`及8份rollback证据保护、备份集不足真实恢复、simulator.sqlite retention index/协议锁缺失、PG清退未配置、共享builder不可验证等阻塞。64项父链检查截断，不能外推完整父链。
- 最新API `/live=200`、`/ready=503`、`restore_complete=true`、预期143/fresh0；PG CAP表/索引0、`maintenance=false`；模拟器exited，CAP timer与旧`backup.timer` inactive。未迁移025/026、建索引、替换API、清退或回收OS空间。
- 容量available `67,725,774,848` B是北京时间19:25:08的现场读数，不是清退收益。R2/R3测试结果按轮次与平台分账，见日志145；未重跑172项全套。

本批不重开 TR-S04，也不改变其历史签收身份。正式期限、预算、保留规则和验收阈值以 [[01-项目调研规划与开发建设记录/跨版本专项修复与优化/专项修复-遥测链路可靠性/01-立项与总体设计/12-20261205容量与数据保留治理方案]] 为准。

## 二、P0 已证事实与证据

开发端完成 P0 修正并停止写入。主控在 Windows 独立复跑 36 项测试，35 项通过，1 项因 Windows 普通文件 symlink 权限跳过。目录 junction 在临时目录实测通过。该跳过项不记为通过。

P0 只交付只读 schema、主机路径检查和报告/计划底座。apply 尚未实现，project ownership 尚未证明。P0 结果不代表删除器、实际释放空间、生产路径或生产配置已验收。

- [P0 回执](../../../../../artifacts/容量治理/DEV-20261205-CAP-P0回执.md)（本地 Git 忽略产物，不代表公开仓库已包含此证据）。
- [容量治理实施契约](../../../../../artifacts/容量治理/20261205-容量治理实施契约.md)（本地证据）。

## 三、待验矩阵

P1/P2 状态按实现、受控集成和现场验证分开记录。主控受控复核通过不代表生产部署或整项治理完成。不得把隔离测试推成生产、真实 TD/MQTT 或恢复供数压力通过。

| 验收域 | 当前状态 | 后续证据要求 |
| --- | --- | --- |
| 资源身份与项目归属 | P0 主机/路径检查已测；project ownership 未证 | 核对固定项目身份、资源清单、根目录与文件系统身份；不以策略自述代替证明 |
| 保留与保护资格 | P1 非 PG 保护逻辑与 P2 PG16.15 资格/保护边界已完成本地受控测试 | 生产资源身份、真实引用、备份恢复回执与生产 PG 门禁仍需现场核验 |
| 回收层次 | PG16.15 隔离清退 1,200 行；内部复用资格可得；OS 释放 0 字节 | 不把逻辑删除或 MVCC 后内部复用写成文件系统已回收 |
| 默认模式与 apply 门禁 | P0 report/plan 底座已测；PG CLI 默认 report，无 DSN 返回 disabled；apply 隔离门禁已测 | 确认不进 API 启动/默认迁移/timer；生产启用另行授权 |
| schema、身份与退出码 | P0 部分已证；PG CLI 固定 schema/身份/阻断错误及独立迁移已在测试核对 | 主控复核接口一致；失败码不含 DSN、服务端错误原文或载荷 |
| 日志、发布、缓存、备份与 generated | 本地实现及受控隔离用例已复核；新增 file_logs 私有 `/proc` 真实 CLI 4/4、定向回归 12/12；backup_sets WSL 大目录 CLI 3/3，单项删除 5 套 | 真实宿主全局 `/proc`、Docker/builder/context、生产挂载和备份恢复仍未核；fake Docker 与合成 restore 回执不证明真实恢复。精确缓存 ID 删除不支持 |
| PG 封存、引用与迟到数据 | PG16.15 隔离测试覆盖事务回滚、并发封存、未知 FK、精确旧身份和拒绝记录；真实 TD/MQTT 未测 | 本地受控结果不外推生产 PG17/TD/MQTT、ACK 集成或恢复供数压力；这些现场证据仍待验证 |
| 边界用例与运行预算 | PG16.15 已测跨 500 行批次、受保护候选跳过、锁竞争、取消续跑及身份碎片阻断；源码配置候选 16 日、单日 50,000 行、SQL 2s 和整轮 30s | 16/50,000 临界值、语句超时及整轮超时尚无独立触发实测；配置值不等于已验证边界，不外推生产负载 |
| 容量报告与物理回收 | PG CLI 报告关系字节与统计估计；PG 回执记录 OS 释放 0 字节、未运行物理重写 | 不将 pg_stat 估算当精确 COUNT；物理回收另行评估与授权 |

### 本次 P2 实现与隔离证据

主控回执报告：`025_capacity_retention.sql` 在自有库完整事务执行；`026_capacity_retention_indexes.sql` 的三个并发索引逐条独立执行，二者均未进入默认迁移。自有 PostgreSQL 16.15 隔离测试覆盖资格与保护、原子回滚/续跑、旧身份拒绝、补偿幂等、能量统计起点、并发封存栅栏及独立 CLI 进程。

- 端到端场景：1,203 条样本中清退 1,200 条，3 条受保护；历史能量统计保留。
- 独立 CLI 场景：1,003 条中清退 1,002 条，重复 apply 清退 0 条。
- 操作系统释放字节为 0；未运行物理重写或 VACUUM。
- `go test ./internal/retention ./cmd/capacity-retention ./internal/service ./internal/energy` 通过。
- `go test ./...` 被嵌套模块缓存路径阻断；`go test ./cmd/... ./internal/...` 有一个密码修改测试返回 401 而非预期 200，原因未查明。后端扩大测试不记为全绿。
- 上述原P2回执当时未验证PG17；本轮已另补隔离PG17.6两项定向缺口，生产首次自然过期清退、真实迟到TD/MQTT/ACK集成、压力与断电恢复仍待验。

逐项测试名、测试输出和完整边界见[主控 PG 回执](../../../../../artifacts/容量治理/CAP-20261206-PG回执.md)（本地忽略证据）。稳定 CLI 接口与运行限制见[PG容量保留 CLI 操作说明](../../../../../stages/02-backend/cmd/capacity-retention/README.md)。

## 四、保留与保护边界

验收必须按 12 号方案核对资格与保护条件。保留期限不能单独构成删除资格；容量压力不能放宽保护条件。

- 保护未完成数据、pending/retry、未确认 outbox、持久序号高水位、缺口证据、人工保留及未知资源。
- 保护当前发布及已验证回滚资产、运行引用、固定镜像和人工 pin。
- 备份未满足最低恢复保障或缺少与内容 hash 绑定的隔离恢复回执时，保护候选并报告。
- 保护 PG 外键引用、未完成补偿、封存统计依赖、迟到身份边界及待审状态。
- 所有阈值、期限、批量与资源规则以 12 号方案为准；本页不复制数值，避免形成第二套口径。

## 五、安全门禁与边界用例

| 边界 | 当前记录 | 最终验收要求 |
| --- | --- | --- |
| 普通文件 symlink | P0 测试因 Windows 权限跳过 | 保留为未测；不得写成通过 |
| 目录 junction | P0 临时目录实测通过 | 限于该路径逃逸场景，不外推其他平台或资源 |
| apply | P0 CLI 未实现；PG CLI 已由自有 PG16.15 独立进程隔离测试 | 保持 `enabled=false` 默认状态；生产启用须另授权并核健康、空间和维护门禁 |
| 项目资源归属 | B重置已核生产VM/PG、挂载、active与固定写入端身份，143/143健康 | 不外推其他资源门禁；正常清退仍须重新绑定新生命周期策略与独立计划 |
| P1/P2 代码与测试 | OWNER、EXECUTION-CLOSE、LARGE-DIR-SAFETY 与主控 PG 适配器已完成本地交付；主控受控集成复核通过 | 主控最终 Windows 157 项 145 通过/12 跳过；大目录返修 WSL 完整 capacity 172 项 169 通过/3 跳过，Windows 新增安全回归 3/3；WSL PG CLI 3/3，独立入口探针 5/5。真实现场与生产证据仍缺，整项治理未收尾 |
| 生产启用 | 工具包已独立部署；清退未启用 | report/plan 真实现场结果均 blocked；不从工具部署或本地/隔离结果推导生产清退已启用 |

### 当前交付与遗留边界

- OWNER 初交 Windows capacity 108 项：98 通过、10 跳过；Linux 108 项：106 通过、2 跳过。EXECUTION-CLOSE dev 原版 Windows 156 项：144 通过、12 跳过；Ubuntu WSL 156 项：153 通过、3 跳过。主控后续修正后的 Windows capacity 全套 157 项：145 通过、12 跳过。各轮测试范围不同，不合并。
- LARGE-DIR-SAFETY 主控补强后的 WSL capacity 全套 172 项：169 通过、3 跳过；Windows 新增安全回归 3/3；主控统一入口探针 5/5。未将 dev 旧平台全套结果冒充为主控新测试。
- 原两项误删反例已在主控补强后独立复测：同名目录替换与外层未批准候选两案均保留目标对象和新 payload。原初验失败 JSON 与回执保留，未覆盖。
- 大目录支持范围：release_assets 支持多轮扫描、完整计划批准、受限清退、候选目录本体身份校验、只续跑原批准树的剩余子集、跨资源检查点、spill 与受控突然退出恢复。候选树扫描受共享条数/时间预算、4096 项、深度 16、累计路径 1 MiB 限制；plan 16 MiB、journal 48 MiB、spill 8 MiB、state/cursor 4 MiB 均为硬上限。超限失败关闭；不支持分片批准或分片执行。
- 执行前重新核对当前宿主机 mountinfo 和 Docker 所有容器的挂载源。证据不完整、候选本体改变、journal 不可变执行字段变化、外层新增候选或重复资源都会阻断。
- 本轮两项隔离联测补缺（不重跑容量套件）：主控在自有 Linux user/mount/PID namespace 以真实私有 `/proc` 跑 file_logs CLI 多轮扫描、批准和 apply，新增用例 4/4 通过；logs 实现修复后既有日志定向回归 12/12 通过。关闭旧轮转文件实际删除，打开/过新/基础活动日志保留，批准后重新打开的文件被跳过。环境使用 fake Docker，不能外推宿主全局 `/proc` 权限或生产挂载。
- dev 在 WSL 自有临时目录运行 backup_sets 大目录真实 CLI 测试 3/3 通过；扫描 7 轮后批准并物理删除 5 套合格旧集合，保留最低三套、新增未批准集合、无回执集合与批准后变化对象。批准计划实值 `plan_id=0996abd7cc7d36af03b1474d0a3e0b98a9c9bf491962bd7c5855f025583dbb38`，以 `purge-final-plan.json` 为准。旧回执中的缩写 ID 不作为准确值。
- backup_sets 资源结果为 `applied`、`deleted=5`、`skipped_apply=0`。apply 顶层 `partial`/退出码 4 来自 fixture 中其他 PG 和 simulator 资源阻断，不表示备份清退失败。测试使用 fake Docker 与合成 restore JSON；不构成真实恢复验证。
- 证据：主控 `artifacts/容量治理/CAP-20261206-LOG-CLI-GAP主控验收.md` 及同名前缀目录；dev `artifacts/容量治理/DEV-20261206-CAP-BACKUP-CLI-GAP-回执.md` 及 `DEV-20261206-CAP-BACKUP-CLI-GAP-evidence/`。两项测试均只覆盖新增定向范围；未重跑容量套件。
- 生产 Docker/builder、宿主全局 `/proc` 权限、生产 `/var/backups` 与真实恢复、断电恢复、恢复供数压力、生产容量验算和 OS 空间回收仍未验证。工具已在独立目录加法部署，但七资源 no_scan、未清退；数据库内部复用与 OS 释放均未进行本批生产清退验证。
- `buildx` 不支持按缓存 ID 精确删除；container_logs 仍只报告/保护，轮转配置不会缩小历史日志。PG 逻辑清退不等于 OS 释放；隔离回执报告 OS 释放 0，未自动执行 VACUUM/REINDEX/pg_repack 或表重写。
- Windows 无 Linux cookie/getdents 能力时失败关闭；超预算失败关闭但未实现分片批准/执行。

验收依据：[LARGE-DIR-SAFETY 主控验收](../../../../../artifacts/容量治理/CAP-20261206-LARGE-DIR-SAFETY主控验收.md)、[dev 返修回执](../../../../../artifacts/容量治理/DEV-20261206-CAP-LARGE-DIR-SAFETY回执.md)、[现场核验与首次启用清单](../../../../../artifacts/容量治理/CAP-20261206-现场核验与首次启用清单.md)。统一非 PG CLI 说明见 [capacity CLI README](../../../../../stages/04-frontend/deploy/capacity/README.md)；PG CLI 见[后端 README](../../../../../stages/02-backend/cmd/capacity-retention/README.md)。

## 六、证据与下一步

- P0 证据：见本页第二节所列本地回执；其为 Git 忽略产物，不宣称公开仓库已包含。
- 正式口径：[[01-项目调研规划与开发建设记录/跨版本专项修复与优化/专项修复-遥测链路可靠性/01-立项与总体设计/12-20261205容量与数据保留治理方案]]。
- P1：OWNER、EXECUTION-CLOSE 与 LARGE-DIR-SAFETY 已交付，主控复核及本地受控验收通过。OWNER 原测、dev EXECUTION-CLOSE 原版及主控后续修正测试结果按本页第三节分别记录，不合并统计。
- P2：PG实现与适配器受控复核通过；原WSL PG CLI 3/3和入口探针5/5沿用，本轮PG17.6两项定向缺口2/2通过。生产自然过期清退、压力、断电恢复及OS空间回收仍未验证。
- 未完成项：宿主全局 `/proc` 删除验证、独占builder、三套恢复回执导入旧backup_sets门禁、新生命周期PG策略接线、生产崩溃/断电恢复、恢复供数压力及30天全资源预算；分片批准/执行未实现。file_logs关闭文件及backup_sets大目录物理CLI清退已在自有隔离环境验证，结果边界见[两项补缺主控验收](../../../../../artifacts/容量治理/CAP-20261206-GAP主控验收.md)。旧历史未测结论不覆盖本轮B重置已取得的生产身份及健康证据。
- 整项治理尚未收尾。B精确重置、025/缺失索引及固定API/SIM已完成，尚未正常清退apply、扩大或启用timer；三套本地备份真实恢复及资格总核验已通过，增长观察与30天全资源预算继续验收。已验证的备份/恢复工具修复正由dev落回本地源码（DEV-CAP-20261207-TOOLING-R1，仅工作区改动，未发布生产）。当前见 [[148-CAP遥测重置与固定写入端上线]]；日志144/145/146/147保留各自阶段事实，不能作为本轮部署基线。

## 相关笔记

- [[00-TR当前接续入口]]
- [[01-项目调研规划与开发建设记录/跨版本专项修复与优化/专项修复-遥测链路可靠性/00-索引·遥测链路可靠性修复]]
