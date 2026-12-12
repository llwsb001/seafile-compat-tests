# 阶段 4 · 首次写入真实文件和 C 接管

## 范围与依赖

在隔离副本上用锁定原版 C `6b13248efe65bf743883998050197dd80839843b` 建立普通未加密 v1 库和初始目录。停止服务，从同一快照分别还原为两份原版和一份可选的 Rust 候选。通过第 20 项 `seafile_post_file` 写入本轮生成的小文件，验证立即可读，停服重启并交给原版 C 回读、续写和再次重启。使用原安装 SQL、原 Python 客户端和原版内置 HTTP 配置。冻结样本保持只读。

依赖 [Rust 回放入口](https://github.com/llwsb001/seafile-server-rs/tree/d70496fe45de26e75cf278e4f672d3272fc45c6d/ci/baseline)、本机 C 镜像、Docker 和 MySQL 8.4。只允许在测试容器临时目录内构造输入文件。写入服务不得同时操作同一份数据。测试不依赖 Go。

## 验收命令与通过条件

在本工作树执行单测，设置 `RUST` 为 Rust 主工作树的绝对路径。双库报告每端一行 JSON，存入临时目录。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
COMPAT="$PWD"
cd "$RUST"
REPORT=$(mktemp -d)/c-replay.jsonl
PYTHONPATH="$COMPAT/tests:$PWD" uv run --offline --no-cache python -B - <<'PY' > "$REPORT"
from ci.baseline import replay
import first_file_fixture
for backend in ("sqlite", "mysql"):
    print(replay.canonical(first_file_fixture.run(replay, backend)), flush=True)
PY
shasum -a 256 "$REPORT"
```

- 每端先以两份 C 核对请求和响应。若提供独立的候选工厂，再验证第三份副本。核实实际二进制、socket 对端、客户端、数据库、启动配置和初始快照。
- 成功写入和失败请求均通过同一次原版客户端调用核对原始响应与解码。验证目标目录项、文件大小与内容，检查失败后原分支和可见目录。停服和重启分阶段记录。
- 逐字复算提交、FS 和块 ID。检查原始提交描述、父链、路径、块顺序和文件摘要。随机库 ID、创建时间、依赖时间的对象必须验证引用和计算关系。检查即时发布的分支和摘要，另等到统计收敛。验证接管与续写确实基于候选产出的对象。
- 分端列出结果、版本和未验证项。C 自比只证明测试基线，Rust 业务交接由对应候选再次验证。并发冲突、故障注入、加密和虚拟库另验。

## 执行细节

[主夹具](../../tests/first_file_fixture.py) 默认从 Rust 主工作树的 `repos/seafile-server` 读取指定提交的安装 SQL。可用 `sql_dir` 指定已导出的对应后端 SQL 目录，两种入口都检查摘要。SQLite 初始化原来的五个数据库文件，MySQL 使用独立容器和两个逻辑库。原版默认模板就绪后创建普通库、`/docs` 和 14 字节的 `z-已有.txt`，等待统计收敛，停服后保存快照。

每份副本有四个独立进程，分别负责首次写入、重启、C 接管续写和 C 再次重启。上一进程停服导出后，下一进程使用刚导出的数据。提供 `run(replay, backend, candidate)` 时，先要求两份 C 自比通过，再从原始快照恢复第三份。工厂 `candidate(root, db)` 只用于第三份的前两个进程，返回与 [Rust 运行器](../../environments/rust/read_server.py) 相同的上下文管理器。必须核实候选路径、摘要、原版客户端镜像和对应的隔离网络。

- [容器探针](../../tests/first_file_probe.py) 在容器内新建临时输入。每个请求经原 Python 客户端发送一次，在同一次调用中取得原始响应和解码值。先验证缺输入、非法库 ID、非法文件名和空用户分别返回 `-1`、错误码 `503` 及各自的错误消息。每次失败后核对数据库、原目录和待写路径。
- 写入 `/docs/首次 写入.txt` 后立即取 `Branch.master` 和 `RepoInfo`，读取提交、目录、文件 ID、大小和块序列。容量与文件数只允许同处旧版或新版，最多等待 30 秒，再核对库摘要和容量 RPC。原版接管后先回读已有文件，再向同一目录写入 17 字节的 `a-C.txt`。
- [对象检查](../../tests/first_file_objects.py) 只从本次调用的时间窗中取得秒值。按 C 排序和编码从已知内容独立推导文件、目录和提交，检查父链和历史对象。停服后复算解压原文和块的 SHA-1，逐字核对提交、FS 原文和块内容，检查系统模板不变。MySQL 首次还原会让 `mysqldump` 显式写出列的 `CHARACTER SET utf8mb4`，仅在相同的 `utf8mb4_general_ci` 列声明中统一此写法。
- 报告的 `cases` 保存核对动态字段后的请求、响应和解码摘要，`instances[].phases` 保留每轮未替代字段前的调用摘要、对象清单摘要、分支与父提交。随机库 ID 和创建时间每轮生成，报告摘要只对应本次运行。

## 本轮结果

Rust 主工作树 `6992aa98073bc64a9c1b082d368a6cce6dcd81a7` 的回放入口与上述依赖相同。Python 3.15.2 下 `tests` 的 100 项和 `environments/rust` 的 7 项均通过，其中包含 [12 项首文件单测](../../tests/test_first_file_fixture.py)。

| 后端 | 同快照双 C 结果 | 首写、续写返回后第一次观察统计 | 本次每份 83 次调用的对照 SHA-256 |
| --- | --- | --- | --- |
| SQLite | 两份一致，重启与 C 接管通过 | 两份均先见旧值，随后追上新提交 | `1bbf7e3a8eb0d03e3db37b1367f43b44e69eab51b1d6f8bbd065deb08198939e` |
| MySQL 8.4.13 | 两份一致，重启与 C 接管通过 | 两份均已追上新提交 | `76d89a4fe9c2e2261fcb19a23c41ab07f777bf65e64a227f6167b1f59c452c79` |

每端另有 14 次造数调用。各副本均观察到 4 个预期错误和 79 个成功响应。统计从 1 文件 14 字节增至 2 文件 283 字节，再到 3 文件 300 字节。第一次新增的 269 字节文件 ID 为 `7f8f8b191b36484f6bb7f3a959163694b8dfaeff`，块 ID 为 `05689debc78b3996c7f4718d2a2bb017258242dd`，内容 SHA-256 为 `c4d0d066b19cab1cdbf7bf347523efc312df3fecf9b14bd208ba22f887009cf8`。最终普通库有 5 个提交、10 个 FS 对象和 3 个块，另有系统模板的 1 个提交。

- 原版镜像 `seafile-rs-c:6b13248` 的 SHA-256 为 `d0a09ed3854996b258327ad1a6f1a380a4e1a6bc898f4d80f30059637cd06576`，构建参数为 `--prefix=/opt/c --disable-static --disable-fuse`。运行产物 `/opt/c/bin/seaf-server` 的 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`。
- 原版客户端 `/opt/c-src/python/seafile/rpcclient.py` 的 SHA-256 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。本轮双库 JSONL 报告 SHA-256 为 `9d904b503cb72e3600d0e22111a19a5e455b2e9b084bd0b1c10052eb98a93623`。

**未验证**　两端均未运行真实 Rust 候选。候选顺序和交接有单测，真实 C → Rust → C 写入仍需对应产物另验。本轮每个文件只有一个块，未覆盖多块、并发冲突、故障注入、事件、加密库和虚拟库，不能据此判定阶段 4 通过。
