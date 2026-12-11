# PG容量保留 CLI

本页是 `capacity-retention` 的唯一操作说明。该命令单独构建，不由 API 启动、默认迁移或 timer 调用。文档和隔离测试不授权生产迁移、清退、维护或启用。

## 作用与范围

CLI 对 `telemetry_inbox` 做只读索引准备检查、只读报告、候选计划和经门禁的分批清退。它不安装迁移、不创建索引、不启动 API/MQTT/模拟器，也不执行 `VACUUM`、`VACUUM FULL`、`REINDEX`、`pg_repack` 或表重写。

CLI 默认模式是 `report`。数据库连接字符串只从指定环境变量读取，不能放入参数或输出。未设置 `CAPACITY_DATABASE_URL` 时返回 `status=disabled`，不连接数据库。

## 构建

在 `stages/02-backend/` 执行：

```sh
go build -o ./bin/capacity-retention ./cmd/capacity-retention
```

定向测试：

```sh
go test ./internal/retention ./cmd/capacity-retention ./internal/service ./internal/energy
```

测试全部通过只代表本命令列出的包通过，不代表后端全量测试、生产环境或整条遥测链路通过。

## 数据库准备

迁移须由获授权的操作人单独执行。必须先核对目标数据库身份、备份与维护条件；不要在本批开发工作中连接生产、home-dev 或其他既有资源。

1. 先运行只读 `capacity-retention --mode index-plan`，核对 `index_preparation.identity`、`reused`、`missing`，评估缺失索引的空间、WAL、锁等待与恢复条件。该模式可在025之前运行，不依赖CAP控制表、不创建状态目录或租约、不执行输出的DDL。结构兼容的既有索引可复用，不要求固定名称；不能直接按缺失的固定名称判断必须重建。
2. 只在独立事务中完整执行 `deploy/postgres/025_capacity_retention.sql`。它创建控制、封存、精确身份范围、拒绝计数、精简补偿历史和写入栅栏。控制项 `enabled` 默认是 `false`。
3. `025` 不在 `store.MigrationPaths`。不能调用 API 默认启动迁移，也不能用 `store.Migrate`；该入口按分号切分 SQL，不能保持此文件的完整事务语义。
4. 在025完成并满足写入前提后，仅单独执行已审核的 `missing[].create_sql`，随后重新运行 `index-plan`。`026_capacity_retention_indexes.sql` 保留为没有兼容既有索引的新库模板；已有兼容索引时不要整文件盲跑，以免重复建立大索引。每条 `CREATE INDEX CONCURRENTLY` 必须独立自动提交，不能包在显式事务中，也不能交给 `store.Migrate`。
5. `index_preparation.ready=true` 仅表示三个索引角色已满足，不代表迁移、写栅栏、健康、空间或清退门禁已通过。同名不兼容或无效对象导致 `retention_index_name_conflict`，不输出替换/删除命令。若迁移或索引构建失败，停止后续apply；由数据库负责人检查事务结果、索引有效性及身份，不自动重跑或清理失败索引。

隔离验证曾在自有 PostgreSQL 16.15 环境中执行 025 完整事务，再逐条执行 026。生产 PostgreSQL 17 尚未验证。

## 命令模式

可执行文件接受 `--mode index-plan|report|plan|apply`。`index-plan` 在只读事务中检查目录，不读取payload；`--state-dir` 仅用于plan/apply。其余参数如下：

| 参数 | 默认值 | 用途 |
| --- | --- | --- |
| `--dsn-env` | `CAPACITY_DATABASE_URL` | 指定保存连接字符串的环境变量名，不是连接字符串本身 |
| `--state-dir` | 无 | 独立计划、结果与租约目录；plan/apply 必填 |
| `--confirm-plan` | 无 | apply 所确认的 64 字符计划 ID |
| `--success-days` | `30` | 成功明细最短保留天数，允许范围 30–3650 天 |
| `--quarantined-days` | `90` | 合格隔离终态最短保留天数，允许范围 90–3650 天 |

保留天数不能低于 30/90 天。未知参数、模式、策略和不合法值均失败闭合。

### report

无 DSN 时命令不连接数据库，返回禁用状态。配置 DSN 后，`report` 执行只读查询；它不要求清退开关、实时健康或空间门禁已开放，但仍要求数据库身份、025/026、全部写入栅栏和维护状态符合前置检查。报告使用 `pg_stat_user_tables` 估算行数，不做全表 `COUNT`。

```sh
./bin/capacity-retention --mode report
```

输出包含 `schema_version`、`resource_id=pg_inbox`、状态、估算行数、关系字节、释放量与阻断原因。报告失败时查看固定 `blocked_reasons` 代码；程序不输出 DSN、服务端错误原文或业务载荷。

### plan

plan 需要已配置 DSN 和独立 `--state-dir`。命令只写本地计划与短期租约，不删除数据库行。计划绑定数据库名称、地址、端口、schema、数据库 OID、保留策略、设备日和源行数；有效期为 10 分钟。计划不是可重复使用的删除授权。

```sh
./bin/capacity-retention --mode plan --state-dir <私有状态目录>
```

一个计划最多选择一个设备的一个北京时间自然日。每次候选选择最多探查 16 个设备日；单日源记录最多 50,000 条；每批最多 500 行；每轮最多 30 秒。超过预算或无法证明资格时阻断，不放宽保护条件。

### apply

apply 需要同一私有状态目录中的有效 `plan.json`、对应确认 ID、数据库连接及所有前置门禁。数据库在**每批事务**重新核验身份、计划、保留资格、引用、栅栏和预算。

```sh
./bin/capacity-retention --mode apply --state-dir <私有状态目录> --confirm-plan <plan_id>
```

apply 还要求：

- 控制记录的数据库名称、地址、端口、schema 与当前连接完全一致。
- `capacity_retention_control.enabled=true`。
- 实时健康时间不早于 2 分钟，且不晚于当前时间 5 秒。
- 最近空间观测不低于控制表中的最低可用空间；默认最低值为 25 GiB。
- 业务维护状态关闭，数据库隔离级别为 `READ COMMITTED`。
- 三个并发索引、四个写入栅栏均已有效安装；未知外键阻断清退。

此 CLI 不启用控制记录，也不采集或刷新实时健康、空间观测。没有经授权的外部观测与启用流程时，apply 必须保持阻断。不得用手工设置字段代替真实证据。

## 状态文件、租约与续跑

状态目录必须独立于源码、数据库数据目录和其他业务资源，并使用无符号链接的私有路径。CLI 创建目录时使用权限 `0700`，计划和结果文件使用 `0600`。实现只检查状态目录最终路径，不验证每一级父目录；操作人必须确保整个路径链可信。

CLI 以独占创建 `retention.lock` 防止并发执行，并在正常退出时移除租约。进程异常结束可能留下租约文件。残留租约会阻断后续计划或 apply；先确认原进程已退出、计划和状态归属无误，再按独立授权处置，不要自动删除。

计划超过 10 分钟会失效。apply 若返回 `budget_exhausted`，检查结果和封存游标，再重新生成计划；已有封存日会以 `resume=true` 续跑。新的计划 ID 仍须单独确认。不得复用过期计划或把零删除结果解释为整轮完成。

退出码为 0 不等于所有候选已清退。逐项检查 JSON `status`、`counts`、`blocked_reasons` 和 `audit_id`。特别是 `budget_exhausted` 可能以退出码 0 返回；阻断和参数错误通常返回非零。结果文件写入失败同样视为失败。

## 资格、保护和审计

成功明细至少保留 30 天；隔离行至少保留 90 天，并须显式标记为合格终态。样本时间、接收时间和处理时间均须越过对应截止点。以下数据或状态不清退：

- pending、retry、未知终态、未确认 TD 的成功行、`owner_abandoned`、人工 hold。
- 有能量脏日、能量汇总非 verified、可用率缺少 24 个完整且同 generation 小时数据的设备日。
- 快照、告警进度、未知外键、未确认引用和任何未通过身份/维护/空间门禁的数据。
- 北京时间日边界所需的 ±15 秒邻点，以及最后一个必要前驱样本。

封存记录保留能量与 24 小时可用率统计快照、规则版本、质量摘要和批次进度。清退审计不保存原始 payload；补偿历史保留请求身份、actor、reason、outcome 和必要状态。已删除序号按精确连续范围记录，不合并孔洞；每 run/device/day 最多 256 段，每设备日最多 1,024 段。碎片超过上限或源日超过 50,000 行时阻断整日。

重复补偿请求通过精简历史记录保持幂等。封存后迟到或命中旧序号的数据先持久记录拒绝，再按既有接收顺序确认；审计写入失败不能确认消息。此逻辑尚未验证真实 MQTT/ACK 链路。

## 回收量的解释

报告区分清退行数、内部可复用空间和操作系统释放字节。PG `DELETE` 只产生逻辑清退；MVCC 清理后空间可能供数据库内部复用，不代表数据库文件缩小或操作系统可用空间增加。

本批隔离验证中，操作系统释放字节为 **0**。没有执行主动 `VACUUM`、`VACUUM FULL`、`REINDEX`、`pg_repack` 或物理重写。首批历史大表物理回收需另行评估和授权。

## 验证事实与限制

主控回执记录：自有 PostgreSQL 16.15 隔离库的端到端、资格/保护、事务回滚与续跑、身份/锁预算、历史能量汇总、并发封存栅栏及真实 CLI 独立进程测试通过。CLI 所列四个包的定向 Go 测试通过。

以下事项尚未验证或未通过：

- 生产 PostgreSQL 17、真实 TDengine、真实 MQTT/ACK、恢复供数压力和生产磁盘增长。
- 后端扩大测试未全绿：`TestAccountSettingsPasswordChangeInvalidatesSessions` 预期 200、实际 401，原因尚未查明；`go test ./...` 另受工作区嵌套模块缓存路径阻断。
- P1 非 PG 容量模块及 P2 PG 模块已完成本地实现和受控隔离复核；这些结果不代表生产验证，也不代表 CAP 整体验收。
- R2、R3 容量工具包分别部署到独立生产目录；每包23/23文件实哈一致。工具部署不代表PG迁移或清退已启用。
- R3 只读 TCP 核验为 `127.0.0.1:5432`、数据库 `powersystem`、OID `16384`、schema `public`；CAP表与索引计数为0，`maintenance=false`。025/026未执行，未建索引、未部署API兼容增量，首次apply未执行。
- R3真实report/plan为blocked，覆盖1/7，`actions=[]`，未批准、未apply；生产API仍`/ready=503`，不能据此宣称供数健康。CAP timer与旧`backup.timer`均inactive。
- R2/R3分别的生产现场、资源阻塞及证据见[145-CAP-R2-R3工具修复部署与生产门禁阻塞](../../../../notes/04-系统部署发布备份与变更记录/部署与运维日志/05-发布工具链与文档治理/01-发布机制与门禁/145-CAP-R2-R3工具修复部署与生产门禁阻塞.md)。

详细测试证据见本地忽略文件 `artifacts/容量治理/CAP-20261206-PG回执.md`。
