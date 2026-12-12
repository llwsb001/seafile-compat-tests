# 阶段 2 · 只读 Searpc 错误边界

## 范围与依赖

补充常规只读矩阵未固定的空参数、无错误码的降级、异常虚拟库映射，以及统计、回收站、默认库和孤立库查询故障。保留原有脚本与冻结样本。在 Rust 仓库 `ci/baseline/replay.py` 提供的隔离环境里，按后端分别从同一停写快照恢复两份 C 副本及可选的候选副本。仅在这些新副本上临时改表名或修改映射，并在每次故障后恢复。

依赖原版 C `6b13248efe65bf743883998050197dd80839843b` 镜像及其 Python 客户端、v1 冻结归档和 MySQL 8.4 隔离实例。入口为 `tests/read_boundary_fixture.py` 的 `run(api, backend, candidate=None)`。候选工厂接收副本根目录和本副本的数据库实例。

## 验证与通过条件

在兼容工作树运行单元测试。在 Rust 工作树把 `COMPAT` 设为本工作树路径，逐端运行 C 自比。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py' -v
```

```sh
PYTHONPATH="$COMPAT/tests:$PWD" uv run --offline --no-cache python -B - <<'PY'
from ci.baseline import replay
from read_boundary_fixture import run
for backend in ("sqlite", "mysql"):
    print(replay.canonical(run(replay, backend)), flush=True)
PY
```

先对照同端两份 C 的原始响应、真实解码和数据库与对象清单。再用同样的请求验证独立候选副本，核对进程、客户端、故障后续请求、恢复后回读和持久化结果。未注册方法或残留故障均算失败。两端分别记录，未跑项标待确认，报告不输出数据库凭据。

## 原版对照与候选调用

在 Rust 工作树 `769540b0bb504684d445fa0dc3c19bb24fb44585` 中使用同一 `COMPAT` 路径，构建 Linux 版 `seaf-server` 并加入第三份副本。原客户端运行在锁定镜像的 `/opt/c-src/python/seafile/rpcclient.py`。驱动只需额外取出 [回放入口](../../tests/read_boundary_fixture.py)和[容器探针](../../tests/read_boundary_probe.py)，已有的 `check_rust_rpc.load_tools` 提供 [原客户端记录工具](../../tests/read_rpc_matrix.py)。

```sh
PYTHONPATH="$COMPAT/tests:$PWD" uv run --offline --no-cache python -B - <<'PY'
from pathlib import Path
from tempfile import TemporaryDirectory
from ci.baseline import c_server, check_rust_db, check_rust_rpc, replay
from read_boundary_fixture import run

with TemporaryDirectory() as tmp, check_rust_db.linux_example("seaf-server") as binary:
    server = check_rust_rpc.load_tools(Path(tmp))

    def candidate(root, db):
        mysql = {"mysql_id": db.container_id, "mysql_env": db.env} if db is not None else {}
        return server(root, binary, c_server.image_id(), **mysql)

    for backend in ("sqlite", "mysql"):
        result = run(replay, backend, candidate)
        print(replay.canonical(result), flush=True)
PY
```

### 固定边界

原版 `common/rpc-service.c:4316–4337` 对未找到的虚拟库映射直接返回 null，找到后转调 `seafile_get_repo`，由第 295–305 行校验 UUID。因此使用同一个请求分别验证缺表与异常映射。

每次先让原版 C 新建并删除一个库以产生真实回收站条目。停服后在专用副本中移除加密库的所有者，保证孤立库查询有可验证的结果。两份 C 和可选候选均从该快照恢复。

| 场景 | 例数 | 原始返回和 Python 解码 |
| --- | ---: | --- |
| `get_trash_repo_owner(None)`、`seafile_is_valid_filename` 分别缺库 ID、缺文件名、两者皆缺 | 4 | 错误 503，前者返回 null，后三者返回 -1，解码均抛出异常 |
| `get_virtual_repo` 查询无映射、表不可用、映射指向 36 个 x | 3 | 前两项返回 null 且无错误，第三项返回 null 和 503，解码异常为 `Invalid repo id` |
| 全部库、孤立库、按所有者列库、按名称搜索的查询不可用 | 4 | 原文返回 null 且无错误码，解码为 `[]` |
| 统计库数、总容量、文件数查询不可用 | 3 | 返回 -1 和 500，解码抛出对应异常 |
| 默认库 ID、回收站列表、回收站所有者查询不可用 | 3 | 列表返回 null 和 500，解码抛出异常。另两项均为 null 且无错误码 |

每例各用原版客户端直接调用一次、经 Python 包装调用一次。两次响应原文须一致。报告分别对照请求、响应原文、JSON、真实解码结果的 SHA-256。故障期间每例后在同一连接再校验正常文件名。临时改名仅限 `Repo`、`RepoSize`、`RepoFileCount`、`SystemInfo`、`RepoTrash`、`RepoOwner` 和 `VirtualRepo`。无论请求是否通过，均尝试恢复原名或原映射。

每份副本在注入前、恢复后和停服后由原版 C 重新打开时各执行 13 项正常请求，包含普通库及空文件回读。每份共 146 次 RPC，其中初始进程 120 次、接管进程 26 次。两次停服导出后均核对业务清单、完整存储及数据库。SQLite 比较五个数据库的逻辑导出，仅统一改名产生的 DDL 标识符引号。MySQL 比较同一临时实例两库的导出摘要。

### 验证记录

兼容仓库共 38 项单元测试通过，含 7 项新增的回归测试。C 产物 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，Rust 为 `42a8e0de09715ef90088f6111cf5d8e5a3392b8413abbf085a07d06d7296bfd0`。

| 后端 | 双 C 与独立 Rust 副本对照 | 协议摘要 SHA-256 |
| --- | --- | --- |
| SQLite | 17 例一致，13 项正常回读三轮一致 | `f7c4dafdb0d4477f6c7fc2a1846aa25484b013cf7dce59c3b6b35c1056ba72a2` |
| MySQL 8.4.13 | 17 例一致，13 项正常回读三轮一致 | `370073f593aa4f2b8d55a7924f6ace5418ec73d6b6c16ebbebc056e2625ae1ae` |

两端每份副本恢复及接管后，数据库、业务库和存储清单均与专用样本一致。校验只在同端同一次运行的副本间进行。新回收站库有随机 ID 和时间，因此再次运行时协议摘要可以不同。本专项只验证上述只读错误边界与接管回读，未验证写入接管或整个阶段的切换条件。
