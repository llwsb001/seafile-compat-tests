# SQLite v10 验收记录

本次使用已经合并到 `master` 的服务端提交 `e5f6c6dfc26a6f37606b24b132521504176816a3`。验收脚本提交为 `9ebbfdc06576db6444ab97ee24f919661aef71fd`。C 基线 `fa46d4c43a9a23ff2f70acf92c14e6cb28955664` 及 Seahub、桌面 daemon、SeafDAV 均使用已有锁定版本。 [原生双架构工作流](https://github.com/llwsb001/seafile-compat-tests/actions/runs/45772749090)

## 逐项验收

| 任务 | 定向结果 |
| --- | --- |
| 21 客户端加密材料建库 | 锁定 Seahub 创建 v2–v4，覆盖 magic、PBKDF2、Argon2id。C → Go 与 Go → C 的解密结果一致，重复 ID、坏字段和提交失败不会留下可见的半创建库。 [服务端 #106](https://github.com/llwsb001/seafile-server/pull/106) |
| 22 改密 | 锁定旧客户端继续写入、新客户端重克隆、并发 Web 上传、失败回滚、重启和 C 接管均通过。Go 以服务端当前凭据处理旧客户端的同步提交。 [服务端 #109](https://github.com/llwsb001/seafile-server/pull/109) |
| 23 摘要算法迁移 | v2–v4 共 12 个算法与参数组合通过。覆盖参数缺失与空串、令牌撤销、故障回滚、锁定客户端重新克隆并写入、重启和 C 接管。 [服务端 #110](https://github.com/llwsb001/seafile-server/pull/110) |
| 24 单文件暂存导入 | 锁定 Seahub converter 的多块文件、WebSocket 通知、虚拟库投影、权限拒绝、回滚和 C 接管通过。 [服务端 #107](https://github.com/llwsb001/seafile-server/pull/107) |
| 25 批量暂存导入 | 同名、覆盖、无效源不发布、失败后重试、SQLite 回滚及 C 接管通过。最终合并版本补验了超配额时缩小旧文件，以及新增用量被拒绝时 head 保持原样。 [服务端 #108](https://github.com/llwsb001/seafile-server/pull/108) |

## 组合验收

原生 arm64 本地回归 v1–v6 通过。v1 的 41 个 Searpc 场景和加密读取通过，归档摘要、对象和明文摘要已核对。原生 amd64 CI 用同一服务端 SHA 构建并通过 v7 和 v8。v7 共 25 组、473 个 C/Go 步骤通过，v8 的生命周期、维护、控制器与回退入口通过。

v10 包含 C/C 28 项和 C/Go 28 项规范化观察，结果一致。Go 另外通过暂存请求拦截、配额覆盖和旧客户端同步保护。v9 验证同数据 C → Go → C、快照恢复、启停失败重试、离线维护、Web、双客户端和 WebDAV。各次回放日志记录了实际服务进程路径。

### 持续负载

各行均使用相应架构的同一校验归档跑 v9、v10 和 Go 持续负载。三轮均包含重启回读。

| 环境 | 发行归档 SHA-256 | 三轮时长（秒） | 循环数 | SQLite busy 样本最大率 | 采样队列最大深度 |
| --- | --- | --- | --- | --- | --- |
| 本地原生 arm64 | `9e19acc23f29729c9ca07c46b4a478d231103b528870d10e13baf328e66ddf96` | 184.12 / 182.14 / 180.07 | 52 / 54 / 50 | 0 | 0 |
| GitHub 原生 amd64 | `35225e453511f774f815071edb9dca268c5041e3daf6e4b282aa550a9c6b17a5` | 180.40 / 180.26 / 181.24 | 45 / 45 / 57 | 0 | 0 |
| GitHub 原生 arm64 | `9e19acc23f29729c9ca07c46b4a478d231103b528870d10e13baf328e66ddf96` | 180.34 / 181.49 / 182.29 | 48 / 49 / 56 | 0 | 0 |

GitHub 两种架构的 v2–v6、v10、Go 持续负载及 v9 均完成。原始归档、版本记录、v10 JSON 和 Go 负载报告保存在各作业的产物。arm64 的本地和 CI 构建产物摘要一致。 [工作流及原始产物](https://github.com/llwsb001/seafile-compat-tests/actions/runs/45772749090)

## 行为边界

- 锁定 C 可复现旧客户端上传恢复旧口令的行为。Go 保留服务端当前凭据，同时接受客户端内容与历史。Go 保留已有 v1 加密库的读取，拒绝执行在冻结 C 上会产生无法解锁结果的 v1 摘要迁移。
- 暂存文件从服务账号控制的实例级 `staged-import` 目录读取，并通过目标库权限校验。三种拦截用例保持原 head。批量覆盖按净增加量核对配额。
- 普通用户搜索在锁定 Seahub 的 SQLite 冷缓存下仍遇到 `db_name` 配置错误，库令牌搜索正常。任务 19 的维护调用继续按契约矩阵记为条件项。 [RPC 基线](rpc-contracts.md)
- 三轮为 Go 独立负载验收。锁定 C 持续负载及 C/Go 相对性能按原计划单独签收。
