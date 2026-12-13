# 阶段 6 · 复测 Unicode 扩展名的完整和区间下载

## 范围与依赖

对照锁定原版 C 的 `server/access-file.c:514–535`。在 #121 内置文件下载回放中增加以开尔文符号 U+212A 作为中间字母的 `mKv` 扩展名，核实 200、206 的类型、名称、正文、统计和原文。另为既有 Web 访问回归失败补充不含敏感信息的运行阶段与副本标识。

复用 [#121 下载回放](06-web-download-fixture.md)与 [Web 访问回放](06-web-access-fixture.md)的隔离方式。准备本机 `seafile-rs-c:6b13248`、`mysql:8.4` 和 Rust 主工作树下的 `repos/seafile-server`。`RUST_ROOT` 指向配套 Rust 工作树，本次 `ci/baseline/c_server.py` 与 [24c20ae0](https://github.com/llwsb001/seafile-server-rs/commit/24c20ae0cd292464b18553bb3410f63cdd7dbc71) 一致。

原版 C、Python 客户端和安装 SQL 锁定到 `6b13248efe65bf743883998050197dd80839843b`。v7 历史清单使用较早的 `fa46d4c43a9a23ff2f70acf92c14e6cb28955664`。只复用冻结的场景和输入，当前运行结果由锁定版本裁决，保留旧样本。

## 验证命令与通过条件

在兼容工作树根目录运行。以下四条回放命令各自执行完整的双 C 自比，不共用运行中的实例。

```sh
RUST_ROOT="$HOME/.codex/worktrees/seaf-rs-baseline-rust-web-download/seafile-server-rs"
OUT=$(mktemp -d)
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
uv run --offline --no-cache python -B tests/web_download_fixture.py --rust-root "$RUST_ROOT" --backend sqlite > "$OUT/download-sqlite.json"
uv run --offline --no-cache python -B tests/web_download_fixture.py --rust-root "$RUST_ROOT" --backend mysql > "$OUT/download-mysql.json"
uv run --offline --no-cache python -B tests/web_access_fixture.py --rust-root "$RUST_ROOT" --backend sqlite > "$OUT/access-sqlite.json"
uv run --offline --no-cache python -B tests/web_access_fixture.py --rust-root "$RUST_ROOT" --backend mysql > "$OUT/access-mysql.json"
```

每端从停写输入还原独立副本，核实服务、客户端、socket、隔离网络和数据库归属。下载另查 HTTP 监听归属。每阶段停服后再交接，检查业务库和对象清单与输入一致。必须同时核对请求、响应原文、解码、步骤顺序及统计消息。保留冻结样本。两份 C 自比通过后，配套任务才可用第三份独立副本对照候选。

## 下载实测

SQLite 和 MySQL 8.4.13 各两份原版均通过。每份 242 步，包括 150 次 RPC 和 92 次 HTTP。造数与身份探测另计。每端造数时三个库的大小均查询一次即收敛，下载统计无额外轮询。`/files/` 有 69 次请求，`/blks/` 有 23 次。共 37 次 200、15 次 206，收到 36 条 `web-file-download` 和 2 条 `link-file-download`。

原版对扩展名调用 `g_utf8_strdown`，`mKv` 转为 `mkv`，命中 `server/access-file.c:138`。`internal` 首启第 89 至 92 步复用既有 `view` 签发值，请求 `GET /files/{view}/a.m%E2%84%AAv`，各自紧跟一次统计查询。两次响应均为 `video/x-matroska`，原文件名保留编码，`Content-Disposition` 均为 `inline;filename*=utf-8''a.m%E2%84%AAv;filename="download"`。

| 新步骤 | HTTP 与正文 | 统计查询 | 校验 ETag 和时间后响应原文 SHA-256 |
| --- | --- | --- | --- |
| `kelvin-full` | 200，25 字节 | `kelvin-full-stats` 返回 25 字节的 `web-file-download` | `7a31680ae358cb99ecb715a647f997febb7ea08b092009bfd14d74aaad0d57b7` |
| `kelvin-range` | `Range: bytes=0-3`，206，正文为前 4 字节，`Content-Range: bytes 0-3/25` | `kelvin-range-stats` 返回空 | `79410460041ba5832ce6a601d8283f3130ba0029d90bffe3539984fc943c1cf4` |

| 分组 | 首启 | 重启 | C 接管 | SQLite、MySQL 分别实测的步骤 SHA-256 |
| --- | ---: | ---: | ---: | --- |
| `internal` | 153 | 9 | 15 | `6b89ae6021a8c135a5646eb3b99f4569a1eea2153e91fd20556a7dda2476feab` |
| `web-token-lifecycle` | 23 | 5 | 0 | `0c97db89150fc580f49f5d91720ea550333c94a929460342c51164810a000269` |
| `web-encrypted-account-scope` | 16 | 8 | 0 | `73ae934f7d0cf8fe2e1ce73f5d3d7eee2f3155e2c197120dc2d4e23a8c8e3efb` |
| `web-token-expiry` | 13 | 0 | 0 | `09754eb54167d6e932120fc2b3dd2b8e8fbe3bacb418785c7ab229603bfeede6` |

两端新增四步的 `replay.digest(cases[88:92])` 均为 `afed5a8e29f885d71e692cac822ecc8937b9998302dc8f2107d518d3aec2d8b5`。全部 242 步按组汇总为 `7911e5583d945c08a5bbb60141f9f86d56c0499760e28b04bd46674df6b2b5f7`。仅从 `internal` 的结果中移除这四步后，`replay.digest(cases[:88] + cases[92:])` 恢复为 `53ba1ed7deb4585174712c16bb3ccd8513591580b4b403be53ab34be27f5ea1e`。同样对四组名称到摘要的映射取摘要，两端均复现 #121 原有 238 步的 `2ddd69638cec5ce0f2f4fa84298f780c7766a5b0cefdf5869713204d942f906c`。

## Web 访问实测与失败记录

2026-12-13 17:50:06（UTC+8）启动上述 `web_access_fixture.py --rust-root "$RUST_ROOT" --backend sqlite` 命令。原版第一份在 `internal` 并发消费检查失败，退出码 1，未进入第二份，没有完整 JSON。标准错误为下列一行，含末尾换行的 UTF-8 文本 SHA-256 为 `12f08ab043d835a401d23513f7223f4550da2444ff3febf44dc9a5dbc1f0fa0c`。

```text
Web 访问双 C 自比未通过，sqlite C1 internal steps consume 8 连接并发消费不符，成功 3，空 5
```

17:52:09（UTC+8）以相同命令在新副本上单独复测 SQLite 一轮，输出另存为 `access-sqlite-independent.json`。本轮 SQLite 与首次 MySQL 的两份原版均各执行 92 步，8 个连接均为 1 次成功、7 次空，随后查询为空。`lifecycle` 44 步、`leading-zero-ttl` 3 步、`env-enabled` 2 步、`internal` 43 步，分组摘要与 [Web 访问原版记录](06-web-access-fixture.md)一致，汇总为 `7106ec5821300038407926fa96b87d0672ab779c0b8d7acf23bb8006644c817f`。v4 的 49 步无历史差异。

首次 SQLite 失败保留，原版并发结果不稳定，原因待确认。诊断只加后端、`C1`、`C2` 或 `candidate`、组名、阶段、步骤和可得的结果计数。保持八个独立客户端、同一屏障、调用次序、结果比较和一次成功的断言，没有自动重试。并发线程抛出异常时仅报告失败步骤，不回显业务数据。

## 输入、产物与未验证范围

| SHA-256 | SQLite | MySQL 8.4.13 |
| --- | --- | --- |
| v2 授权输入 | `6a49cf9db9b7d4c60e5ebbf3e79f24416e650c94f11eb9cf69b4e4be374ec78a` | `984fcc409b5628265c24e777661b87248919db1ae339b88a804e04c05ed278d6` |
| 下载造数后输入 | `319d246cc82dddd738be8d39aedb16c34f277509e2ff7df37ce55aeff13f5509` | `e24753833139edd98dd6ba8a585f2856263a5ef8000b81227e42681b39ec8555` |
| v5 密文副本 | `36a47c3915ed6041e7a7bf005eb271b267531244ef3388e32abc45dd8aa231f7` | `458efcba29ad02a693441958f77f0a1ebdf3c3718c13b4e0364ec670f3182b2c` |
| 下载单端报告 | `3bdf32d39210ab4b234c708404be36459f73da1993ff08c7945dc332cb34ae91` | `415352f14026780c9ec85748b08079a1d6691478504bb0e7ef43ecaa73c32423` |
| Web 访问单端完整报告 | `a054aedb213539536ffefed1c0f17ee605659f16dd61791fd5f0b56f9381a4eb`（独立复测） | `77415d465b9d53cd173c0b7fdc7baa47523c0db7d4a40b836c0ed589e9fdb2a1` |

报告按 `replay.digest(report[backend])` 计算，含本次生成的标识和时间，复测会变化。两端 C 产物 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，原版客户端 `/opt/c-src/python/seafile/rpcclient.py` 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。

兼容单测 394 项、Rust 启动适配器单测 12 项全部通过。负例覆盖错误 MIME、改写原名或备用名、错误正文、重复消费及诊断脱敏。下载与两端完整 Web 访问报告无跳步。未在此验收 Rust 候选、其它 Unicode 映射、外部回调或真实消费者。不能据此判定阶段 6 通过。
