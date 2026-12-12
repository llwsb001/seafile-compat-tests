# 阶段 3 · 同步令牌回放

## 范围与依赖

覆盖原版注册表第 90–95 项。按 [v5 冻结清单](../../fixtures/v5/sync-tokens.json) 的两个场景，在 [v2 授权快照](03-permission-replay.md) 的独立副本上签发合成测试令牌，按库及邮箱列出，按单个令牌、设备和邮箱撤销。保留原有失败场景和调用顺序。每端的预期由同一配置下两份原版 C 实测决定。冻结的历史预期、Go 行为均不参与裁决。

依赖 Rust 仓库的 `ci.baseline.replay`、`build_c` 和 `c_server`，原版 C、安装 SQL 和 Python 客户端锁定 `6b13248efe65bf743883998050197dd80839843b`。预先准备对应的 C 镜像、v2 授权数据与存储归档，以及本机 `mysql:8.4` 镜像。所有服务依次在专用副本上运行，每份副本仅使用本端造数和本端签发的合成令牌。输出仅保留测试元数据、步骤、计数和摘要。

## 验证命令

在兼容工作树运行单测。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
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
          report["source"].get("mysql_version"), report["calls"], report["writes"],
          report["programs"]["c"])
    for name, profile in report["profiles"].items():
        print(name, profile["calls"], profile["writes"],
              sum(case["error"] is not None for case in profile["cases"]), profile["sha256"])
PY
done
```

[回放入口](../../tests/sync_token_fixture.py) 为 `run(api, backend, candidate=None, *, sql_dir=None)`。提供 `candidate(root, db, *, config_append="")` 后，另用一份隔离副本验证候选进程和原版 C 交接。

## 通过条件

- SQLite 和 MySQL 各自核实进程、socket、客户端、数据库与配置。两个场景分别通过双 C 自比，候选必须与本端 C 一致。
- 每步比较原客户端请求、原始响应、解码及相关业务行。动态值先核实类型、引用关系和持久性，再以稳定标识比较。失败步骤同样核对状态。
- 停服后由同程序重启回读，随后由原版 C 接管回读、续写并重启复核。交接时核对其余业务数据和存储对象，服务不能同时写同一副本。
- 不输出令牌值及口令，不改动冻结样本或启动器。未运行的后端或候选明确记为未验证。

## 验证结果

使用 [Rust 仓库 66cd09b 的基线工具](https://github.com/llwsb001/seafile-server-rs/commit/66cd09b774c043420cc6afdf65f40a72244c13d2)，原版产物 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，实际加载客户端为 `/opt/c-src/python/seafile/rpcclient.py`。兼容仓库 68 项单测通过，其中 7 项为[本次新增](../../tests/test_sync_token_fixture.py)。Rust 环境 6 项通过。

SQLite 与 MySQL 8.4.13 各自两份原版逐步一致。每份副本共 39 次请求，含 18 次写方法调用和 21 次列表读取，启动就绪探测另计。16 个冻结步骤全部保留，另补 23 步。原版客户端能直接发送第 91 项的三个参数，也能处理原标为 `raw_only` 的空参数。所有请求均只调用一次，同时比较原帧和解码结果。

| 后端 | 场景 | 调用 | 写方法 | 带错误码 | 对照摘要 |
| --- | --- | ---: | ---: | ---: | --- |
| SQLite | 签发及设备撤销 | 24 | 12 | 8 | `a6b3d2edcdb8c79dd75d1e8d78eb1205d18aac11e55ce8abd762b61006108be7` |
| MySQL | 签发及设备撤销 | 24 | 12 | 8 | `a6b3d2edcdb8c79dd75d1e8d78eb1205d18aac11e55ce8abd762b61006108be7` |
| SQLite | 单条及账号撤销 | 15 | 6 | 4 | `2c2a93b208ec5059f9eb0ea5d2eb48f36eac2b1e78f7c38aade50350e85569dd` |
| MySQL | 单条及账号撤销 | 15 | 6 | 0 | `4a4c478fad1a91d7d21013769349d9842c16f8154b824712def632eaa22f0ba4` |

[探测脚本](../../tests/sync_token_probe.py) 确认每次新签发结果为 40 位小写十六进制字符串，同端各次签发互异。仅用本副本的摘要识别原值，在原帧和解码中以相同标识替换。列表的条目次序、其他字段、键序和原帧空白都参与对比。每步及停服后核对 `RepoUserToken`、`RepoTokenPeerInfo` 的主键、全部字段和关联，核对重启及原版接管后仍能列出此前签发的记录。原版接管续签后再次重启，前后两次签发均可回读。

两端均拒绝非持有人的单条撤销，按设备撤销时删除两张表的相关行，重试返回 0。仅有未配对令牌的账号按邮箱撤销时返回 0 并保留原行。带设备记录时，SQLite 单条撤销返回 -1 和错误码 500，按邮箱撤销返回 -1 和错误码 504，两张表均未改变。MySQL 单条撤销返回 0 且删除两表记录。为避免随后按邮箱撤销只命中空集，第二个场景另给一名合成用户同时准备有设备和无设备的令牌。MySQL 按邮箱撤销后只保留该用户未配对的令牌。

本次仅验证两份原版自比，Rust 候选待独立验证。未连接外部服务、真实账号、桌面同步客户端或 HTTP 消费者。
