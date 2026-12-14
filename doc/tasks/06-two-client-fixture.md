# 阶段 6 · 用两套桌面客户端实测核心同步与断线重连

## 范围与依赖

复用同仓库已锁定的 seafile-rs-sync 镜像与 v2 输入，参考 v7 中 check_fileserver_sync_client.py 和 check_fileserver_sync_two_clients.py 的客户端生命周期。每份副本独立启动两个真实 seaf-daemon，使用原版 Python 客户端、本机回环与临时测试身份。锁定桌面端 5826a1330038420204ddde57973f575cff9184ea。原版通知服务只在明确开启时接收本场景回环发布，不能依赖 Go 私有接口。

锁定原版 C、原 Python 客户端和安装 SQL 到 `6b13248efe65bf743883998050197dd80839843b`。按主工作树定位外部仓库。保留旧样本与原有断言，仅以当前锁定的 C 端实测结果裁决。

## 验证命令与通过条件

```sh
unset ENABLE_NOTIFICATION_SERVER INNER_NOTIFICATION_SERVER_URL JWT_PRIVATE_KEY
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
uv run --offline --no-cache python -B -I tests/two_client_fixture.py --server-repo "$SERVER_REPO"
uv run --offline --no-cache python -B -I tests/two_client_fixture.py --server-repo "$SERVER_REPO" --candidate "$CANDIDATE"
```

验证两个客户端真实克隆、断开各自写入后重连、增量上传下载、相同路径并发修改与冲突文件、读者撤权后拒绝、C 接管并续写。记录客户端标识归属与临时目录、独立进程和连接、服务端实际收到的请求、最终提交和父链、客户端目录树和文件摘要、存储、各数据库与后台收敛。只在两个客户端的实际结果均吻合时通过。服务进程或订阅探针就绪不能替代真实同步。

SQLite 与 MySQL 分别从同端停写快照还原两份原版副本自比，再对照独立候选副本。核对程序、客户端、实际后端与数据归属。仅在临时隔离副本执行写入、恢复与交接，确认旧核心停服后再启动接管进程。实测只用回环和临时测试身份。

保留输入、产物和结果摘要，不输出凭据或令牌。记录未验证项和全部差异，不能仅据本项判定阶段 6 通过。

## 实测范围

`SERVER_REPO` 指向 Rust 主工作树，`CANDIDATE` 指向 Linux ARM64 的候选二进制。按[同步消费者构建说明](06-sync-consumers.md)准备 `seafile-rs-sync:5826a13-6b13248` 和 `mysql:8.4`。回放从 Rust 提交 `07ffde572415eddd991df11ed56a505b7859c89f` 导出隔离启动器。可用 `--backend sqlite` 或 `--backend mysql` 单独复验。每个后端内的原版自比一旦不符即停止，不启动候选。

[入口](../../tests/two_client_fixture.py)从 v2 `granted` 停写快照取得普通库 `personal`。两个桌面端分别使用库主和分享接收者的临时身份。原版 Python 客户端先核对只读分享，在当前副本临时改成可写。每个设备单独签发同步授权。原版通知服务在两端均显式启用，地址仅限同一断网命名空间的回环端口 8083。SQLite 核心每次启动都为通知服务另建一套只有 ccnet 的临时 MySQL。MySQL 核心与通知服务使用当前副本的 ccnet，另核对通知专用只读账号的连接与实例。

[桌面脚本](../../tests/two_client_probe.py)分别在容器内的 `/tmp/two-clients/owner` 和 `/tmp/two-clients/reader` 运行两个 `seaf-daemon`，各自独享配置、工作目录、数据库和 Unix socket。设备标识取 `desktop-owner`、`desktop-reader` 的 SHA-1，名称通过桌面端公开的配置方法写入并读回。在初次调试中，单独写入 ccnet 配置时，桌面 RPC 读回的名称与实际请求携带的名字不一致。夹具同时核实配置、请求参数、提交作者和服务端设备登记。

[回环转发器](../../tests/two_client_relay.py)只接收这两个进程在 18081、18082 的连接，核对客户端连接端口、socket inode 与实际进程。按原代理路径将 `/seafhttp/` 转入 8082，`/notification` 转入 8083。两个 WebSocket 由桌面端自己发起，转发器按原始帧转发，核对订阅与本次签发的授权一致。报告只记录进程、端口、方法、固定路由名、状态和业务结果。桌面数据在原核心停服后经内存转交接管容器。

| 观察点 | 必须满足的结果 |
| --- | --- |
| 克隆 | 两机各自克隆空库，本地 local、master 与服务端 master 一致，两条真实 WebSocket 各订阅一次 |
| 离线写入与重连 | 关闭两条连接并断开转发。两机分别创建 `left.txt`、`right.txt`，依次恢复转发，通过桌面 `seafile_sync` 同步。第一次快进，第二次生成双亲合并，两机读到相同的两个文件 |
| 同名修改 | 再次断开转发，两机从同一版本分别改写 `left.txt`。重连合并后逐字节核实原路径、`right.txt` 和含读者身份与修改时间的冲突副本 |
| 自动重订阅 | 保持原桌面进程，等待两条 WebSocket 自动重连并各订阅一次。库主写入 `live.txt`，两端必须收到该提交的更新帧，读者自动下载 |
| 撤销分享 | 原客户端撤销直接分享。读者端新建 `denied.txt`，同步上传检查返回 403，读者 local 独立前进，服务端 master 和库主目录不动 |
| 原版接管 | 读取同一份存储与数据库以及两份原桌面数据。原版核实最后提交并逐个按路径读回文件 ID。续写 `after.txt` 后两个桌面收到更新帧，只有库主同步该文件。读者未能提交此前的本地修改 |

每个检查点均保留两机的分支与文件 SHA-256。按测试输入重建目录项、块、FS、提交、双亲、冲突名和原始字节，核实其他库对象没有变化。停服前等统计追上已发布 master，停服后核对所有业务表、模式、主键和 MySQL 自增计数，包括五次上传使用后删除的 `LastGCID` 记录。轮询请求单列核对成功状态并保留实际次数。

## 调试记录

- 原版 SQLite 第一轮自比中，第二份副本在接管续写后已收到读者第二次自动上传检查，首份在库主完成下载时还只收到一次。现在等两机均处理完新提交，严格检查读者在续写前后各收到一次 403。
- 随后的 SQLite 原版在库主发布同名修改时出现中间分支差异。桌面工作区监视器可在断线期间先生成本地提交。中间 local 若已前进，必须等于该次合并最终核实的对应父提交，且不能回退。设备 master 仍须保留旧分支。早先运行未记录失败时的实际分支值，具体原因待确认。

## 2026-12-14 本机结果

实测对每个后端分别执行上述命令并追加 `--backend sqlite` 或 `--backend mysql`。每份副本共 12 个检查点。首启的 5 次发布留下 7 个新提交，其中 2 个含第二父提交，最终 4 个文件共 102 字节。接管后原版再写入 26 字节，库主目录有 5 个文件共 128 字节。读者端保留此前的 4 个文件以及本地未上传的 `denied.txt`。接管后完整存储共 24 个提交、21 个 FS 对象和 6 个块。

撤权后已签发的同步授权仍有记录。原版重启接管时，读者桌面自动申请订阅仍收到 200，也收到新提交的通知。该桌面两次自动上传检查均收到 403，未下载新内容。此处分别核对订阅、文件传输和实际目录，不能用收到通知推断能读取文件。

| 项目 | SHA-256 |
| --- | --- |
| Linux ARM64 同步镜像 | `81d72fc00143afefbeb5394f52233553f84d03f5162df1f63ae0c9449b22341a` |
| 原版 C | `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202` |
| 原桌面进程 | `f2845cbe0a947a88edae1663a9550aa84fd18da48f37beaa5803955326fecc5d` |
| 原通知服务 | `20ace7d73bb1c425d01fba3d5448d8f77893ea49aff762e01f45b5fa5e50bfad` |
| Rust 候选 | `1b3101d5648dae11e45257cd8542d5ad29107419ff3e3a3a8fed40337037a680` |
| v2 清单 | `8a5769220d1b740730d398fd6a42d1a9f2bed8b31b32fc1a317663b13ed866d4` |
| SQLite 输入 | `5eda96246e2a7d3dd193b8883ab551864f30083e28baa66cc242c11351a55748` |
| MySQL 输入，含 LastGCID | `6a514d11c8d0becef532feaf8d7a43e8209dec044228c76996daabedf3a3e71d` |
| 12 个检查点 | `ba76b51e68a74948a22f6a05c368ccd7e5aaea8a2c53db3ccef481a1c1f8f0f9` |
| SQLite 独立 C 自比报告 | `4be2e42ab070beae7cb1f1be1c123673bb3783d98460a6edcaef7d4e8a5bdc49` |
| MySQL 独立 C 自比报告 | `6ec9e30906fde4be51a686f23e65e0152a8a2b99b694b10fb8ae59bfb864626a` |
| SQLite 含候选报告 | `f7fb1cc2293c74476ed8d72670e7f7bfb62aebbc6b51c0e00ffeebccb2963f39` |
| MySQL 含候选报告 | `23c894fcff016a4096e68530587404113b4add5574614adab44fb3db34f5c410` |

兼容测试 548 项、构建环境测试 20 项通过。两端各自独立执行两份原版自比，另各自执行两份原版与一份 Rust 候选对照。表中四份报告中，库主与读者首启分别完成 50、47 次 HTTP 请求，接管后分别完成 10、5 次。两端没有观察到候选业务差异。增加离线本地提交的核对后，另用最新检查逻辑复核四份报告的两机分支、目录、请求和实例归属。

**待确认**　仅覆盖临时回环转发、普通 v1 库的两台 Linux 桌面、短时离线和本次合并顺序。长时间离线、真实部署代理、凭据自然过期、其他桌面系统、群组和虚拟库的双机同步仍须另验。
