# 容量治理 CLI 操作说明

## 当前状态

R2、R3 容量工具包已于 2026-12-06 分别部署到独立目录 `/opt/powersystem/runtime/capacity-20261206-r2` 与 `/opt/powersystem/runtime/capacity-20261206-r3`，两包均23/23文件实哈、大小和权限核验一致。最新R3真实report/plan为exit2、`status=blocked`、coverage=1/7、`all_resources_scanned=false`、`actions=[]`；仅保护性扫描`container_logs`，计划未批准、未调用apply。生产清退仍关闭。工具部署和适配验收不代表生产清退资格或整项治理完成。本文说明CLI行为，不构成执行授权。

## 命令入口

从仓库根目录调用：

```powershell
python -B stages/04-frontend/deploy/capacity/maintenance.py report --policy <绝对策略路径>
python -B stages/04-frontend/deploy/capacity/maintenance.py plan --policy <绝对策略路径> --state-dir <独立状态目录>
python -B stages/04-frontend/deploy/capacity/maintenance.py apply --policy <绝对策略路径> --state-dir <独立状态目录> --plan-file <已批准计划文件> --confirm-plan <完整plan_id>
python -B stages/04-frontend/deploy/capacity/maintenance.py schedule --policy <绝对策略路径> --state-dir <独立状态目录>
```

`report` 和 `plan` 不执行清退。它们仍可能读取主机、Docker 或已配置的 PG 证据；显式 `--state-dir` 时会更新状态、审计和扫描检查点。不要把“非清退”理解为“完全不接触外部状态”。

`apply` 必须同时提供独立状态目录、计划文件和完整 `plan_id`。确认值绑定批准清单与有效期；计划过期、身份/策略/根目录变化、manifest 或执行字段变化时会拒绝执行。计划未完成多轮扫描时不能批准执行。

`schedule` 是本地调度入口，不会因样例 service 存在而自动启用。PG、simulator、builder 的自动执行各有独立门禁；策略默认关闭自动执行。不得安装或启用 service/timer，除非另有明确授权。

可选开关只扩大对应资源类型的执行许可，不替代策略、身份、候选、引用和当前挂载复核：

- `--allow-simulator-apply`：允许模拟器台账清退；活动租约仍会阻断。
- `--allow-builder-prune`：允许专属 builder 范围清退；不支持精确缓存 ID 删除。

CLI 使用严格 `schema_version=1` 策略。未知字段、单位、资源身份或路径会被拒绝。状态目录须独立于容量根及所有资源根，不能放在文件系统根目录或被观察资源内。

## 大目录扫描、批准与续跑

大目录扫描按有限页推进。每次 `plan` 使用持久化 cursor、身份、scan round 和 spill 检查点继续扫描。检查点中的扫描未完成时，计划标记 `scan_complete=false`，不能 apply。`scan_complete=true`只表示本次可执行分页结束；只有`all_resources_scanned=true`且覆盖信息证明全部资源均已扫描，才能称全资源覆盖。部分资源可扫描时必须记录覆盖数和未扫描资源。

批准清单绑定资源根、候选对象身份、执行字段、策略、主机身份、预算和有效期。apply 从批准清单恢复候选，不从调用方额外传入的资源列表扩展范围。当前宿主机挂载和 Docker 所有容器挂载源会在执行前重新检查；证据不完整或目标变更时失败关闭。

部分清退或进程异常退出后，journal 保留已完成进度。续跑只处理原批准候选的剩余子集；新增对象、同路径替换对象、改变执行字段或扩展候选都会阻断。不要删除或手工改写 state、journal、spill 或批准计划来恢复执行。计划过期、内容改变或身份不符时，重新扫描并取得新的批准。

当前有界限制：计划文件最多 16 MiB，journal 最多 48 MiB，spill 最多 8 MiB，state/cursor 最多 4 MiB；候选树最多 4096 项、深度 16、累计路径字节 1 MiB。超出限制时失败关闭，尚不支持分片批准或分片执行。树身份校验不承诺抵御可同时修改可信策略、状态和计划的全权限攻击者。

## 资源与平台支持范围

| 资源 | 当前本地/隔离验证范围 | 尚未验证或不支持 |
| --- | --- | --- |
| `release_assets` | WSL 自有临时目录验证跨轮扫描、完整批准、实际清退、目录替换/新增候选阻断、部分删除续跑和当前挂载复核；定向验证 canonical digest 与 `acceptance-pointer`/`gate_file` 协议，坏摘要、错误 release、缺 gate 失败关闭 | R3 修复active摘要/gate协议误判；生产父链仍有门禁异常，rollback证据受保护。真实Docker、生产release/gate和生产文件系统未整体验收 |
| `file_logs` | WSL 私有 `/proc` 真实 CLI 关闭文件清退新增4/4、实现修复后日志定向回归12/12；权限不完整时按保护处理 | 宿主全局 `/proc` 权限和生产挂载未核；Windows 无所需 cookie 时失败关闭 |
| `backup_sets` | WSL 大目录 CLI 隔离联测3/3，跨7轮完整扫描批准后实际删除5套及sidecar，保留最低三套、新增/变化/无回执对象 | 使用合成恢复回执和fake Docker；生产备份与真实恢复未核 |
| `simulator_generated` | 自有临时 SQLite、跨进程 plan/apply、候选重选、outbox/seq/lease 保护；可选 `simulator.ledger_filename` 只接受合法单文件名，默认 `outbox.sqlite` | R3策略显式绑定`simulator.sqlite`并正确定位生产台账；报告因retention index缺失/不兼容失败关闭，协议锁标记缺失。未创建索引/锁/租约，未清退；不启动或恢复模拟器 |
| `build_cache` | 假 Docker 和专属 builder 范围复核 | 不支持精确缓存 ID 删除；真实 daemon、builder/context/endpoint 未验证 |
| `pg_inbox` | 适配器协议、批准子计划复用、PG16.15 独立隔离验证及受控续跑 | 大目录返修未新增真实 PG 联测；生产 PG17 与门禁未验证 |
| `container_logs` | 只报告并保护，依赖轮转配置 | 不自动清退；配置不会缩小历史日志文件 |

目录候选身份变化、未批准外层候选、新增内容、跨资源挂载引用、journal 执行字段变化和自有子进程中断均有测试覆盖。目录本体身份先于树内容核对；同一内容复制到替换目录不能继承旧批准。

## 验收证据与生产边界

主控证据：`artifacts/容量治理/CAP-20261206-LOG-CLI-GAP主控验收.md`。两项新增隔离联测补足此前未联测边界：

- file_logs：在自有 Linux user/mount/PID namespace 中使用真实私有 `/proc`，通过真实 CLI 多轮 plan/apply 验证关闭旧轮转文件删除，打开、过新和基础活动日志保留，以及批准后重新打开的文件被跳过。新增用例 4/4 通过；实现修复后的既有日志定向回归 12/12 通过。Docker 证据为 fake；该 namespace 不证明宿主全局 `/proc` 权限或生产挂载。
- backup_sets：WSL 自有临时目录中的真实 CLI 跨 7 轮扫描，完整计划批准后实际删除 5 套合格旧备份，并保留最低 3 套、新增未批准集合、无恢复回执集合及变化对象。定向测试 3/3 通过。批准计划 `plan_id` 为 `0996abd7cc7d36af03b1474d0a3e0b98a9c9bf491962bd7c5855f025583dbb38`。
- 备份 fixture 中 restore 回执为合成 JSON，Docker 为 fake；这只验证候选判定和物理删除路径，不证明真实备份可恢复。apply 顶层 `partial`、退出码 4 来自 fixture 内其他 PG/simulator 资源阻断；`backup_sets` 资源自身 `applied`，`deleted=5`，`skipped_apply=0`。

这些隔离补测不改变尚未验证的边界：宿主全局 `/proc` 权限、真实 Docker/builder、生产挂载和备份恢复、生产 PG17、Windows 无 cookie 路径、断电恢复、恢复供数压力、生产容量验算及生产空间回收仍未验证。2026-12-06 工具包已部署到独立目录，但 report/plan 因全局身份及 Docker context 阻塞；七类资源未扫描、未执行清退，整项容量治理未收尾。首次现场操作仍须满足 [现场核验与首次启用清单](../../../../artifacts/容量治理/CAP-20261206-现场核验与首次启用清单.md) 并取得本次操作授权。

正式状态见 [CAP 容量治理验收与交接](../../../../notes/01-项目调研规划与开发建设记录/跨版本专项修复与优化/专项修复-遥测链路可靠性/03-跨对话交接/04-CAP容量治理验收与交接.md)；首次现场核验及启用条件见上方现场清单。PG CLI 参数、迁移和数据库语义以 [后端 capacity-retention README](../../../02-backend/cmd/capacity-retention/README.md) 为准。
