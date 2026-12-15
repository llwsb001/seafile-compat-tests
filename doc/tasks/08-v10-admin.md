# 阶段 8 · v10 管理、浏览与普通库导入

## 范围和依赖

按[原有 v10 入口](../../tests/check_sqlite_v10.py)重放管理后台、普通用户浏览、库令牌搜索、私有暂存单文件与批量导入、Web 读回及桌面收敛。仅 SQLite 另测保留写锁期间下载。两端各从同一份锁定 C 初始化的停写快照恢复两份 C 和一个候选副本。两份 C 自比一致后才运行候选。

使用 C 和原 Python 客户端 `6b13248efe65bf743883998050197dd80839843b`、Seahub `62ab79b210c45c77c32f3fc0d7eeaf68c710f5ab`、桌面端 `5826a1330038420204ddde57973f575cff9184ea` 及 MySQL 8.4。复用[双机夹具](06-two-client-fixture.md)的隔离环境与真实客户端。候选使用同轮 Linux 发行归档，校验来源和摘要。仅使用断网容器、本机回环、独立临时数据库及合成身份，不导出凭据。

## 验证命令

从兼容仓库根目录执行。`SERVER_REPO` 为 Rust 主工作树，`CANDIDATE` 为含发行归档与清单的目录。

```sh
unset ENABLE_NOTIFICATION_SERVER INNER_NOTIFICATION_SERVER_URL JWT_PRIVATE_KEY PYTHONPATH
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
uv run --offline --no-cache python -B -I tests/v10_admin_fixture.py --server-repo "$SERVER_REPO" --candidate "$CANDIDATE" --backend sqlite
uv run --offline --no-cache python -B -I tests/v10_admin_fixture.py --server-repo "$SERVER_REPO" --candidate "$CANDIDATE" --backend mysql
```

## 通过条件

- 逐端核实实际服务、端口、私有 socket、数据库、原客户端与消费进程。对照真实 Seahub 管理员列表、搜索、统计、改名、转让、状态切换与普通用户拒绝。核对嵌套分享、目录权限、缺失路径、撤权及两种搜索结果。
- 核对锁定客户端克隆和增量收敛、文件内容、提交父链、数据库统计、重启读回。停服后用锁定原版检查普通库并接管同一份最新数据，核对续写和读回。
- 保留冻结样本。Go 独有暂存拒绝、配额替换、队列与安装状态另判。加密库和持续负载由其他专项验证。记录每端结果和未验证项，本项不单独判定阶段通过。

## 2026-12-15 实测方法

[宿主入口](../../tests/v10_admin_fixture.py)使用 Rust 提交 `07ffde572415eddd991df11ed56a505b7859c89f` 的隔离启动器，使用 `5d2237c201934bb576ff06ed1a2b51fa31cb69a3` 的安装器核对并解开同次 Linux ARM64 发行包，再将包内核心复制到每个候选容器。按[消费端构建说明](06-sync-consumers.md)准备 `seafile-rs-sync:5826a13-6b13248` 和 `mysql:8.4`。测试使用独立临时目录，无宿主数据挂载。命令的标准输出是 JSON 报告，只有进程成功退出且 `verified` 为真才算通过。

每个后端从 v2 的 `granted` 身份样本开始，原版用库主账号新建空库 `v10-work`。MySQL 的核心业务库和 ccnet 均用锁定 C 安装 SQL 建表。停写后复制对象和数据库，重新核实输入摘要。每份副本依次首启、重启、停服执行锁定版 `seaf-fsck -s`，最后由锁定 C 读回并继续写入。原版检查在额外的文件副本上运行，逐项核对开始、实际检查目标和结束诊断，并对比检查前后的文件摘要与 MySQL 业务转储。

- SQLite 核心配套独立 SQLite Seahub。每次启动重新初始化 Seahub 和 Redis。仅首启的原版通知服务需要一份临时 MySQL ccnet。
- MySQL 核心与 Seahub 用同一临时实例的不同逻辑库，Seahub 运行迁移和登录使用 `seahub_db`，重启后保留。真实普通搜索还会通过 Django 查询核心的目录权限表，因此核实了三个进程所连接的实例。每次启动都使用空 Redis。
- [容器内回放](../../tests/v10_admin_probe.py)核实原 Python 客户端和实际 socket 对端，以管理员及普通用户分别登录。用库主的两台桌面分别向真实 Seahub 申请克隆信息，独享设备 ID、进程、目录、socket、回环转发端口和同步授权。只保留合成文件及授权的摘要。订阅后观察一次真实心跳，按克隆、单项导入、批量导入三个检查点逐机校验 local 和 master、目录、字节摘要。只在首次导入期间运行两机。
- [独立校验](../../tests/v10_admin_checks.py)按合成输入重建普通库提交、父引用、目录项、文件和内容块，包括创建嵌套目录时产生的中间根。逐项验证转让库和已撤权虚拟库的提交、来源、基准、权限及设备登记。先检查可变时间和引用，再对照各副本的业务行、主键、结构及 MySQL 自增计数。

### 调试记录与边界

- MySQL 停服导出只保留对象存储。最初两次回放在原版只读检查阶段失败，第二次确认该命令退出 1。独立检查目录缺少 `seafile-data/tmpfiles`。按锁定原版 `server/gc/seafile-session.c` 的目录要求补建该空目录后再跑全程。
- 一次 SQLite 原版连续导入时，两机内容和分支已经收敛，记录未满足按序两条更新的额外断言。改成逐步等待后，MySQL 原版和 SQLite 候选各有一次右机等待首个更新超时。早期报告缺少失败点的帧计数，具体原因待确认。原转发器在实际转发订阅前就增加计数。正式回放在观察到后续原服务 ping 和客户端 pong 后才开始写入，并对单项和批量发布各等一次双机收敛。未验证订阅刚发出就写入时能否稳定收到每帧。
- 本次仅验证普通 v1 库成功导入，暂存目录为各副本私有的 `0700` 目录。SQLite 在 `BEGIN IMMEDIATE` 期间只执行正常读取。没有测试 Go 专用的暂存拒绝、超配额替换、队列和安装状态。加密库、持续负载、原桌面跨接管继续同步以及已有 Seahub 会话的恢复均不据本项判定。

### 正式结果

测试提交 `9b8bc222a962dafe03ca9925179b5b49a4293dc5` 的兼容测试 552 项、Rust 环境测试 20 项通过。下列每端两份 C 和一份发行包候选均执行上述全流程，主机上的验证入口均成功退出。

| 观察项 | SQLite 核心与 SQLite Seahub | MySQL 8.4.13 核心与 MySQL Seahub |
| --- | --- | --- |
| 管理员列表与统计 | 8 个可见库，系统计数 13 个库、0 文件、0 字节 | 同左 |
| 管理员按名搜索、改名、转让 | 命中 1 个库，改名推进 head，另一库转给普通用户 | 同左 |
| 普通用户后台、只读与正常上传链接 | 403，403 → 200 | 同左 |
| 嵌套视图、缺失路径、原库、撤权 | `nested` 为只读，404，403，撤权后权限为空 | 同左 |
| 库令牌搜索 | 200，命中 `/seed.md` | 200，命中 `/seed.md` |
| 登录用户冷缓存搜索 | 500，保留锁定原版结果 | 200，命中 `/seed.md` |
| 保留写锁期间下载 | `seed.md` 原文 17 字节，head 不变 | 不适用 |
| 两台桌面 | 每台 24 次请求、1 次订阅、2 次更新，3 个检查点分别有 1、2、4 个文件 | 同左 |
| 重启和原版接管 | 4 文件共 80 字节，head 不变，C 续写后 5 文件共 116 字节 | 同左 |

全副本的存储在导入后有 24 个提交、17 个 FS 对象和 4 个块。原版检查未报缺损，原版从候选的最新 head 直接续写 `c-continued.txt`，按路径和 Web 下载读回全部内容。续写后有 25 个提交、19 个 FS 对象和 5 个块。

| 候选副本 | 候选重启及 C 接管起点 | C 续写的直接子提交 |
| --- | --- | --- |
| SQLite | `0a59f632dba37adaaf1a1afab3bf7d8a50740f13` | `270633966857640dd932be901a2a7271e5a24829` |
| MySQL | `9fa2c3468978b6a6219c0b65835dd92e9a599e90` | `a02376db3bc36856aa8c6dd0222687351ad44224` |

| 项目 | SHA-256 |
| --- | --- |
| Linux ARM64 发行归档 | `279cb259f79179397a533cebe3b4706e1d899e8628018970d05693654b2533ed` |
| 候选核心 | `3f76d276dc91c3f3ae395b7a9fa33832adf4eaac30d39e4eb883536dbb2d84f8` |
| 原版核心 | `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202` |
| 同步镜像 | `81d72fc00143afefbeb5394f52233553f84d03f5162df1f63ae0c9449b22341a` |
| 原版 fsck | `5f32e01fb0f98cdc64d287b206d53e8d0d8c41ebcb794c08bf4e8e1bfbc7ed11` |
| SQLite 输入 | `3b19d846bb46aa8f3353f6f5f5f8d8b321213d4a0ee0e81a29d130b5803d3c9e` |
| MySQL 输入 | `fd064e282d004fbac79882f97b9d6a459a9f804541a49a99e26c435c7803c6b1` |
| SQLite 报告 | `ae1081196dea73aa980e1f987f89c224a4c3d3e6ebd46625b1f6e73788bd6a95` |
| MySQL 报告 | `7e93c7c4a957d6e5d8e92644763302d4cd36411d82e34d78f95c306d8a259a20` |
