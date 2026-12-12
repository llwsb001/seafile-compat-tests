# 阶段 3 · 普通库分享列表和组织授权查询

## 范围与通过条件

逐端验证 [v5 普通分享](../../fixtures/v5/shares.json)和[组织分享](../../fixtures/v5/org-shares.json)的个人、群组、内部公开、跨组织及目录查询。补齐原清单中的按子目录查用户和群组。核对原始返回与 Python 解码、按组和按用户的顺序、分页及撤销前后数据。只执行一次写操作，验证服务重启、C 接管与持久化。Python 声明和 C 注册不一致时保留 C 返回。只在隔离副本造数。

## 验证

用 Rust 仓库的 [C 启动器](https://github.com/llwsb001/seafile-server-rs/commit/66cd09b774c043420cc6afdf65f40a72244c13d2)和原版 Python 客户端。锁定原版 C `6b13248efe65bf743883998050197dd80839843b`，使用 [v2 权限副本](03-permission-replay.md)。SQLite 和 MySQL 各自恢复两份独立原版及可选的第三份 Rust。表结构来自各自原版，MySQL 使用锁定安装 SQL。核对客户端、进程、数据库、原始响应、解码、列表顺序、即时状态及停服导出的对象。不修改冻结数据，不采用 Go 专属开关或预期，不打印凭据。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
```

在上述 Rust 启动器工作树准备好锁定镜像和本地 `mysql:8.4`，将 `COMPAT` 设为本兼容工作树的绝对路径。命令分别输出两个后端的步骤数、错误数及对照摘要。

```sh
PYTHONPATH="$COMPAT/tests:$PWD" uv run --offline --no-cache python -B - <<'PY'
from pathlib import Path
from tempfile import TemporaryDirectory
from ci.baseline import build_c, replay
import share_read_fixture

with TemporaryDirectory(prefix="share-reads-sql-") as base:
    sql = Path(base) / "sql"
    build_c.export(build_c.main_root() / "repos/seafile-server",
                   build_c.REVISION + ":scripts/sql/mysql", sql)
    for backend in ("sqlite", "mysql"):
        report = share_read_fixture.run(replay, backend, sql_dir=sql)
        cases = {k: v["cases"] for k, v in report["profiles"].items()}
        errors = sum(s["error"] is not None for steps in cases.values() for s in steps)
        print(backend, report["calls"], errors, replay.digest(cases), flush=True)
PY
```

默认比较两份 C。要接入第三份副本，给 [run](../../tests/share_read_fixture.py) 传入第三个参数 `candidate(root, db, *, config_append="")`。该工厂用 [ReadServer](../../environments/rust/read_server.py) 启动 Linux Rust 产物，复用锁定客户端镜像。MySQL 传入当前沙箱的 `db.container_id` 和 `db.env`。每个阶段各用一个服务容器，停服导出的副本交给下一阶段。前两阶段使用候选程序，接管及续写后的重启由原版 C 完成。

## 双库原版自比

锁定 C 产物 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，原版客户端为 `/opt/c-src/python/seafile/rpcclient.py`。SQLite 使用 v2 的五个数据库，另核对 v5 冻结响应。MySQL 8.4.13 在独立实例用原版安装表、v2 的 18 张业务表数据和同一批组织造数回放。每端两份副本的原始响应字节、Python 解码、即时查询和逐阶段停服导出一致。全部 16 个提交和 7 个 FS 对象保持不变。

| 后端 | 每份调用 | 含错误码 | 步骤 SHA-256 |
| --- | ---: | ---: | --- |
| SQLite | 173 | 28 | `c1483ceaff164cf7510717d16386b7ca2683c1120f4370989cf8cd0c9fd3fc83` |
| MySQL | 173 | 28 | `03ade1f8595ed05173fad8717d10d15c3b023955b03e146e263b970bf3a6eeda` |

每份按原顺序回放普通分享 73 步、组织分享 47 步，补充 53 步。每步只发送一次 RPC，172 步核对原客户端解码。冻结的 `set_org_group_repo_permission` 仅发原始帧。该方法和 7 个补充组织查询均在 Python 有声明，C 返回未注册错误。23 次有效写入各自立即核对受影响行，共检查 27 个 SQL 结果。个人、群组、内部公开和组织关联场景均有原版接管、续写和再次重启回读。

- 子目录查询覆盖普通路径、相对路径、嵌套目录、虚拟库、缺失路径、非所有者和空参数。撤销后只剩一名接收者和一个子群组，重启和接管后保持不变。
- 用全大写所有者查询发出的分享时，SQLite 返回空，MySQL 返回 6 条。两端按子目录查询用户和群组也有相应大小写差异。
- 原版按成员查询组织群组库时，北、南和未知组织均返回 4 条。建立组织群组关联前后，测试成员都能读到对应库。在现有虚拟库上调用组织群组路径查询得到错误码 500。回放保留原版结果。
- 初次 MySQL 复跑中，群组与内部公开列表的跨轮摘要曾变化。相关原版查询没有完整排序条件。现在每次恢复和造数后、启动服务前，对涉及的 11 张临时表执行 `ANALYZE TABLE`。连续两轮双 C 摘要一致，仍逐字比较原顺序。按子群组列库时，SQLite 依次返回 `groups`、`priority`，MySQL 顺序相反。

Rust 真实候选及 Seahub 消费者均待确认。上述结果只覆盖锁定 C 在两个后端的自比。
