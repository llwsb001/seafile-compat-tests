# 阶段 6 · 同步权限、配额及提交读取的双端对照

## 范围与依赖

[回放入口](../../tests/sync_access_fixture.py) 使用 [v7 baseline](../../fixtures/v7/baseline.json)、[auth](../../fixtures/v7/auth.json) 的三组同步请求和 [quota](../../fixtures/v7/quota.json)。[场景清单](../../tests/sync_access_plan.py) 校验清单、请求及历史预期的摘要，保留五组共 64 步的顺序、输入和原阶段。冻结样本和既有验收命令保持原样。

原版 C、Python 客户端和安装 SQL 锁定到 `6b13248efe65bf743883998050197dd80839843b`。v7 清单记录 `fa46d4c43a9a23ff2f70acf92c14e6cb28955664`。每端由同配置的两份锁定原版实测裁决，历史响应对照另列。

本机需有 `seafile-rs-c:6b13248` 和 `mysql:8.4` 镜像，Rust 主工作树的 `repos/seafile-server` 需有锁定提交。将 `RUST_ROOT` 指向配套 Rust 工作树的绝对路径。本次双 C 使用 [760f0bd5](https://github.com/llwsb001/seafile-server-rs/commit/760f0bd5e26a62c578c76a61f897fc9395aabb31) 的启动器。原版与 [Rust 适配器](../../environments/rust/read_server.py) 均使用内置 HTTP。云模式只追加 `[general]` 的 `cloud_mode=true`，配额场景只用 `sync-quota` 追加 `[quota]` 的 `default=1K`。其余三组使用默认配置。

## 验证命令

在兼容工作树根目录运行。最后一条命令可改用 `--backend both` 一次运行两端。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
uv run --offline --no-cache python -B tests/sync_access_fixture.py --rust-root "$RUST_ROOT" --backend sqlite
uv run --offline --no-cache python -B tests/sync_access_fixture.py --rust-root "$RUST_ROOT" --backend mysql
```

配套 Rust 验收以 `fixtures=("v2", "v5", "v7")` 导出输入，调用 `run(api, backend, candidate, sql_dir=sql)`。同端两份 C 自比通过后再还原第三份独立副本。候选启动和重启共处理 172 步，停服后由锁定原版接管 25 步，含沿用旧签发值、重新签发并读取 head。

## 隔离与通过条件

- 每组从停写的 v2 授权快照还原 12 个库。SQLite 复制库文件和对象，MySQL 每份副本使用独立的无外网实例，每组恢复两库快照。仅向隔离副本写入，停服导出后才能交给下一进程。每个阶段使用新的服务容器。
- [进程内探针](../../tests/sync_access_probe.py) 核对实际程序、配置、网络、原版客户端、Unix socket 对端及 `127.0.0.1:8082` 监听归属。每个业务 RPC 只发一次，同时核对实际请求、原文和客户端解码。签发值先核对格式、唯一性和数据库引用，再按别名比较。进程间交接使用一次性随机掩码，报告仅保留摘要。
- HTTP 从请求行记录到连接关闭，核对状态行、响应头顺序、正文长度、原始字节及尾随响应。每个成功的 head 对照 `Branch.master`，提交正文逐字节核对相应库的存储对象和提交标识。权限检查后读取事件，核对来源库、路径、用户、设备、IP 和时间。每阶段末再查事件与统计队列。
- [数据库核对](../../tests/sync_access_rows.py) 在管理写入、设备登记和冻结检查点后逐表核对完整业务行和主键。设备时间和事件时间先用调用窗口验证，再归一化。每次停服复查业务行、其余表和模式、MySQL 自增计数及全部存储对象。两份原版和可选候选分别核对同端固定摘要。
- `cases` 只列固定业务步骤，`frozen` 标记原步骤。历史响应及对应 SQL 结果差异列入 `historical_differences`。失败命令以非零状态退出，保留脱敏诊断。进程身份检查及就绪等待不计为业务调用。

## 初次双端原版自比

兼容单测 423 项和启动适配器单测 13 项均通过。SQLite 和 MySQL 8.4.13 每端两份原版各完成 197 步，含 94 次 HTTP 和 103 次 RPC。首启 146 步、重启 26 步、原版接管 25 步。78 次 `pop_event` 读取 13 条 `repo-download-sync`，其余均为空。本轮无额外业务轮询。

| 场景 | 冻结步骤 | 首启 | 重启 | C 接管 | 两端分别实测的步骤 SHA-256 |
| --- | ---: | ---: | ---: | ---: | --- |
| `real-fileserver-restart` | 6 | 39 | 4 | 6 | `64c07589626669841cc3ed1a2975c48f36ef30260b24a5f85e1e3466f81ac6c9` |
| `sync-permissions-and-peer-revocation` | 30 | 46 | 4 | 4 | `61ee325ca6ce2af8c88f9302eebf85e3b0c2fdccb709b07d4d7f854e3112ba35` |
| `sync-live-share-and-origin-status` | 12 | 35 | 8 | 8 | `7939b52be14d28d8b084787356527e0f3f37143349a5421090a5b7a274f50280` |
| `sync-cloud-public-restricted` | 2 | 5 | 4 | 4 | `88d1493d73a199e190ccd138dca5c0656bd89c09ec77937f877fc48b01701418` |
| `file-and-database-quota` | 14 | 21 | 6 | 3 | `45384ac99f26631460f8b32ba7b6017c27146e4b9b65869d0c2735a9aee38512` |

| 输入或结果 SHA-256 | SQLite | MySQL |
| --- | --- | --- |
| v2 授权输入 | `6a49cf9db9b7d4c60e5ebbf3e79f24416e650c94f11eb9cf69b4e4be374ec78a` | `984fcc409b5628265c24e777661b87248919db1ae339b88a804e04c05ed278d6` |
| 只读来源库及缺对象分支输入 | `c5a0d5f211ba694da2e1c9e2e1913b721f7edb9e2e28236e33298847eaf57f8d` | `ff5ce8afff0f3f17d1e737a343255068f69ec3f487dcb97955c8913dae0f6906` |
| 配额输入 | `1c87e14c44f42011a54ee41288e4dc9ab55a09a9c2999f7c2bb6148844f594dc` | `474b375a4faa9d96f1ec41e5d8ccf718ab771df9b00baf65f67e4a1ce2193646` |
| 每份副本 15 次停服结果汇总 | `25d921955789f9314167b91786d4246c0fb5e3c1ad11b811f0dadc2741399fa7` | `f40c10788601e0593b763ea35582bebcfd2e9c9902c78ea73840b7501856f8b8` |
| 本次单端命令输出文件 | `fa23841ac6236453a4fa1006d00827a14b13b7a9f23960b1bad72cc41d2c685b` | `726ebef4c7ff73c968808e2c24b35fba90bfa92220e39bdab9f2549a42296a46` |

两端步骤摘要汇总均为 `4714040bf35246490710925466fe1055fe76e2655e521eb704068b9e4bd185a9`。C 产物 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，原版客户端为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。原有 16 个提交及 7 个 FS 对象均未变化。完整报告含实例标识、时间及签发摘要，重跑会变化。

### 观察结果

- 每份 90 次 GET、2 次 HEAD、2 次 POST。权限检查 48 次、配额检查 20 次、读取 head 15 次、读取提交 10 次、协商协议 1 次。按每次请求的首个状态计，200 共 47 次，400 共 13 次，403 共 23 次，404 和 444 各 2 次，443 共 6 次，445 共 1 次。
- 个人只读优先于群组写入，同级群组取最强授权。上级授权作用于嵌套虚拟库，兄弟路径受隔离。云模式关闭公开授权。授权、撤权、来源库恢复可写及再次设为只读后，下一次权限检查都能看到变化。来源库提交在虚拟库路径下读取返回 404。
- 用专用头登记设备后，更新请求保留原设备 ID、名称，刷新 IP、版本和同步时间。仅使用合法 `Authorization` 凭据时，原版另写一条 `token` 为 SQL `NULL` 的设备记录。严格核对该行，空字符串或缺行均不通过。另一账号撤销无效，设备所属账号撤销后，已访问过的 head 在下一请求、重启和交接时均返回 403。
- 文件配置 `1K` 按 1000 字节计算。来源库占 150 字节，虚拟库的 200 字节不重复计入。增量 849 允许、850 返回 443。个人配额设为 500 后，349 允许、350 返回 443。恢复默认并设置无限后，原版接管仍允许大增量。空值、小数和尾随字母返回 400，保留错误正文末尾换行。
- 四个入口缺少同步头时，直到连接关闭共收到两段 400。第二段重复 `Connection: close`。旧样本只检查第一段，本次对照全部字节。库不存在返回 444，独立副本中另一个库的分支缺少对应对象时，权限检查返回 445。443、444、445 的状态行文案均为 `DERP`。

### 首次审查后的跨秒复测

在 `e2e6451` 的一次独立审查中，四份副本有三份在同一秒内完成设备登记与更新。只核对秒级窗口会漏掉未刷新同步时间的实现。构造仅更新 IP 与版本、仍使用首次登记时间的反例后，新增回归在旧检查上未能拒绝该行。

现在更新前等待容器的两个时间源都跨过登记窗口的最后一秒。检查两个窗口不重叠，设备表中的新值严格递增且属于更新窗口。离线测试另覆盖两个时钟短暂不同步、在同一秒内沿用旧值及跨秒后沿用旧值。此等待没有增加业务请求。

兼容单测 425 项、启动适配器单测 13 项通过。用 `--backend both` 重跑，每端两份原版均完成 197 步。SQLite 两份的更新时间均比初值晚 1 秒，MySQL 两份也均晚 1 秒。用例及停服摘要与上表一致。跨秒复测的双端完整报告 SHA-256 为 `a5f0c3ba6fd152babda030bda16d2e90268a0fecd9850e7c5a6b7e00bd64acf0`。

## 差异与尚未验证范围

最终两端双 C 自比均无失败或跳过，64 步历史响应及冻结 SQL 投影均无差异。调试时发现非空正文带有 `Content-Type: text/plain`，已将该头及其位置纳入原文检查。

Rust 候选结果由配套任务记录。本项未验证两个提交入口的 PUT、分块和文件传输、真实桌面同步、长时间缓存到期或外部 Go fileserver，不能单独判定阶段 6 通过。
