# 阶段 3 · Seahub 真实登录和授权目录浏览

## 范围与依赖

让锁定的 Seahub `62ab79b210c45c77c32f3fc0d7eeaf68c710f5ab` 在隔离数据库中完成登录，再请求目录 API。实际 RPC 客户端和基准服务来自原版 C `6b13248efe65bf743883998050197dd80839843b`。使用 v2 的授权与撤销快照、v7 的 Python 依赖锁、Python 3.12.12 和独立 Redis。使用兄弟仓库 seafile-server-rs 的原版 Docker 镜像、启动器及 MySQL 8.4 沙箱，Seahub 源码按 Git 对象导出。构建独立镜像，保留原版标签。

每个后端分别启动两个 C 副本。候选就绪后再验证第三个 Rust 副本。每个测试实例在独立网络命名空间运行，使用自己的服务、Seahub 数据和缓存。仅使用 v2 合成用户，不记录密码、登录令牌、私钥或完整 HTTP 头。

## 命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_seahub_replay.py' -v
uv run --offline --no-cache --script environments/rust/build_seahub.py
uv run --offline --no-cache --script tests/seahub_fixture.py
```

核对实际服务进程、socket、数据库和原客户端路径。管理员和普通用户通过真实登录接口取得本实例可用的凭据，核对目录 ID、条目、顺序、权限与拒绝结果。覆盖对普通库和虚拟库的访问、没有授权的访问以及撤销后的访问。精确比较同端的业务输出和副作用。冻结样本、源码检出和原版镜像保持不变。若有原版差异，逐端保留结果并说明未验证项。Web 文件传输和桌面同步在后续阶段验收。

## 原版自比和候选判据

从兼容仓库的 Git 主工作树定位相邻的 `seahub` 和 `seafile-server-rs`。构建测试镜像需要访问依赖源，使用本机已有的 `seafile-rs-c:6b13248` 作基础，保留原始 C 程序和 Python 客户端。新镜像为 `seafile-rs-seahub:62ab79b-6b13248`，v7 依赖锁 SHA-256 为 `521fd96ec4cbec9d19f789d07f0bf7f49e29cd5a90f3fe2d6217346018b326f1`。宿主从 [Rust 仓库固定版本](https://github.com/llwsb001/seafile-server-rs/commit/b231336e324a309284af8a3923789e498ae20bb8) 导出启动器，从原版 Git 提交导出 MySQL 安装 SQL。测试运行时不需要外网。

以下命令在兼容工作树根目录执行，`CANDIDATE` 指向已在本机容器架构上构建的 Linux `seaf-server`。省略 `--candidate` 时报告中的 `candidate_checked` 为假，仅执行两份原版自比。单端排查可用 `--backend sqlite` 或 `--backend mysql`。任一选中实例失败则不输出通过报告。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_seahub*.py' -v
uv run --offline --no-cache --script tests/seahub_fixture.py --candidate "$CANDIDATE"
```

使用原版 `/opt/c-src/python/seafile/rpcclient.py` 和各实例自己的 `seafile.sock`。每个服务容器在本地回环启动独立 Redis 和真实 Django HTTP 进程。Seahub 自己的登录数据保存在临时 SQLite，Seafile 业务库分别使用原版 SQLite 和 MySQL 8.4.13。每份快照的四次登录分别属于管理员、普通读者、群组成员和访客。检查四份独立登录记录，禁止意外生成设备凭据。比较实际 HTTP 状态、身份、目录头、内容、权限、次序与拒绝消息，不比对随机凭据本身。停服导出后按摘要检查 Seafile 库及对象不变。

| 后端和 v2 快照 | 登录 | 允许访问目录 | 目录返回 403 | 账号信息 | 已核对业务结果 SHA-256 |
| --- | ---: | ---: | ---: | ---: | --- |
| SQLite 授权 | 4 | 9 | 3 | 4 | `849db7160c5157eb76bd99583af6b56eaba62a7e775dfb0e5dcbf53c5de536e1` |
| SQLite 撤销 | 4 | 6 | 6 | 4 | `7f721cfe9df186604b7f00027d0c6a59b7430d2b7240469f72e2878fcf006fb1` |
| MySQL 授权 | 4 | 9 | 3 | 4 | `849db7160c5157eb76bd99583af6b56eaba62a7e775dfb0e5dcbf53c5de536e1` |
| MySQL 撤销 | 4 | 6 | 6 | 4 | `7f721cfe9df186604b7f00027d0c6a59b7430d2b7240469f72e2878fcf006fb1` |

两端各自的两份原版对照通过，C 产物 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`。撤销后，读者的个人分享、成员的直接群组授权和祖先群组授权均从允许变成拒绝。读者可浏览虚拟库，访问对应源库仍返回 403。每个账号的配额均为 -2，已用为 0，显示 `0%`。88 项测试和 7 项启动器测试通过。

对 [Rust 权限版本](https://github.com/llwsb001/seafile-server-rs/commit/1c0b94d09c7758225425c317d910acf6e2e3e9e9) 做 SQLite 反例验证。授权副本完成 4 次登录和 12 次目录请求后，第一项账号信息请求返回 HTTP 500，脚本以非零状态退出。该版本尚无配额方法。锁定的 `seahub/api2/views.py` 中 `AccountInfo` 还会读个人配额和用量。候选全程、另一端和真实文件传输仍需后续验收。
