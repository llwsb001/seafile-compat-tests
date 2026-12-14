# 阶段 6 · 构建锁定的同步客户端并实测原版通知服务

## 范围与依赖

复用原版 C 和 Seahub 镜像。桌面端锁定 [发行清单](../../ci/sqlite-release-runtime.lock) 的 `haiwen/seafile@5826a1330038420204ddde57973f575cff9184ea`。从原版 C 同一提交独立导出 `notification-server`。新增真实 WebSocket 订阅、发布、重连与原版交接夹具。仅由显式启用的临时配置向本地回环推送。

锁定原版 C、原 Python 客户端和安装 SQL 到 `6b13248efe65bf743883998050197dd80839843b`。按主工作树定位外部仓库。保留旧样本与原有断言，仅以当前锁定的 C 端实测结果裁决。

## 验证命令与通过条件

令 `SERVER_REPO` 指向 Rust 主工作树。预先准备 `seafile-rs-c:6b13248`、`seafile-rs-seahub:62ab79b-6b13248`、`mysql:8.4`、Go 1.27.1、Git、Docker 和 uv。默认从兼容仓库主工作树的相邻目录定位 Rust 主工作树。[构建器](../../environments/rust/build_sync_consumers.py) 也接受 `--server-repo` 和 `--client-repo`，后者指定包含锁定提交的本地客户端 Git 检出。

```sh
unset ENABLE_NOTIFICATION_SERVER INNER_NOTIFICATION_SERVER_URL JWT_PRIVATE_KEY
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
uv run --offline --no-cache --script environments/rust/build_sync_consumers.py
uv run --offline --no-cache python -B -I tests/live_notifications_fixture.py --server-repo "$SERVER_REPO"
# 已有 Linux 候选产物时追加独立候选副本
uv run --offline --no-cache python -B -I tests/live_notifications_fixture.py --server-repo "$SERVER_REPO" --candidate "$CANDIDATE"
```

可追加 `--backend sqlite` 或 `--backend mysql` 单端排查。构建时宿主机按需下载客户端、Go 模块和基础镜像 APT 索引列出的依赖。构建前核对 Git 树、模块文件和安装包摘要。执行 `go build -mod=readonly -buildvcs=false -trimpath`、`go mod verify`，复核 Go 模块、工具链、目标架构及静态构建参数。Docker 构建和实测均不接外网，不映射宿主机端口。

SQLite 与 MySQL 分别从同端停写快照还原两份原版副本自比，再对照独立候选副本。核对程序、客户端、实际后端与数据归属。仅在临时隔离副本执行写入、恢复与交接，确认旧核心停服后再启动接管进程。实测只用回环和临时测试身份。

## 实测方法

[夹具](../../tests/live_notifications_fixture.py) 从 Rust `07ffde572415eddd991df11ed56a505b7859c89f` 导出启动器。使用 v2 `granted` 的个人库和只读分享，核对原版 Python、RPC 实际对端、内置 HTTP、通知服务和桌面进程的路径、监听与产物。桌面 daemon 启动时单独使用空工作目录，检查 `--enable-ws`、`COMPILE_LINUX_WS`、动态依赖、实际加载的 `libwebsockets.so.16` 和它自己的 `seafile.sock`。

SQLite 核心只读写本副本的 SQLite 和对象。原版通知服务只支持 MySQL，每次启动为它单独运行临时 MySQL 8.4，仅加载锁定的 `ccnet.sql`。MySQL 核心场景使用该副本自身的 ccnet。两种情况下都向通知服务单独提供临时只读账号，在数据库核实该账号的一条连接和实例 UUID。

[探针](../../tests/live_notifications_probe.py) 用系统 Python 3.10.12 和 websocket-client 1.2.3 连接 `ws://127.0.0.1:8083/`。库主与读者分别请求 `127.0.0.1:8082` 的订阅授权，核对身份、库和 72 小时有效期。通知服务没有订阅应答，先在同一连接往返一次 ping/pong，再对两个连接发送独立的 `comment-update` 存活对照。核心启用时向 `http://127.0.0.1:8083/events` 推送。实际 `repo-update` 文本帧逐字节核对，每次写入后另观察 500 毫秒，处理服务端心跳，拒绝迟到、重复或额外帧。签名、临时密钥及令牌原文不进入报告。

| 阶段 | 候选副本的核心 | 实测 | 步数 | 各次提交收到的库更新帧数 |
| --- | --- | --- | ---: | --- |
| 首次启动 | Rust | 创建空文件，读者断开后写入，读者新建连接并重订阅，另观察 500 毫秒未重放，再次写入 | 9 | 2、1、2 |
| 关闭通知后重启 | Rust | 两端授权请求均返回 404。仅由夹具用当前临时密钥为合成身份准备订阅，确认两端收到独立对照，再覆盖文件 | 5 | 0 |
| 重新启用并接管 | C | 读回上次写入，重新订阅并续写 | 5 | 2 |
| 接管后重启 | C | 核对文件、订阅和静默期，检查业务表和对象未改变 | 5 | 无写入 |

每次停服检查 master、所有提交父链、文件及目录 ID、块、容量与数量、授权行、其它业务表和自增主键。只有实际时间、提交、连接与进程身份均通过各副本检查后，才比较稳定的步骤结果。

## 2026-12-14 本机结果

兼容测试 537 项、构建环境测试 20 项通过。Linux ARM64 产物与输入的 SHA-256 如下。

| 项目 | SHA-256 |
| --- | --- |
| `go.mod` | `bfdfac6e0589f97d2ce675a95b41d6b6c32df6fedd1b24a2af3fe017baa285cb` |
| `go.sum` | `26c5c640af6df6651ae786124dcd923d2e4b82950e168013b6f56af9aa47815d` |
| `seafile-rs-sync:5826a13-6b13248` | `81d72fc00143afefbeb5394f52233553f84d03f5162df1f63ae0c9449b22341a` |
| `/opt/desktop/bin/seaf-daemon` | `f2845cbe0a947a88edae1663a9550aa84fd18da48f37beaa5803955326fecc5d` |
| `/opt/consumer/notification-server` | `20ace7d73bb1c425d01fba3d5448d8f77893ea49aff762e01f45b5fa5e50bfad` |
| 原版核心 | `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202` |
| Rust 核心，源码 `045d98116ea4479a058d31333692b7ceab44f1bb` | `1a71ee1d5ef1f0277c393cea637e9368939664ede356fdce0b092cb678abeaa2` |
| v2 清单 | `8a5769220d1b740730d398fd6a42d1a9f2bed8b31b32fc1a317663b13ed866d4` |
| SQLite 输入 | `5eda96246e2a7d3dd193b8883ab551864f30083e28baa66cc242c11351a55748` |
| MySQL 输入 | `5fae014ffc8e0ee0d7625c8cc561be282cdd16ceea2e5af6967d3ea3807f577d` |
| 两端分别取得的 24 步结果 | `b88fcdf45124df959d39f4f77448588df1ccffaa2c57fb1381147dcfe4debd17` |

两端各两份原版自比、一份候选对照，均完成接管与重启，未观察到业务差异。每份副本发布 5 次，两个连接共收到 7 帧库更新。SQLite 核心另依赖 12 个临时 MySQL 8.4.13 实例。MySQL 端含一份造数实例及三份还原实例，各副本只使用本实例的 ccnet。接管后各有 21 个提交、16 个 FS 对象和 4 个块，重启未变化。

**复测异常**　首次双端对照通过后，补强了授权摘要和伴随库归属检查。三组实测并发复跑时，MySQL 对照通过，SQLite 候选首启和另一组 SQLite 原版第二份副本的最后一次重启均在桌面进程就绪检查处失败。当时的检查无法区分进程退出与 10 秒内未监听，原因待确认。失败发生在该次启动的业务请求前。现已分别报告退出状态和等待超时，并与其余真实消费者采用同样的 45 秒启动上限。静默检查仍为 500 毫秒，没有放宽接收者、帧数或提交断言。

此后按顺序用全新副本重跑 SQLite 候选对照及不带候选参数的双端 C 自比，全部通过。两端独立自比与对应候选对照的 24 步结果和输入摘要分别一致。

**待确认**　两个 WebSocket 连接由探针发起。桌面 daemon 双机同步、长时间离线、订阅自然过期、断线后客户端自动重连和真实部署代理路径另验。本项不能单独证明阶段 6 通过。
