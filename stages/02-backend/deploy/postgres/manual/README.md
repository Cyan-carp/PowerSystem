# 人工执行脚本（不进 `store.Migrate`）

本目录的 SQL **不在** `store.MigrationPaths` 里，API 启动时不会执行，必须人工按整段字符串交给 PostgreSQL（例如 `psql -f`，或驱动层一次 `Exec` 全文）。

## 为什么单独放

`store.Migrate` 的实现是 `strings.Split(content, ";")` 后逐条 `Exec`，它不认识：

- 注释里的分号（后面半句会变成一条残语句，2026-10-21 因此启动失败过）；
- `$$` 包起来的函数体（会被切碎）；
- 字符串字面量里的分号。

所以凡是含 `$$` 或注释带分号的脚本，**一旦放进 `MigrationPaths` 就会让 API 起不来**。把这类脚本放子目录，让"顶层 .sql = 启动迁移、子目录 = 人工脚本"成为结构约定：

- 顶层 `deploy/postgres/*.sql`：可能被 `store.Migrate` 执行，必须能被裸切分；
- 本目录：允许 `$$`，允许注释带分号，由人执行。

控制器的 `preflight.migration_entry` 只核对顶层文件（`migration_bundle` 跳过含 `/` 的成员），因此本目录不会触发 `migration_split` 拒绝；但如果哪天要把这些脚本改成自动迁移，必须先按上面的三条约束重写，否则前端之外的 API 发布会停在 `preflight:migration_split`。

## 现有文件

| 文件 | 状态 | 说明 |
| --- | --- | --- |
| `025_capacity_retention.sql` | 已在自有机群人工库执行；**未登记** | 触发器与函数体使用 `$$`，结构调整后无法裸切分 |
| `026_capacity_retention_indexes.sql` | 已人工逐条执行；**未登记** | 三个并发索引，刻意不放进启动事务 |

两份的验收与执行证据见 [04-CAP 容量治理验收与交接](../../../../../notes/01-项目调研规划与开发建设记录/跨版本专项修复与优化/专项修复-遥测链路可靠性/03-跨对话交接/04-CAP容量治理验收与交接.md)；容量治理现状见 [00 当前系统状态](../../../../../notes/00-当前系统状态.md) 与 [148 CAP 遥测重置与固定写入端上线](../../../../../notes/04-系统部署发布备份与变更记录/部署与运维日志/04-数据供应与功能批次/148-CAP遥测重置与固定写入端上线.md)。

## 2026-12-09 调整说明

此前两份文件与启动迁移混放在 `deploy/postgres/` 顶层。`preflight.migration_entry` 会扫描镜像里该目录的**全部** `.sql` 并要求都能裸切分，于是 025 的 `$$` 让 `test_production_stack_preflight` 长期红，也意味着任何走 `prepare` 的 API 发布都会被 `preflight:migration_split` 拒绝。移入本目录后两处都恢复正常；`internal/retention/retention_test.go` 里的两处路径同步改为 `manual/`。
