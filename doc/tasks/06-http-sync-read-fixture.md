# 阶段 6 · 对照同步读取、对象帧与可访问库

## 范围与依赖

复用 v2 权限快照、v5 合成加密归档和 v7/sync-read.json 四组共 41 步。覆盖批量分支、FS 对象、检查与打包、块与块映射、可访问库和通知开关。扩展隔离回放和读回断言，复用同步访问的进程核对与行检查。冻结输入不变。

从主工作树旁的 Rust 仓库取得隔离服务运行器、镜像和建表 SQL。补齐本任务的双 C 自比命令和实测记录后再提交验收。

原版 C、Python 客户端和安装 SQL 锁定到 `6b13248efe65bf743883998050197dd80839843b`。v7 历史清单使用较早的 `fa46d4c43a9a23ff2f70acf92c14e6cb28955664`。只复用冻结的场景和输入，当前运行结果由锁定版本裁决，保留旧样本。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
```

同端两份锁定原版自比，核对 HTTP 原始响应、逐帧摘要、密文与块长、对象顺序、普通与虚拟库、事件、通知有效性及授权结果。附加重启和原版接管检查，记录每次停服后的表和对象。动态字段只有在容器内核实后才可归一化，历史答案若不同须单列。

SQLite 与 MySQL 分别验证。每端从停写输入还原独立副本，先核实两份原版自比。后续用同一批场景对照 Rust 进程。核实服务和客户端身份、实际进程与数据库归属。写入、恢复和清理只能在隔离副本进行，停服后再交接，不能让两个服务端核心同时写一份数据。

报告保留每端输入、产物、步骤和结果的摘要，不写实际令牌、密码、密钥或校验器。将失败、差异、缺项和未验证范围单列，不能凭本项判定阶段 6 通过。

## 双端原版实测

运行器取自 `seafile-server-rs@ff1bebbcc39d4aeea1560f5d4438bd9a00c175b0`。在本工作树根目录执行以下命令。输出应分别写入临时目录保留两端报告。

```sh
MAIN_ROOT=$(git worktree list --porcelain | sed -n '1s/^worktree //p')
uv run --offline --no-cache python -B tests/sync_read_fixture.py --rust-root "${MAIN_ROOT}/../seafile-server-rs" --backend both
uv run --offline --no-cache python -B tests/sync_access_fixture.py --rust-root "${MAIN_ROOT}/../seafile-server-rs" --backend both
```

锁定原版二进制 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，原客户端文件为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。两套后端各跑两份，每份分四组独立恢复，每组依次首启、重启、再由原版接管，共 12 次服务启动。v2 为 12 个库，v5 为 19 个库。MySQL 的两次输入核实与八份回放分别使用独立实例。

| 后端 | 每份首启 / 重启 / 接管 | 两份逐步比较 | 每份三阶段停服快照联合 SHA-256 |
| --- | --- | --- | --- |
| SQLite | 83 / 22 / 24 | 129 步一致 | `bfe812b8a9ffc779069e040db6c8be97a9118a84eb04c08eeff80133b528103f` |
| MySQL | 83 / 22 / 24 | 129 步一致 | `f0262bf2a601b3f81345cc03d9767eac5415938f5aefdc639b8574ef26780e56` |

- 每份共 86 次 HTTP 和 43 步 RPC，覆盖树与批量分支 39 步、授权与可访问库 40 步、加密对象 34 步、开启通知 16 步。保留历史 41 步，两个后端各自核对均无历史差异。两端分别得到分组联合摘要 `1eefcd13e7e75a71d5c6265aee17c48c9f523ae180709cba2dce614bf5a44954`。本次自比完整报告 SHA-256 为 `d4600cbeaf6bbee68ede916d4b8304036ad08d6c54af869e380f05ccd54e3562`。进程、时钟与动态签发值的摘要每轮变化。
- 新增库主查询时，最初只预期七个自有库。SQLite 原版还经群组授权依次返回 `docs` 和 `near`。按原版结果分来源断言后，用两端新副本重跑通过。全零对象 ID 分别检查 FS 和块。核对 5 次下载事件、3 次 48 字节密文下载统计、5 次双段 400 以及 19 次批末查行。4 份成功通知响应均在容器内检查签名、用户、库与 72 小时有效期后再归一化。
- 同一工作树复测同步访问。两端各两份 197 步一致，无历史差异，联合摘要均为 `4714040bf35246490710925466fe1055fe76e2655e521eb704068b9e4bd185a9`。单测通过 478 项和 Rust 运行环境 13 项，`git diff --check` 通过。
- 本项只确认双 C 自比。Rust 同端对照由配套 PR 验收。通知推送、对象上传、分支更新和桌面客户端尚未验证。
