# 阶段 3 · 配额回放

## 范围与依赖

按 [v5 配额清单](../../fixtures/v5/quota.json) 的顺序在 [v2 授权快照](03-permission-replay.md) 上回放全部三组场景。校验清单、数据库和对象归档摘要，原件只读。以锁定提交 `6b13248efe65bf743883998050197dd80839843b` 的原版 C、安装 SQL 和 Python 客户端为准，SQLite、MySQL 分别生成预期。

覆盖注册表第 96、97、115–118 项的用户用量、分享用量、设置和读取配额、用量列表及配额检查。检查普通库与虚拟库归属、重复分享、缺失记录、默认值和显式值的优先级、单位、整数边界和错误参数。通过配置 RPC 改写数据库默认值。只允许追加清单中两段固定配置，保留已有白名单。

## 通过条件

- 同后端两份独立 C 副本逐步一致。若传入候选工厂，另起第三份副本，核对程序、进程、socket 对端、客户端、数据库、隔离网络和实际配置。
- 每个请求只发一次，记录原始响应和原版客户端的解码结果。每次写入后立即核对受影响的数据库行，停服后核对其它业务行和存储对象。失败写入不能被后续成功写入遮蔽。
- 各场景依次执行首次调用、同程序重启、原版 C 接管回读和续写、原版 C 再重启回读。前一服务停服并导出后才启动下一服务。两库各自通过才记为双库通过。仅 C 自比不代表候选验收通过。

## 复测命令

在本兼容工作树运行单测。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
```

准备锁定的 C 镜像、本机 `mysql:8.4` 和支持上述配置的 Rust 仓库 C 启动器。将 `COMPAT` 设为本兼容工作树的绝对路径，在 Rust 工作树根目录运行。

```sh
for backend in sqlite mysql; do
  PYTHONPATH="$COMPAT/tests:$PWD" uv run --offline --no-cache python -B - "$backend" <<'PY'
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from ci.baseline import build_c, replay
import quota_fixture as fixture

with TemporaryDirectory(prefix="quota-sql-") as tmp:
    sql = Path(tmp) / "sql"
    build_c.export(build_c.main_root() / "repos/seafile-server",
                   build_c.REVISION + ":scripts/sql/mysql", sql)
    report = fixture.run(replay, sys.argv[1], sql_dir=sql)
    print(report["backend"], report["c_revision"], report["client"],
          report["source"].get("mysql_version"), report["writes"], report["calls"])
    for name, profile in report["profiles"].items():
        print(name, profile["writes"], profile["calls"], profile["sha256"],
              profile["instances"][0]["processes"][0]["sha256"])
PY
done
```

回放入口为 `run(api, backend, candidate=None, *, sql_dir=None)`，可选工厂为 `candidate(root, db, *, config_append="")`。双库实测及候选结果待确认。
