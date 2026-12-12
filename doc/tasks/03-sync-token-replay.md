# 阶段 3 · 同步令牌回放

## 范围与依赖

覆盖原版注册表第 90–95 项。按 [v5 冻结清单](../../fixtures/v5/sync-tokens.json) 的两个场景，在 [v2 授权快照](03-permission-replay.md) 的独立副本上签发合成测试令牌，按库及邮箱列出，按单个令牌、设备和邮箱撤销。保留原有失败场景和调用顺序。每端的预期由同一配置下两份原版 C 实测决定。冻结的历史预期、Go 行为均不参与裁决。

依赖 Rust 仓库的 `ci.baseline.replay`、`build_c` 和 `c_server`，原版 C、安装 SQL 和 Python 客户端锁定 `6b13248efe65bf743883998050197dd80839843b`。预先准备对应的 C 镜像、v2 授权数据与存储归档，以及本机 `mysql:8.4` 镜像。所有服务依次在专用副本上运行，每份副本仅使用自身生成的合成令牌。输出仅保留步骤、计数和摘要。

## 验证命令

在兼容工作树运行单测。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
```

将 `COMPAT` 设为兼容工作树绝对路径，切换到 Rust 工作树根目录，分别验证 SQLite 与 MySQL。

```sh
for backend in sqlite mysql; do
  PYTHONPATH="$COMPAT/tests:$PWD" uv run --offline --no-cache python -B - "$backend" <<'PY'
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from ci.baseline import build_c, replay
import sync_token_fixture as fixture

with TemporaryDirectory(prefix="sync-token-sql-") as tmp:
    sql = Path(tmp) / "sql"
    build_c.export(build_c.main_root() / "repos/seafile-server",
                   build_c.REVISION + ":scripts/sql/mysql", sql)
    report = fixture.run(replay, sys.argv[1], sql_dir=sql)
    print(report["backend"], report["c_revision"], report["client"],
          report["source"].get("mysql_version"), report["calls"])
    for name, profile in report["profiles"].items():
        print(name, profile["calls"], profile["sha256"])
PY
done
```

入口为 `run(api, backend, candidate=None, *, sql_dir=None)`。提供 `candidate(root, db, *, config_append="")` 后，另用一份隔离副本验证候选进程和原版 C 交接。

## 通过条件

- SQLite 和 MySQL 各自核实进程、socket、客户端、数据库与配置。两个场景分别通过双 C 自比，候选必须与本端 C 一致。
- 每步比较原客户端请求、原始响应、解码及相关业务行。动态值先核实类型、引用关系和持久性，再以稳定标识比较。失败步骤同样核对状态。
- 停服后由同程序重启回读，随后由原版 C 接管回读、续写并重启复核。交接时核对其余业务数据和存储对象，服务不能同时写同一副本。
- 不输出令牌值及口令，不改动冻结样本或启动器。未运行的后端或候选明确记为未验证。

## 验证结果

待实测。
