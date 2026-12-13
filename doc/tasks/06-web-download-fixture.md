# 阶段 6 · 为文件及单块下载增加双端原版回放

## 范围与依赖

[回放入口](../../tests/web_download_fixture.py)覆盖内置 `^/files/.*` 和 `^/blks/.*`。从 [v7 下载](../../fixtures/v7/download.json) 取 13 步原版造数和前 34 步签发、下载、解锁请求。从 [v7 鉴权](../../fixtures/v7/auth.json) 取三个 Web 场景的全部请求，含原有的重启步骤和八连接并发请求。保留冻结文件及其历史预期，不运行需要 Seahub 的后十个浏览器步骤。

原版服务、Python 客户端和安装 SQL 锁定到 `6b13248efe65bf743883998050197dd80839843b`。v7 清单记录的是 `fa46d4c43a9a23ff2f70acf92c14e6cb28955664`，本轮结果由同配置、同后端的两份锁定原版实测裁决。准备本机 `seafile-rs-c:6b13248` 与 `mysql:8.4`，Rust 主工作树的 `repos/seafile-server` 需有锁定提交。

将 `RUST_ROOT` 指向配套 Rust 工作树的绝对路径。本次双 C 使用 [24c20ae0](https://github.com/llwsb001/seafile-server-rs/commit/24c20ae0cd292464b18553bb3410f63cdd7dbc71) 的启动配置。原版和 [Rust 适配器](../../environments/rust/read_server.py) 仅在 `web-token-lifecycle` 采用 `download-single` 追加 `worker_threads=1`。`web-token-expiry` 复用 `zip-expiry` 追加 `web_token_expire_time=1`。其它两组均使用默认内置配置。

## 验证命令与通过条件

在兼容工作树根目录运行。第三条命令默认按 SQLite、MySQL 顺序运行，每端各还原两份独立副本。加 `--backend sqlite` 或 `--backend mysql` 可单端排查。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
uv run --offline --no-cache python -B tests/web_download_fixture.py --rust-root "$RUST_ROOT"
```

配套 Rust 验收以 `fixtures=("v2", "v5", "v7")` 导出冻结输入，调用 `run(api, backend, candidate, sql_dir=sql)`。先完成同端双 C 自比，再用第三个独立副本对照候选。候选处理 223 步，主场景末 15 步停服后转交原版。两端分别要求请求与响应、接管顺序、程序及数据库身份、统计、临时输入和停服副作用全部相符。

### 造数、隔离与证据

- `internal` 和 `web-token-expiry` 使用 v2 授权快照。先用锁定 C 按 v7 造数，导入后核对临时文件字节并删除，等待库大小收敛。停服后检查所有者、分支、统计头、虚拟库映射、目录、文件及块 ID。原 12 个库增加一个虚拟库和一个格式 2 加密库。停写副本有 23 个提交、18 个 FS、4 个块。
- `web-token-lifecycle` 和 `web-encrypted-account-scope` 依原场景使用 v2 的身份库与 [v5 密文归档](../../fixtures/v5/encryption-data.tar.gz)。归档 SHA-256 为 `4315bea79b043485ee0887ee1471db2fd45ac9f7a390c445cdd3cd7ebda12cc4`。此副本有 19 个库、29 个提交、19 个 FS、6 个块。逐次验证 `sealed.txt` 的文件 ID，正文按合成明文或原始密文分别核对。
- SQLite 复制目录，MySQL 每份副本使用独立的无外网实例，每组重新还原对应快照。[容器探针](../../tests/web_download_probe.py) 检查程序、配置、环境变量、原版客户端路径与摘要、Unix socket 对端、`127.0.0.1:8082` 监听归属、实际库数及样本文件。签发、查询、下载和读取事件均针对同一服务进程。每次停服导出后重新计算业务库与存储对象清单，要求和输入一致。
- 每次 RPC 仅发送一次，核对原版客户端实际发出的请求、原始响应和同一次调用的客户端解码。签发值先验证格式和唯一性，再替换为别名。跨进程验证旧值时用一次性随机掩码经内存管道传递，前后核对摘要。报告不含实际令牌、口令、密钥或校验器。
- [HTTP 探针](../../tests/web_download_http.py) 比较状态行、响应头顺序与字节、正文及错误换行。单独记录实际请求和响应的 SHA-256。ETag 必须等于签发的文件 ID，校验后按对象别名比较。Last-Modified 和统计事件的时间必须在实际采样窗口内。事件还要核对存储库、用户、消息类型及字节数，之后再替换库 ID 和时间。八条连接只忽略获胜者编号，保留实际状态分布。每阶段末另查统计队列与库事件队列是否为空。

## 双端原版自比实测

兼容单元测试 390 项和 Rust 启动适配 12 项全部通过。每端两份原版各 238 步，包括 148 次 RPC 和 90 次 HTTP 请求。造数、身份检查和轮询单列。三个库各查询一次大小即收敛，本轮没有额外的统计消息轮询。

| 场景 | 首启 | 重启 | C 接管 | 两端分别实测的步骤 SHA-256 |
| --- | ---: | ---: | ---: | --- |
| `internal` | 149 | 9 | 15 | `53ba1ed7deb4585174712c16bb3ccd8513591580b4b403be53ab34be27f5ea1e` |
| `web-token-lifecycle` | 23 | 5 | 0 | `0c97db89150fc580f49f5d91720ea550333c94a929460342c51164810a000269` |
| `web-encrypted-account-scope` | 16 | 8 | 0 | `73ae934f7d0cf8fe2e1ce73f5d3d7eee2f3155e2c197120dc2d4e23a8c8e3efb` |
| `web-token-expiry` | 13 | 0 | 0 | `09754eb54167d6e932120fc2b3dd2b8e8fbe3bacb418785c7ab229603bfeede6` |

| 输入或报告 SHA-256 | SQLite | MySQL 8.4.13 |
| --- | --- | --- |
| v2 授权输入 | `6a49cf9db9b7d4c60e5ebbf3e79f24416e650c94f11eb9cf69b4e4be374ec78a` | `984fcc409b5628265c24e777661b87248919db1ae339b88a804e04c05ed278d6` |
| 本次原版造数后 | `ffb78abf82e7a69e7a199ee4543175d2db32f9877bd88829722e2101286822f3` | `3a72ff6d1816bad709404c9a9a007771168d19f66ad9e99b7749fb5f4a7bbd27` |
| v5 密文副本 | `36a47c3915ed6041e7a7bf005eb271b267531244ef3388e32abc45dd8aa231f7` | `458efcba29ad02a693441958f77f0a1ebdf3c3718c13b4e0364ec670f3182b2c` |
| 本次单端规范 JSON | `b41e9fdc62a44115173f745c4b7d48e958a8c801e5394b5cb74057592fd6ada5` | `1c3fcb9c947db2d2e4835734c6c87d6bab959d81a50f9b67d48fb4f5d435bdde` |

两端的步骤摘要汇总均为 `2ddd69638cec5ce0f2f4fa84298f780c7766a5b0cefdf5869713204d942f906c`。完整报告与造数输入含本次生成的库 ID、密文、时间或实例标识，重跑会变化。C 产物 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，原版客户端 `/opt/c-src/python/seafile/rpcclient.py` 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。

每份请求 `/files/` 67 次、`/blks/` 23 次。其中 36 次 200、14 次 206、6 次 304、11 次 400、16 次 403、5 次 416、1 次 500，另 1 次在观测窗口内保持连接且没有响应。29 次签发、12 次查询，收到 35 条 `web-file-download` 和 2 条 `link-file-download`。

- 普通文件 25 字节，空文件使用全零 ID。9,437,189 字节的大文件在 8 MiB 分块，跨块区间返回 11 字节。普通 HEAD 只返回头，HEAD 加有效区间返回 206 和 4 字节，块 HEAD 返回整块。范围至最后一字节时可上报整份文件大小，跨读取缓冲区的末尾 65,537 字节在本轮没有统计。加密文件忽略 Range，解锁后返回整份明文。
- 重复 Range 取第一项，尾随空格返回 416。链接整文件是附件，区间是内联。逐字核对中文、加号、编码斜杠、引号、反斜杠、空文件名、非 ASCII 扩展名、SVG 沙箱与 Firefox 块文件名。即时条件命中会消费一次性令牌。八连接并发只允许一次 200、七次 403。配置一秒有效期，等待三秒后文件和块均为 403。
- 复用同一连接先下载普通文件再下载块。另在收到大文件头及 512 字节正文后主动重置连接，未观察到统计，后续区间请求仍成功。已锁定的 v5 库可用块令牌下载 48 字节密文，文件令牌解锁后取到 47 字节明文。清除密码、换账号、重启后都重新验证锁定状态。
- 重启及原版接管分别验证旧令牌 RPC 查询为空且 HTTP 返回 403。接管进程重新签发、解锁并实际下载大文件、小文件的内容块和加密文件。每阶段的停服摘要与各自输入一致。

## 异常与尚未验证范围

调试时发现原版启动后临时目录中已有子目录，禁止任何条目的初版断言误报。现按启动时相对路径和文件内容摘要逐步核对，另查造数临时输入是否已清除。最终两端原版自比均无失败、差异或跳过。

有效文件的普通下载令牌用于 `/blks/` 时，原版在一秒观察期内没有给出任何字节，也没有关闭连接。该项记录 `status=null` 并要求完整观察窗口，不能推断更长时间的行为。以目录 ID 签发块令牌则收到 500 和 `(null)\n`。中断仅验证已接收的前缀、统计和后续请求。

Rust 候选对照结果由配套任务记录。未覆盖其它加密版本、磁盘损坏、长时间连接、`/repos/` 和 `/f/` 的 Seahub 回调及真实消费者。本项不能单独判定阶段 6 通过。
