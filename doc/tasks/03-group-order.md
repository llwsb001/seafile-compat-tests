# 阶段 3 · 群组成员顺序与前缀

## 范围

针对 [Rust 群组实现](https://github.com/llwsb001/seafile-server-rs/pull/29) 的两次独立审查，固定带撇号的合法姓名、分页和跨组成员列表的回归测试。复用[群组与组织回放](../../tests/group_fixture.py)和同一份原版客户端探针，单独运行本专项。保持原有 85 步和冻结样本不变。

SQLite 覆盖原版默认表、执行 `ANALYZE GroupUser` 后、增加复合索引并更新统计后三种状态。MySQL 使用与原版群组只读回放相同的表和统计。比较 1 至 65,536 个 ID 的代表性请求，以及重复、倒序和稀疏输入。校验返回列表非空、去重与原始顺序，不在客户端排序。前缀与分页场景先在隔离副本添加一位成员，重启、让 C 接管回读并删除，重启再次验证。

## 入口与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
```

以 `tests/group_order_fixture.py` 的 `run(api, backend, candidate=None)` 为入口。按 Rust 仓库 `ci/baseline/replay.py` 的 API 在 SQLite、MySQL 分别执行两份锁定原版 C `6b13248efe65bf743883998050197dd80839843b`，再与同端第三份 Rust 进程逐项比对。核对原始帧、客户端解码、隔离实例和停服导出。各阶段结果和未验证范围随任务记录。

## 复测命令

将 `COMPAT` 设为本任务的兼容工作树，进入 [Rust 群组工作树](https://github.com/llwsb001/seafile-server-rs/pull/29) `306816a8632a572152cb8e089b90577bf369f6f5` 运行。按该仓库的测试标准准备锁定镜像和 v1 归档。两端均可省略 `candidate` 单独进行原版自比。

```sh
PYTHONPATH="$COMPAT/tests:$PWD" uv run --offline --no-cache python -B - <<'PY'
from pathlib import Path
from tempfile import TemporaryDirectory
from ci.baseline import c_server, check_rust_db, check_rust_rpc, replay
from group_order_fixture import run

with TemporaryDirectory() as tmp, check_rust_db.linux_example("seaf-server") as binary:
    serve = check_rust_rpc.load_tools(Path(tmp))

    def candidate(root, db):
        mysql = {"mysql_id": db.container_id, "mysql_env": db.env} if db is not None else {}
        return serve(root, binary, c_server.image_id(), **mysql)

    for backend in ("sqlite", "mysql"):
        print(replay.canonical(run(replay, backend, candidate)), flush=True)
PY
```

## 验证记录

每一次批量查询都逐字比较同端两份 C 与 Rust 的原始响应，另外核对客户端解码和期望成员。每种表状态包括 25 组连续 ID 和 12 组倒序、重复、稀疏 ID。用相同的 `GroupUser` 五行数据建三份 SQLite 输入，新增索引为 `(user_name DESC, group_id)`。MySQL 使用独立实例恢复相同快照，在每份只读副本运行 `ANALYZE TABLE GroupUser`。

| 后端 | 场景 | 每份调用数 | 结果 SHA-256 |
| --- | --- | ---: | --- |
| SQLite 3.37.2 | analyzed | 37 | `95802471d06711a6f071a16fbedd682f35d457d76f40c54617c4b51e68534c3a` |
| SQLite 3.37.2 | extra-index | 37 | `25d97b35a2aa90f6d76c59c4476192c5961dd4e3febe73eb1c534bf809e7ae4f` |
| SQLite 3.37.2 | members | 17 | `2c0e89c41d57b41a9567bca2d10362e73ce9fe15a007bbde7b8528c61f6e5668` |
| SQLite 3.37.2 | read-only | 37 | `da3c9b8c643b9123a899ec58166e8d402ade77c5752d5235ca52a2ae08a06669` |
| MySQL 8.4.13 | members | 17 | `39be26678422cbb8fcaae330783fd487ef301a6549bfdee15dc4b603e7444c4f` |
| MySQL 8.4.13 | read-only | 37 | `843b256a36b9bce94443f2aa62addee943f377ba7333b7841beb35972ed737dc` |

SQLite 每份 128 次，MySQL 每份 54 次。各端的成员变更场景都分为 13、1、2、1 次调用。原版可添加 `d'angelo@example.test`，按 `d` 和按成对撇号查询均能匹配，按单个撇号查询返回原始 null 和解码空列表。停服重启后能查到新成员，C 接管后能读取并删除该成员，再次重启后确认已删除。5 项即时 SQL 检查和停服后的存储清单均一致。

本次两端的 C 产物 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，Rust 产物为 `6b88ac80a989143b7765a8977c5be63106735e4cce3cdc13c1959a20bc9ded3c`。本分支 47 项兼容单测和 6 项启动器测试通过。其他 SQLite 版本及自定义索引组合未全部覆盖。
