# 阶段 6 · 对照 Seahub 昵称与同步冲突的命名和对象

## 范围与依赖

基于 v7 的 `merge-same-filename` 及对应 v2 业务快照。使用锁定 Seahub `62ab79b210c45c77c32f3fc0d7eeaf68c710f5ab` 验证用户昵称改变后合并对象和原版接管，覆盖无昵称服务时的回退。保持历史输入不变。

从主工作树旁的 Rust 仓库取得隔离服务运行器、镜像和建表 SQL。补齐本任务的双 C 自比命令和实测记录后再提交验收。

原版 C、Python 客户端和安装 SQL 锁定到 `6b13248efe65bf743883998050197dd80839843b`。v7 历史清单使用较早的 `fa46d4c43a9a23ff2f70acf92c14e6cb28955664`。只复用冻结的场景和输入，当前运行结果由锁定版本裁决，保留旧样本。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
```

实跑双库各两份锁定原版，核对回环 Seahub、用户资料、冲突目录项、提交和重启后原版读回。预期由原始编辑、修改时间和预设昵称推导，不能向非回环服务发送查询。保持现有同步回放与通知回放兼容。

SQLite 与 MySQL 分别验证。每端从停写输入还原独立副本，先核实两份原版自比。后续用同一批场景对照 Rust 进程。核实服务和客户端身份、实际进程与数据库归属。写入、恢复和清理只能在隔离副本进行，停服后再交接，不能让两个服务端核心同时写一份数据。

报告保留每端输入、产物、步骤和结果的摘要，不写实际令牌、密码、密钥或校验器。将失败、差异、缺项和未验证范围单列，不能凭本项判定阶段 6 通过。

## 锁定原版自比记录

在兼容仓库根目录执行，`SERVER_REPO` 指向 Rust 仓库的主工作树。命令默认逐端运行，省略候选程序时只跑两份 C。

```sh
uv run --offline --no-cache python -B -I tests/conflict_nickname_fixture.py --server-repo "$SERVER_REPO"
uv run --offline --no-cache python -B -I tests/seahub_live_download_fixture.py --server-repo "$SERVER_REPO"
uv run --offline --no-cache python -B -I tests/sync_write_fixture.py --rust-root "$SERVER_REPO"
```

实测镜像 `sha256:f7696fde5b2c4e520570a7d096bde011912de9ec2ed8a886646784827fcd4d2b`，C 二进制 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`。Seahub 进程使用 Python 3.12.12，原版客户端文件 SHA-256 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。

| 后端 | 停写输入 SHA-256 | 昵称组步骤 SHA-256 |
| --- | --- | --- |
| SQLite | `6a49cf9db9b7d4c60e5ebbf3e79f24416e650c94f11eb9cf69b4e4be374ec78a` | `108839ebd9b7543587cd8380b6ead9eac00261d9a9d06c9fc9c86a8ec8e1027e` |
| MySQL | `984fcc409b5628265c24e777661b87248919db1ae339b88a804e04c05ed278d6` | `36505684792afebf76aab8aed0219ecc9bd2a116f4ddbd713d477c8cdc892db0` |

每端两份 C 各跑 22 步，首次 12 步、重启 5 步、交接到另一原版进程 5 步。其中 18 次 HTTP 均返回 200，另有 4 次业务 RPC。每份只在首次合并时向同一隔离容器内的真实 Seahub 发出一次用户查询，返回 200。该查询单独核验。每个后端的两份结果一致。报告文件 SHA-256 为 `d544ff24e69720f24141c304fe0da1d11f8123d95f3c1bf300a5e567a3b880e4`，含当次进程与容器标识。

冲突文件名为 `shared.report (SFConflict 林 青 2026-11-25-16-50-30).txt`，提交描述含该文件名，合并根为 `6cc85fb35cdd788004fe15acf8fa0bab79628fc4`。提交创建者仍为测试账号。重启和交接后两份文件均可读，分支及停服状态一致。15 个冻结步骤中只有 `merged-conflict-parents`、`merged-files`、`c-loads-conflicting-files` 与未启动 Seahub 的历史响应不同。另有 7 步补充核验。未修改历史样本。

## 回归与边界

- 单测两组分别通过 514 项和 13 项。真实 Seahub 下载与撤销每端每份通过 26 步。无 Seahub 的同步回放中，两端的同名组各 22 步，历史差异均为空。
- 第一次运行昵称命令时，SQLite 第二份原版在 `left-publish` 所在批次等待文件数和容量追上 master 超时。未取得当次事务证据，原因待确认。保留原等待条件和断言，从新隔离副本完整重跑得到上表结果。
- 本次自比只证明普通库两侧文件同名冲突。有多项冲突时的查询次数、虚拟库、目录冲突、查询异常和桌面客户端仍须单独验证。
