# 阶段 6 · 用真实 Seahub 核对文件下载

## 范围与依赖

冻结的 v2 授权和撤权快照只有目录。分别恢复到隔离副本后，由锁定原版在个人分享、群组分享、上级部门分享三个库里各写入一份 `/下载 示例.txt`。三个文件内容不同，依次为 38、35、38 字节。先核实文件 ID 和库大小，再停服检查每个 master 的父提交、目录项、文件对象、块原文、所有者和统计。每个快照的两份原版和可选候选都从同一份停写输入恢复。

| 依赖 | 锁定版本 |
| --- | --- |
| C 核心、Python 客户端和 MySQL 建表 SQL | `6b13248efe65bf743883998050197dd80839843b` |
| Seahub | `62ab79b210c45c77c32f3fc0d7eeaf68c710f5ab` |
| Rust 仓库的隔离启动器 | `07ffde572415eddd991df11ed56a505b7859c89f` |
| v2 清单 SHA-256 | `8a5769220d1b740730d398fd6a42d1a9f2bed8b31b32fc1a317663b13ed866d4` |
| v7 Seahub 依赖锁 SHA-256 | `521fd96ec4cbec9d19f789d07f0bf7f49e29cd5a90f3fe2d6217346018b326f1` |

复用 [Seahub 镜像检查](../../environments/rust/build_seahub.py)，需要本地锁定的 C 镜像、`seafile-rs-seahub:62ab79b-6b13248` 和 `mysql:8.4`。每份副本独立运行核心、Seahub、Redis 和临时数据库，网络限容器内回环。SQLite 和 MySQL 指核心后端。Seahub 自己始终使用独立临时 SQLite。

## 验证与通过条件

在兼容仓库工作树执行下列命令。默认依次实跑 SQLite、MySQL，每个快照先比较两份原版。加 `--candidate` 指定 Linux 候选产物时，每个快照再取一份独立副本。加 `--backend sqlite` 或 `--backend mysql` 仅排查所选后端。Rust 主工作树默认取兼容仓库主工作树旁的 `seafile-server-rs`，也可用 `--server-repo` 指定。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_seahub*.py'
uv run --offline --no-cache --script tests/seahub_live_download_fixture.py
```

每个快照 13 步。四名合成用户分别经 `/api2/auth-token/` 登录。所有者、访客和个人分享接收者请求个人库，群组成员请求群组库和上级部门库。五次请求都经核心 `/repos/{repo}/files/…`。所有者再通过 Seahub 的 `/api/v2.1/share-links/` 创建一个正常文件分享，匿名下载，所有者删除分享，再次匿名下载。两次匿名请求都经核心 `/f/…`。

- 逐份核实进程、镜像、启动配置、回环监听、RPC 对端和原客户端。Seahub 与核心共用本副本的站点配置，站点根路径为 `/`。Django 的 `request_started` 信号仅记录内部回调的路由别名，逐次对照七次回调的顺序。授权、文件访问检查和分享管理全部由原业务处理。
- 核对账号记录、分享创建时的库与文件、删除后的空表及 Redis 初始和使用状态。下载按完整原始 HTTP 响应摘要比较，单独检查状态行、长度、ETag、缓存范围、附件和正文。每次成功核对一条对应下载统计，含用户、库、字节、类型和时间窗口。拒绝不能产生统计。额外空轮询单独计数。
- 核心停服后复核业务库与全部存储对象不变。报告保留原版造数进程、v2 输入、文件和停写副本的摘要。凭据和分享地址只在临时实例内使用。

## 双后端原版自比

实测 C 产物 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`。Seahub 镜像 ID 为 `sha256:f7696fde5b2c4e520570a7d096bde011912de9ec2ed8a886646784827fcd4d2b`。每端各两份原版，表中计数为每份副本的结果。

| 后端 | 快照 | 下载成功 | 拒绝 | 下载统计 | 停写核对 |
| --- | --- | ---: | ---: | ---: | --- |
| SQLite | granted | 5 | 2 | 5 | 一致 |
| SQLite | revoked | 2 | 5 | 2 | 一致 |
| MySQL 8.4.13 | granted | 5 | 2 | 5 | 一致 |
| MySQL 8.4.13 | revoked | 2 | 5 | 2 | 一致 |

两端分别核对后，授权组的用例摘要均为 `a1bcfdcaef7d9a477f477c26dd55a55751c0d398c15fbfa1c66c5d969165a879`，撤权组均为 `74fd66f5ba4d97996cd1d2c91bf394d9ca41c5c74e9a946e9bdc8683ad3731a1`。撤权后，个人、群组和上级部门的下载均从 200 变为 403。两组的所有者均为 200，访客均为 403，匿名分享下载为 200，删除后同一地址为 404。原有 [登录和目录入口](../../tests/seahub_fixture.py) 也重新跑过双后端原版自比，授权和撤权摘要均未变化。

本项独立于[模拟回调](06-seahub-download-fixture.md)。候选对照由 Rust 仓库记录。这里的原版造数、Seahub 临时写入和下载结果不能代替核心写入接管、其他消费者或阶段 6 整体验收。

## 原版重复核验

以下为最后一次双端自比的停写输入 SHA-256。每项先用原版完成 9 次固定造数调用，两个副本的统计均无额外空轮询。完整输出的 SHA-256 为 `4507f3b5130e3140f93d26f6fd1580f24c4dcf7410813b995911a237e4baa41a`，包含当次的提交时间、库及进程标识，后续复测可能变化。

| 造数后输入 | SQLite | MySQL 8.4.13 |
| --- | --- | --- |
| 授权 | `010b0d8a2f04bc7501ebcc8a1b7987eefc480ed866998f58df2ec69f34cea262` | `2ab22d660a1a5787c03f5f951067ec6541a7b94354ec3626f31d21fdc1a346b6` |
| 撤权 | `c976d7006d1444a36abfa65495885e91c9836f134e2c52cb4c57cd052f798787` | `a40cd6fca798fed494f14c9ff186a210d7bd6c1be4d0f1bbf09ecd849773faec` |
