# 阶段 6 · 用原版回放目录及多选 ZIP 的完整生命周期

## 范围与依赖

[回放入口](../../tests/zip_tasks_fixture.py)复用冻结的 v2 授权快照和 [v7 ZIP 输入](../../fixtures/v7/zip.json)。原版服务、Python 客户端和 MySQL 安装 SQL 锁定到 `6b13248efe65bf743883998050197dd80839843b`。v7 清单指向早期版本 `fa46d4c43a9a23ff2f70acf92c14e6cb28955664`。保留原有预期文件和旧回放，本次由同端两份锁定原版的运行结果裁决。

要求本地有 `seafile-rs-c:6b13248` 和 `mysql:8.4` 镜像。将 `RUST_ROOT` 指向配套 Rust 工作树的绝对路径。其 `ci/baseline/c_server.py` 需支持 `zip-expiry`、`zip-size-limit` 和 `zip-windows-encoding`。原版检出位于 Rust 主工作树的 `repos/seafile-server`。MySQL 安装 SQL 由 Git 读取锁定提交并校验。兼容仓库的 [Rust 适配器](../../environments/rust/read_server.py)只接受相同的三个固定配置和原有枚举。

## 验证命令

本次使用的三个原版启动配置见 [Rust 仓库的独立提交 0f23f0c8](https://github.com/llwsb001/seafile-server-rs/commit/0f23f0c801e0b17860756efb6444596bffac42e1)。该提交可单独复现双 C 验证，Rust 候选验证由配套任务另外执行。

在兼容工作树根目录执行。第三条命令默认逐端运行两份原版，可加 `--backend sqlite` 或 `--backend mysql` 单端排查。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
uv run --offline --no-cache python -B tests/zip_tasks_fixture.py --rust-root "$RUST_ROOT"
```

Rust 仓库的 `ci/baseline/check_zip_tasks.py` 用同一入口 `run(api, backend, candidate, sql_dir=sql)` 依次还原两份原版和第三份候选。主场景前两段由候选执行，停服导出后交回原版。其它五组各由候选执行一段。验收要求所有步骤、实际进程、消息、业务库和对象均通过检查。

## 输入、隔离与证据

每端先在独立原版进程执行 17 步造数，分别捕获普通目录、加入超限文件后的目录和格式 2 加密目录。普通目录 ZIP 仍用加入超限文件之前的树。另在库根写入确定的 262,145 字节文件，用于验证跨 64 KiB 缓冲区的传输。停服后核对所有者、master、统计、提交、FS 和块。快照有 28 个提交、33 个 FS 和 5 个块。库 ID、提交时间和密文会变化，校验本次造数和副本间的引用关系与摘要。

[容器探针](../../tests/zip_tasks_probe.py)核对原版客户端路径及摘要、配置、环境开关、Unix socket 对端、HTTP 监听归属、库数和实际目录 ID。SQLite 每组复制目录，MySQL 每份用独立无外网实例，每组恢复同端快照。每次停服核对全量业务库和对象清单。从上一个进程传递的真实签发值仅用于检查重启及接管失效，临时文件权限为 0600。报告保留别名和 SHA-256，核实同批所有签发值均不同。

每次 RPC 用原版客户端发送一次，核对实际请求以及同一次调用的原文和解码。额外查询单列在 `polls`。HTTP 直接读取 TCP 至关闭，包括 HEAD 正文、状态行、头顺序与错误正文。[归档检查](../../tests/zip_tasks_archive.py)先等到临时 ZIP 的目录结构可读，再核对返回字节与临时文件相等。逐项核对名称原始字节、顺序、文件与目录、权限、长度、CRC 和解压内容。保留原始包和响应摘要。比较时仅替换经验证的 ZIP 本地头及中央目录中的 DOS 和 `0x5455` 时间、Last-Modified、多选文件名日期、事件中的时间及库别名、签发响应中的动态值。压缩流和其它元数据照原字节比较。

## 双端原版自比实测

本地单元测试 373 项、Rust 启动适配 12 项均通过。每端每份 150 个固定步骤，含 126 次 RPC 和 24 次 HTTP。每份的 HTTP 状态为 9 次 200、5 次 304、1 次 400、5 次 403、4 次 500。启动探测、造数、等待轮询另计。

| 组别 | 每份步骤 | SQLite 与 MySQL 分别实测的相同步骤 SHA-256 |
| --- | ---: | --- |
| `internal` | 103 | `901445c1888e0cdd11c7535246b3a0335cf0f325d39899f1437a3380717f3daf` |
| `lifecycle` | 21 | `fda7dc8c75e2c177c48cec48d2f855f5e9374bb2f8273233a2ef590c8bbf1ad6` |
| `zip-encrypted` | 9 | `8c54b166fdf0afbb813978c0993c769cfb3427fd452392d5d7767b6bbf331acc` |
| `zip-expiry` | 6 | `71e99719c0acd7d6093a09932ec2c7f821af961ddb84f792fd5a35c6bd27105f` |
| `zip-size-limit` | 6 | `9f95a5e6e949ab2536eb8e8fc39938612e61259b551c90505245315eebdabbd0` |
| `zip-windows-encoding` | 5 | `a6b609eeefb908934ef5566229ebb30565e1cf2f5027b7f3ee6e072e96dd88a1` |

| 后端 | v2 输入 SHA-256 | 本次造数后停写输入 SHA-256 | 两份额外轮询次数 | 本次完整报告 SHA-256 |
| --- | --- | --- | --- | --- |
| SQLite | `6a49cf9db9b7d4c60e5ebbf3e79f24416e650c94f11eb9cf69b4e4be374ec78a` | `202e367b0b096e6b12c76644b86b6b9561909c80c360ddba965a8cb21cdcc44a` | 19、19 | `1001158af31dffb9b849d1ae081a0806fb6533b394a529ecd37eaff36a835443` |
| MySQL 8.4.13 | `984fcc409b5628265c24e777661b87248919db1ae339b88a804e04c05ed278d6` | `d1fdbdf425d3189410455f3beb49f77e7afddffccef3bc9c36152dfd2eee062e` | 17、16 | `5a2a5a8463aeb48e49e2f516508018ceb1b736a193ba97f9a2b86ef5a22a3727` |

本次两端各自的分组摘要汇总为 `8126013f33f460fd7eaeab69367490b4fa70c30a80cdd7000c617a4b2769b021`。完整报告按每端 JSON 的规范序列化计算，包含容器、实际时间与动态值摘要。C 产物 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，原版客户端 `/opt/c-src/python/seafile/rpcclient.py` 的 SHA-256 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。

- 主场景首启、重启、原版接管分别为 88、6、9 步。四种操作均有实际下载。目录 ZIP 为 751 字节，多选 695 字节，流式样本 262,407 字节。多选保留倒序，两个同名文件分别为 `same.txt` 和 `same (1).txt`。目录权限 0755，文件权限 0644。HEAD 加 Range 仍收到整包。每次成功下载只产生一条匹配库、用户、类型和压缩长度的 `seaf_server.stats`，普通和链接操作分别上报 `web-file-download` 与 `link-file-download`。
- 错误路径返回 400，其后的正确路径仍可下载。一次性令牌再次使用为 403，可复用令牌在归档删除后再次访问为 500。条件请求返回 304 并清掉进度和 ZIP。完成后取消，查询一次得到取消终态再查为空。重启、接管各自验证前一进程的进度已空、下载为 403，最后由原版重新签发并完整下载。
- 在隔离容器中对第二个文件的内容块持有 Linux 文件租约。前五个任务各停在 1/3，独立的第六个任务仍为 0/1，只有五份临时归档。取消第一个任务，放开租约并确认六个文件均已关闭。第一个任务最终为 2/3 且已取消，取回后进度和文件消失。其余四个目录任务均完成并通过条件请求清理，第六个任务成功下载。
- 未解锁的加密库返回 `internal error`，解锁后得到 216 字节的 ZIP，解压为输入明文。配置 1 MB 限制后超限返回 `size too large`。两类失败只可取一次。Windows 编码组实际收到 729 字节的 GBK 归档。令牌有效期为一秒时，等待 2.1 秒下载为 403，进度与 ZIP 仍保留。外部模式不监听内置 HTTP，四类签发均不启动任务。

## 异常与尚未验证范围

早期集成中有一次原版 HTTP 时间窗口断言失败。在同一镜像连续观察六个整秒边界，Python 高精度实时时钟跨秒后约 1.5 毫秒内，glibc `time(NULL)` 仍可能返回前一秒。改为在请求前后分别采两种时钟，保留原始读数，只允许本次观测覆盖的秒。另用单元测试拒绝两种时钟都未覆盖的时间。

本轮原版自比无失败、差异或跳过。Rust 候选结果由配套任务记录。尚未实跑五小时进度过期与每日扫描、客户端中途断连、磁盘写满、损坏块及其它加密版本。此处验证任务和令牌在进程切换后失效，未判定重启前残留临时文件的长期清理。v7 的 `/f/` 分享请求需要 Seahub，未纳入本项。阶段 6 仍需另验其它路由及真实消费者。
