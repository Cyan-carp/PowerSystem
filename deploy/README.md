# deploy：边缘服务器配置与脚本

> 用途：存放**公网入口那台边缘服务器**（R730XD，`8.138.10.222`）实际在跑的配置与脚本，从笔记中分离出来便于直接比对与下发。
> 它不是生产业务服务器：生产在 VM117（`powersystem-prod`，DL380G9）。**内网地址按 DHCP 分配、会变，本目录不抄写**，以 `../notes/06-当前系统状态/01-生产快照与发布指针.md` 为准；发布与回滚见 `stages/04-frontend/deploy/README.md`。
> 说明文档在笔记里，不在本目录：`../notes/04-系统部署发布备份与变更记录/独立云服务器部署/00-索引·独立云服务器部署.md`。

## 目录构成

| 位置 | 内容 |
| --- | --- |
| `edge-server/独立云服务器部署/config/` | 22 个文件：`frps.toml` / `frpc.toml`（内网穿透两端）、`ip-https.conf` / `ip-bootstrap.conf`（nginx）、9 个 systemd 单元（frps、frpc、cert-renew、firewall、source-refresh、source-executor、source-web，其中 cert-renew 与 source-refresh 另带 timer）与 `powersystem-edge-firewall.sh`、4 个 `source-*` 参数/示例、`sshd-powersystem-backup.conf`；`.disabled` 后缀的是已停用的域名配置 |
| `edge-server/独立云服务器部署/scripts/` | 19 个脚本：`frp_source/` 包（动态白名单的取址、比对、下发、服务端协调）、证书与主机密钥、备份空间检查、SFTP 接收端安装、来源刷新安装、双入口观察，以及 `tests/` 下 3 个测试 |
| `edge-server/独立云服务器部署/SHA256SUMS` | 上述配置与脚本的校验和，下发后用它核对是否与仓库一致 |
| `artifacts/frp-source-tests/` | FRP 动态来源维护的本地测试输出目录，兼作 `test_frp_source.py` 的隔离临时根；只保留 `自然事件验证手册.md` 与 `verify-natural-event.py` 两个持久资产，其余产物忽略 |

## 三条边界

1. **配置里不带真实秘密**：`source-refresh-*.example.json` 是示例，真实凭据只在服务器与本机受限目录，不写入本目录、不留回显。
2. **本目录是"仓库侧的对照副本"**：判断"服务器上现在跑的是什么"以服务器实际文件与 `SHA256SUMS` 为准，不以本目录推断。
3. **验证过不等于现行**：`artifacts/frp-source-tests/` 里的历史验证结论不代表当下状态；真实公网换址仍属待自然事件，口径见 `自然事件验证手册.md`。

## 相关

- 笔记索引：`../notes/04-系统部署发布备份与变更记录/独立云服务器部署/00-索引·独立云服务器部署.md`（架构、实施步骤、域名与证书、备份恢复、验收日志、运维交接、FRP 白名单七篇）
- 文件命名与归属约定：`../notes/02-工程规范边界与验收治理/项目工程规范/01-文档与目录治理/02-目录归属与文件结构规范.md`
- 项目当前状态：`../notes/00-当前系统状态.md`
