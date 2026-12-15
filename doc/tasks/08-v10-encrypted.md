# 阶段 8 · 发行包加密库与原版接管

## 范围和依赖

对照 [v10 组合验收](../../fixtures/v10/README.md) 和 [加密流程](../../tests/check_sqlite_v10.py)，保留冻结输入。在 SQLite、MySQL 8.4 分别还原同一后端的停写快照，先跑两份独立原版 C 自比，再跑一份安装后的 Rust 发行包。每份都要重启同版核心，再停服运行锁定 C 的只读 fsck，最后让原版 C 接管同一份最新数据并续写。仅在无外网、无宿主挂载的临时实例使用回环、合成账号和文件。

原版 C、SQL 和 Python 客户端锁定到 `6b13248efe65bf743883998050197dd80839843b`，Seahub 锁定到 `62ab79b210c45c77c32f3fc0d7eeaf68c710f5ab`，桌面客户端锁定到 `5826a1330038420204ddde57973f575cff9184ea`。按[双机同步任务](06-two-client-fixture.md)准备同步消费者镜像。Rust 主工作树 `SERVER_REPO` 提供启动器和安装工具，`CANDIDATE` 是 `5d2237c201934bb576ff06ed1a2b51fa31cb69a3` 的 Linux 发行包目录，归档 SHA-256 为 `279cb259f79179397a533cebe3b4706e1d899e8628018970d05693654b2533ed`。

## 验证命令与通过条件

```sh
unset ENABLE_NOTIFICATION_SERVER INNER_NOTIFICATION_SERVER_URL JWT_PRIVATE_KEY PYTHONPATH
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -I tests/v10_encrypted_fixture.py --server-repo "$SERVER_REPO" --candidate "$CANDIDATE"
```

- 使用真实 Seahub 接受客户端生成的加密格式 2 建库材料，核对新库、重复建库、库主与普通用户权限、拒绝时的分支和对象。
- 用锁定桌面客户端以原口令克隆并写入多块文件。通过 Seahub 改密，检查新口令重新克隆及读取已有和新增文件。按 v10 的原版流程执行，不要求 Go 专有的旧客户端改密后继续写入。
- 迁移口令摘要至 PBKDF2-SHA256，核对原始密文块、文件 ID、父链、旧同步记录撤销和统计。格式 1 的已确认保护例外不在本次操作范围。
- 重启、原版检查和接管后逐项核实实际进程、数据库、提交、文件内容和权限，最终由 C 解锁、续写、读回。比较两份原版与候选结果时保留可核对的动态值关系，报告不得含口令、令牌或原始密钥。分后端列出结果和待确认项，本专项不单独判定阶段通过。

## 回放边界

[启动器](../../tests/v10_encrypted_fixture.py)使用兼容仓库 `7bbb43edbe2dc06a84a7b8d8ec063b890f8d26a9` 已有的同步消费者镜像、v2 `granted` 停写副本和双端连接检查。原版容器启动器从 Rust 提交 `07ffde572415eddd991df11ed56a505b7859c89f` 导出。安装与 fsck 探针从本次发行提交导出。SQLite 还原冻结数据。MySQL 使用锁定原版 SQL 创建同端快照，每份副本独占一个 MySQL 实例。按后端传入 `--backend sqlite`、`--backend mysql` 可单独复验。默认顺序执行两端，每端仅在 C 自比通过后运行候选，标准输出是脱敏 JSON。下列复验从兼容仓库根目录执行，另需设置空证据目录 `OUT`。

```sh
unset ENABLE_NOTIFICATION_SERVER INNER_NOTIFICATION_SERVER_URL JWT_PRIVATE_KEY PYTHONPATH
export TMPDIR="$(mktemp -d "$SERVER_REPO/target/enc.XXXXXX")"
export TMP="$TMPDIR" TEMP="$TMPDIR"
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
for backend in sqlite mysql
do
    uv run --offline --no-cache python -B -I tests/v10_encrypted_fixture.py \
      --server-repo "$SERVER_REPO" --candidate "$CANDIDATE" --backend "$backend" \
      > "$OUT/$backend-4.json" || exit 1
done
```

[真实业务探针](../../tests/v10_encrypted_probe.py)每次使用重新启动的 Seahub 和 Redis，Seahub 自身的数据库是独立 SQLite。核心和账号分别使用本轮指定后端。原版 Python 客户端生成合成建库材料，库主经 Seahub 提交材料。两次桌面登录均为同一库主。沿用双客户端夹具的设备名 `owner`、`reader`，两个原版 daemon 使用完全独立的配置、数据库、工作区和 socket。仅在临时回环转发 `/seafhttp/`，代理未配置通知，通知探活返回 404。只调用原进程和公开业务入口。

**核对监听归属**　建库与改密、摘要迁移、同版重启、原版接管和原版再次重启共五个阶段。每阶段在启动消费者前和它们退出后分别运行锁定启动器的 `c_identity.listeners`。逐次用核心进程持有的 socket inode 核对 `/tmp/seaf/seafile-data/seafile.sock` 和 TCP 监听清单，要求 TCP 仅监听 `127.0.0.1:8082`。报告在每阶段的 `listeners.before` 与 `listeners.after` 保存实际 PID、从 `/proc/<pid>/exe` 读取的路径与 SHA-256，以及核验通过的 RPC 路径和 HTTP 地址。宿主逐项对照本次启动的核心身份。缺失任一时点的证据、进程不符、监听地址或端口错误均失败。

| 检查点 | 实测结果 |
| --- | --- |
| 建库与传输 | 格式 2 建库返回 200，重复库 ID 返回 500，原分支不变。第一台设备以原口令克隆空库，写入 `sealed.txt` 共 11,468,800 字节，实际上传两块密文，分别为 10,485,776 和 983,056 字节 |
| 改密与重克隆 | 原口令填错返回 403，分支与文件不变。正常改密返回 200，原口令再解锁返回 400。核对三次拒绝的内容类型与正文摘要。新口令可用，网页续写 `after-password.txt` 的 32 字节。第二台设备用新口令重克隆，下载三个块，核对两个文件的明文 SHA-256 |
| 摘要迁移 | 迁移前 `RepoUserToken` 有 3 条，`RepoTokenPeerInfo` 有 2 条，逐项核对两台桌面的设备和授权归属。原版 Python 调用迁移到 `pbkdf2_sha256`、参数 `2000`，原始响应为 `{"ret":0}`，两表清空。原始密文和文件 ID 保留，`Branch` 改为摘要提交，`RepoSize` 继续指向上一次写入文件的提交 |
| 重启与检查 | 新进程的库口令缓存为空。重新解锁后经 Seahub 检查目录、下载和权限。停服后对这份加密库运行 `seaf-fsck -s`，核对实际程序、三条诊断、退出码 0、源目录和数据库不变。MySQL 额外核对恰好一次业务连接 |
| 原版接管 | C 在同一份最新数据上先读回两个文件，再经网页新增 `c-continued.txt` 的 61 字节。再次重启 C，以新口令解锁并下载三个文件，共 11,468,893 字节。库主为 `rw`，未分享用户的 RPC 权限为空，网页返回 403 |

[独立断言](../../tests/v10_encrypted_objects.py)逐个复算原始块、文件、目录和提交 ID，核对六次提交的父链、作者、加密字段和原始字节。每份副本新增 6 个提交、6 个 FS 对象、4 个块。核对旧对象、全表、主键、模式与 MySQL 自增计数，含桌面同步后已消费的 `LastGCID`。一次桌面写入产生的随机密文在不同副本间单独核实，在同一副本的改密、重克隆、摘要升级、重启、接管与续写之间逐块对照。原版浅检查只检查对象存在性，另由夹具复算原始对象，并独立通过网页与重克隆验证解密。

## 2026-12-15 本机结果

兼容测试 558 项、构建环境测试 20 项通过。SQLite 和 MySQL 8.4.13 分别完成两份锁定 C 自比和一份安装后 Rust 核心对照，均未观察到本流程的候选业务差异。

首次及监听复验时，六份副本上两台桌面分别发出 16、9 次同步请求。每次都按实际连接归属、请求种类和状态核实。重启与接管后重新启动独立 Seahub，通过临时账号登录。原始密钥、口令、同步授权和带授权的 URL 均不进入报告。

**重克隆完成后的协议协商**　独立复验 `c7e43c5` 时，SQLite 第一份原版通过，第二份原版在桌面请求计数处失败。旧断言未记录具体差异，首次失败原因待确认。

随后在锁定的 SQLite 原版和桌面客户端上单独延长 1.2 秒观察。设备 `reader` 的克隆任务已完成，本地两条分支和两个文件的摘要均正确，已记录 9 次请求。之后又出现 1 次成功的 `GET protocol-version`。观察报告 SHA-256 为 `ed43f273a8b3bb6d5dbd1c0dcb903c72e8b4f98b2941f7010c737c89a7a82a7b`。用这份记录重放，旧断言拒绝，修正后的断言通过。锁定桌面源码 `daemon/sync-mgr.c:2699–2709` 显示，已有库进入 HTTP 同步调度时也会检查协议。

现按顺序核对重克隆的初次协议协商、读取 HEAD、下载许可、提交、FS 列表、打包请求和三次取块。只在上述 9 次全部成功后，允许末尾再出现一次成功的协议协商，其他顺序和数量均拒绝。上传设备在首次克隆后可轮询，其他请求按顺序核对。所有请求均须返回 200。失败时仅汇总已知方法、路由名、状态码和数量，不输出端口、原始路径、查询参数或头。正式回放未增加固定等待。

| 输入或证据 | SHA-256 |
| --- | --- |
| Linux ARM64 消费者镜像 | `81d72fc00143afefbeb5394f52233553f84d03f5162df1f63ae0c9449b22341a` |
| 原版 C 核心 | `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202` |
| 原版 Python 客户端 | `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52` |
| 原版桌面客户端 | `f2845cbe0a947a88edae1663a9550aa84fd18da48f37beaa5803955326fecc5d` |
| 原版 seaf-fsck | `5f32e01fb0f98cdc64d287b206d53e8d0d8c41ebcb794c08bf4e8e1bfbc7ed11` |
| 发行包中的 Rust 核心 | `3f76d276dc91c3f3ae395b7a9fa33832adf4eaac30d39e4eb883536dbb2d84f8` |
| SQLite 输入 | `8240b3db01feaae1601762a699b09c55d920ba29e5e5873559555d8527e6b0be` |
| MySQL 输入 | `a5c51b7f20fae718b3111ab7ad974d8b1e32abfd678929b8a15ab242b2022ab0` |
| 首次验收 SQLite 报告（未逐阶段核对监听） | `e32663784be020421e842d651eb2d5b8b3f29eda3b5b14ab81f6e04ac3587fc9` |
| 首次验收 MySQL 报告（未逐阶段核对监听） | `46e8a0868ceb5d77ea58bc19e08a9c0ffa5b25ad2da24cac3d4b0f419ebdda45` |
| SQLite 三份副本报告，含监听归属 | `103cb85f86ba3828e9d1764c839c7ee0951ab0a225599907f5fc8ffed913bb5a` |
| MySQL 三份副本报告，含监听归属 | `106f1a4b6600dede6a5be4b4bc2e3222645fe773af2cbe8d68edf2bad6dcba97` |
| SQLite 修正重克隆断言后正式复验 | `d112720527441c39d7e78664fd05b24a317d1af15cfb004c2c41f55684cfb9e7` |
| MySQL 修正重克隆断言后正式复验 | `b425ba5e35c209848afe72db1cb20a0f198e1724814f1207ab284722e4bedf81` |

**修正后复验**　六份正式副本上，上传和重克隆设备分别记录 16 次和 9 次请求，均通过。额外的第 10 次请求只在上述原版延时观察中出现。修正后的两端业务结果与上次监听复验一致，60 份监听证据也已逐条核实。

**监听复验**　单独核对配置和程序路径无法确认内置 HTTP 的监听归属。本次保留首次报告后，在两端分别重新运行完整流程。共 24 次核心启动，每端 3 份副本各 5 个阶段，每阶段前后各核对 1 次，共 60 次均符合预期。从新报告复核每条记录与对应启动进程、Seahub RPC 对端及二进制摘要，两个后端的业务比对结果均与各自首次报告相同。

**调试记录**　重复库 ID 的原版响应为 HTML 500，改密失败与旧口令解锁失败均为 JSON。首版探针把三者都限定为 JSON，现已按真实结果分别核对。MySQL 停服导出只含 `storage`，原版 `server/gc/seafile-session.c:51` 要求 `tmpfiles` 存在。初次检查退出 1，现仅在检查副本补齐空目录，随后核对整棵树不变。最终两端按上述命令分别复跑，并从落盘报告重验三份副本和桌面请求。

**待确认**　此项只覆盖加密格式 2、两次独立克隆和当前回环配置。未运行改密前已克隆的设备在改密后继续写入的 Go 专项，未验证其他加密版本、真实生产安装或通知服务联动。
