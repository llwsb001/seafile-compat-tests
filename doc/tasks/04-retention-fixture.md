# 阶段 4 · 冻结历史保留与库状态的双库对照

## 范围与依赖

[夹具](../../tests/retention_fixture.py)在 v2 `granted` 快照上运行 [v8 历史保留](../../fixtures/v8/history-retention.json)全部 59 步，补充库状态、缺失库、虚拟库、错误、重启及接管用例。保留原始请求、预期文件和提交归档，载入前校验 SHA-256，在独立副本中复算新增的 7 个提交 ID。

原版 C、MySQL 安装 SQL 和 Python 客户端锁定 `6b13248efe65bf743883998050197dd80839843b`。SQLite 直接复制 v2 的 5 个冻结数据库。MySQL 用原版脚本初始化两库，移入 v2 同一批合成业务行后导出快照。使用 [Rust 侧回放工具](https://github.com/llwsb001/seafile-server-rs/tree/5faf9d5debab095900182a403e8444d0eccf5439/ci/baseline)和本机原版镜像，C 与候选的启动适配器均只为本组新增精确的 `[history]\nkeep_days = 0` 追加配置，不含尾换行。

## 验证命令与通过条件

设置 `RUST` 为上述 Rust 工作树的绝对路径。在本兼容仓库根目录运行。命令只在临时目录创建数据，输出每端独立的回放证据。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
PYTHONPATH="tests:$RUST/ci/baseline" uv run --offline --no-cache python -B - <<'PY'
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import build_c, replay, retention_fixture

with TemporaryDirectory() as tmp:
    sql = Path(tmp)
    for name in ("ccnet", "seafile"):
        (sql / f"{name}.sql").write_bytes(subprocess.check_output([
            "git", "-C", build_c.main_root() / "repos/seafile-server", "show",
            f"{build_c.REVISION}:scripts/sql/mysql/{name}.sql",
        ]))
    for backend in ("sqlite", "mysql"):
        result = retention_fixture.run(replay, backend, sql_dir=sql)
        print(replay.canonical(result), flush=True)
PY
```

`run(replay, backend, candidate=None, *, sql_dir=None)` 在每个后端先从同一停写快照恢复两份独立副本。五组原版自比通过且提供 `candidate(root, db, *, config_append)` 时，第三份才启动候选并重启。后两阶段均由原版 C 执行。每组每次先停服导出，再交下一个进程。MySQL 每份副本使用独立沙箱，各组开始前重置到同一快照，组内四个进程依次使用同一实例。

| 场景 | 冻结步数 | 首次启动 | 重启 | C 接管 | C 再次重启 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `merge-and-limits` | 37 | 55 | 4 | 8 | 4 |
| `cleanup-and-handoff` | 13 | 13 | 4 | 9 | 4 |
| `configured-default` | 4 | 4 | 4 | 8 | 4 |
| `legacy-null-cutoff` | 1 | 1 | 4 | 8 | 4 |
| `sqlite-write-errors` | 4 | 5 | 4 | 8 | 4 |
| 合计 | 59 | 78 | 20 | 41 | 20 |

[容器探针](../../tests/retention_probe.py)核对实际可执行文件、配置、客户端摘要及 socket 对端。每步只调用一次原版 Python 方法，核对发出的请求、响应原始字节及解码。逐步读取 `RepoHistoryLimit`、`RepoValidSince`、`RepoInfo`、`Repo`、`Branch`、`RepoHead`、`VirtualRepo` 的全部业务列和主键。停服后另核对其他表、模式、MySQL 自增计数与整个对象目录。报告按组记录步骤摘要、进程、输入及各阶段停服状态。只有已通过调用时间窗校验的清理时间在跨副本比对时按步骤名归一，原始秒值保留在 `instances[].clocks`。

## 双库实测

夹具代码 `541813e8e714242781076069b6e9cdf2fef1861d`。Python 3.15.2 运行 `tests` 的 140 项和 `environments/rust` 的 8 项均通过，含 [12 项专项测试](../../tests/test_retention_fixture.py)及精确配置测试。另实跑 SQLite 的 `candidate=replay.CServer` 负对照，两个 C 副本通过后，第三份在发请求前因实例身份不符被拒绝。

| 后端 | 每份原版调用及写请求 | 重启、接管续写和再次重启 | 本轮完整 JSON 含尾换行 SHA-256 |
| --- | --- | --- | --- |
| SQLite | 159 次，含 64 次写请求 | 两份一致 | `74c8cd3b3387f69e4db2cf71c4ac923c5c476b894dd9a94025e277e4afcfef9b` |
| MySQL 8.4.13 | 159 次，含 64 次写请求 | 两份一致 | `1aef62b72153fa219b33d0f3d624177b1523dffdabd5d5495d5806f14840dadc` |

两端各自自比通过。本轮两端的 `replay.digest({k: v["cases"] for k, v in result["profiles"].items()})` 相同，均为 `e09924a78198d65c98f05c1f45955d815412cbc1f71311bfbeb0bc5f1efd083b`。每次停服导出的 23 个提交及 7 个目录对象字节均未变，存储清单 SHA-256 为 `9e3e8a5da4dc00787c2afaa59d4531d7c738b72d9048c765d9788d0902a5944a`。完整报告含动态时间和实例标识，每轮摘要会变化。

| 方法 | 接管前调用数 | 两端原版实测 |
| --- | ---: | --- |
| 103 `clean_up_repo_history` | 11 | 非正天数推进到各自 head 的提交时间。保留一天时，普通库和虚拟库写入秒值加 86400 均落在本次调用起止秒之间。更强截止点保留原值和主键。无库、无效 ID、空 ID 均报 503。 |
| 120 `set_repo_status` | 11 | 仅接受状态 0 和 1。变更原库同步四个虚拟库，单改虚拟库时只改自身行，回读优先原库状态。缺库和缺 `RepoInfo` 时返回 0 且不补行。 |
| 132 `set_repo_history_limit` | 12 | 负天数按原值写入，读取为 -1。虚拟库继承原库，写入成功但不落行。合法的缺失库 ID 可写，无效和空 ID 报 503。 |
| 134 `set_repo_valid_since` | 10 | 普通库和虚拟库独立更新，可降低截止点。保留 64 位秒值、孤立库、旧式字符串 ID 及两条 NULL 键记录。 |

接管前另有 54 次读取，含合并双亲顺序、共同祖先去重、负数和溢出分页、等时边界、天数溢出、全局默认值、SQL NULL 截止点以及显式读取旧提交。清理后仍可读恢复所需双亲，原版接管解除截止点后能遍历全部五个普通库提交。

两端均运行 `sqlite-write-errors`。SQLite 使用冻结拒写触发器并补充状态拒写，MySQL 在专属沙箱安装对应的 `SIGNAL` 触发器。策略与清理失败分别报 504 和 500，直接写截止点及状态失败均直接返回 -1。失败后数据库及可见历史保持原样，重启检查后停服移除触发器，确认原有模式和业务数据无变化。每组 C 接管都重新写入四项并再次重启回读。

原版镜像 `seafile-rs-c:6b13248` 的 SHA-256 为 `d0a09ed3854996b258327ad1a6f1a380a4e1a6bc898f4d80f30059637cd06576`，构建参数为 `--prefix=/opt/c --disable-static --disable-fuse`。`/opt/c/bin/seaf-server` 的 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，实际加载的 `/opt/c-src/python/seafile/rpcclient.py` 的 SHA-256 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。

**待确认**　本任务仅记录两端 C 自比。真实 Rust 候选的 98 次调用及其后 C 接管的 61 次调用由 Rust 侧单独验收。未运行物理 GC 或并发写入，不能据此判定阶段 4 通过。
