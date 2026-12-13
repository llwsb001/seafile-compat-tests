# 阶段 6 · 补齐依赖 Seahub 回调的内置下载对照

## 范围与依赖

从 v7 的 `download.json` 和 `zip.json` 复用登录文件和分享链接请求。对应 `^/repos/{repo}/files/.*`、`^/f/.*`，仅使用隔离服务容器内的回环地址，复用原版 v7 内部回调约定。

从主工作树旁的 Rust 仓库取得隔离服务运行器、镜像和建表 SQL。补齐本任务的双 C 自比命令和实测记录后再提交验收。

原版 C、Python 客户端和安装 SQL 锁定到 `6b13248efe65bf743883998050197dd80839843b`。v7 历史清单使用较早的 `fa46d4c43a9a23ff2f70acf92c14e6cb28955664`。只复用冻结的场景和输入，当前运行结果由锁定版本裁决，保留旧样本。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
```

逐端运行两份锁定原版，使用原版授权及分享场景，核对回调请求、HTTP 头与正文、下载统计和进程身份。覆盖虚拟库、密文、条件命中、过期与拒绝、目录类型不符和未注册的 `/d/`、重启和交还原版。保留原始样本，区分本地模拟回调和真实 Seahub 集成。报告不展示敏感字段。 再用锁定的 Seahub `62ab79b210c45c77c32f3fc0d7eeaf68c710f5ab` 与独立缓存、数据库实跑登录、请求及权限回调。核对进程、文件内容、拒绝和停写结果，真实联调单独统计。

SQLite 与 MySQL 分别验证。每端从停写输入还原独立副本，先核实两份原版自比。后续用同一批场景对照 Rust 进程。核实服务和客户端身份、实际进程与数据库归属。写入、恢复和清理只能在隔离副本进行，停服后再交接，不能让两个服务端核心同时写一份数据。

报告保留每端输入、产物、步骤和结果的摘要，不写实际令牌、密码、密钥或校验器。将失败、差异、缺项和未验证范围单列，不能凭本项判定阶段 6 通过。

## 本地模拟回调实测

在兼容工作树设置 `RUST_ROOT` 为配套 Rust 工作树的绝对路径。此次使用其 [07ffde57 启动器](https://github.com/llwsb001/seafile-server-rs/commit/07ffde572415eddd991df11ed56a505b7859c89f)，需要本机 `seafile-rs-c:6b13248` 与 `mysql:8.4` 镜像，以及 Rust 主工作树 `repos/seafile-server` 中锁定的原版安装 SQL。

```sh
uv run --offline --no-cache python -B tests/seahub_download_fixture.py --rust-root "$RUST_ROOT" --backend sqlite
uv run --offline --no-cache python -B tests/seahub_download_fixture.py --rust-root "$RUST_ROOT" --backend mysql
```

[回放入口](../../tests/seahub_download_fixture.py) 从 [v7 浏览器下载](../../fixtures/v7/download.json) 取最后 10 步，从 [v7 ZIP 与文件分享](../../fixtures/v7/zip.json) 取全部 7 个 `/f/` 请求。两组各自从 v2 授权快照恢复，分别按已有文件下载和 ZIP 夹具用原版造数并停写。另从 [v5 密文归档](../../fixtures/v5/encryption-data.tar.gz) 恢复第三组。合成凭据和回调仅供本次隔离实例使用。[真实 Seahub 下载联调](06-seahub-live-download.md) 单独记录。

[容器探针](../../tests/seahub_download_probe.py) 核对正在运行的程序、配置、客户端、站点前缀、监听、实际库数和样本文件。只在无外网的临时网络内使用回环，核心监听 8082，模拟回调监听 8000。每次按预定顺序核对回调次数、POST 目标、主机、内部授权、有效期、Cookie、用户代理，以及紧凑 UTF-8 JSON 的字段、顺序和原始字节。报告只保留回调类别、状态和摘要。下载响应按实际 TCP 字节核对，先校验 ETag、时间和存储库归属，再替换动态值比较。每次下载后都检查统计队列，阶段末另查统计和库事件队列。每次停服后重新计算业务库及存储对象摘要。

两端分别实跑两份原版，每份 154 步，含 65 次 HTTP、83 次 `pop_event` 和 6 次解锁。每份的 40 次 `/repos/` 请求产生 31 次文件访问回调，24 次 `/f/` 请求均产生分享回调。另一次 `/d/` 返回 404、空正文，无回调。每份各收到 14 条 `web-file-download` 和 9 条 `link-file-download`。造数、校验进程和数据库身份的调用另计。

| 场景 | SITE_ROOT | 首启 | 重启 | C 接管 | SQLite 与 MySQL 各自实测的步骤 SHA-256 |
| --- | --- | ---: | ---: | ---: | --- |
| `hub-root` | `/` | 69 | 9 | 7 | `eddec3d717828f5fbec239d0b2d7bdf100881c2cc20a2287c9190a2c56ee2037` |
| `hub-nested` | `/seafile/` | 34 | 6 | 4 | `60412cdf102ab0d790147043be1c7d87d56ca5c7a48ba0fe5fd4d55de699283e` |
| `hub-sealed` | `/seafile/` | 11 | 7 | 7 | `13d2183810364897a9bf3226ba51a440d7c9bfd2f6687144d68bac25b6d006c4` |

| 本轮输入及报告 SHA-256 | SQLite | MySQL 8.4.13 |
| --- | --- | --- |
| 下载造数副本 | `f3fcad6e2e22614e3f61753a1378001334890df465d92140973247fb2f39bdc4` | `5b2225439c7fbaf0a0e9a22e7f1fb95743bb32acd8f64fa4c3edfc96bdd4ea4e` |
| 文件分享造数副本 | `c5dbd37c0c143e3093c6da6c72956d7562f717f5a38c51c100d9fafc9ea149c2` | `767b509b7c2a18a552e48308f523e966d92cf981ad62e1eb3c35b24eacbbde70` |
| v5 密文副本 | `36a47c3915ed6041e7a7bf005eb271b267531244ef3388e32abc45dd8aa231f7` | `458efcba29ad02a693441958f77f0a1ebdf3c3718c13b4e0364ec670f3182b2c` |
| 单端 JSON 输出文件 | `18ae682e29a6cdc82ffd5adcaaf086cb75f0a27c318169981a81693fb6f1737b` | `54ba3badcb55e160572ca15e7b7703e013f7e6b1353473c8d7e760bec9d5f55b` |

两端的步骤汇总 SHA-256 均为 `f91e8a879111454ae086aaa3e34912fbab6d54f5866f8d164d2468e2fef232d4`。造数副本和完整报告包含本轮时间、库及容器标识等动态值，重跑摘要会变化。原版 C 产物 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，客户端 `/opt/c-src/python/seafile/rpcclient.py` 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。

- 登录下载与分享分别使用私有和公开的 `no-cache`。条件命中前仍检查访问权限，命中时 304 无 ETag。普通文件跨 8 MiB 分块区间返回 11 字节，虚拟库按来源库统计。加密文件解锁后忽略区间并返回整份明文。重启后需重新解锁，接管后由原版解锁回读。
- `op` 取首项，键忽略大小写，值区分大小写。百分号编码不会还原成操作名或值，分号也能分隔参数。`op=` 返回缺少操作，`op=&op=view` 返回操作非法。无查询串时，带长度的表单 POST 可以触发回调。该次回调给出空正文和 429，原版返回 `429 DERP` 和 `(null)\n`。
- 分享拒绝、过期、缺失和目录类型不匹配分别返回 403、400、404 和 400。另测回调成功却缺少必要字段时的 500、回调 403 空正文以及目录和不存在的文件路径。

最终两端双 C 自比均无失败、差异或跳过，每个进程停服后的摘要均与各自输入一致。兼容单测 412 项、Rust 启动适配单测 13 项通过。Rust 候选对照由配套仓库记录，三组最后共 18 步交还原版。模拟回调不验证真实登录、权限数据变更、外部网络或其他消费者。

另在 SQLite 原版隔离副本观察同一回环站点的相对重定向。回调返回带 `Location` 的 302 或 307 时，均只收到一次 POST，下载端收到 500。此补充探针未入库，未验证 MySQL，未计入 154 步。
