# 阶段 2 · 只读 Searpc 协议对拍

## 范围

以 [versions.lock](../../versions.lock) 中 `6b13248efe65bf743883998050197dd80839843b` 的 C 服务和原 Python 客户端为准。覆盖 [Rust 迁移清单](https://github.com/llwsb001/seafile-server-rs/blob/2fe3ef7/doc/c-interfaces.md) 阶段 2 的 44 个注册方法。保持原有夹具和对拍脚本不变。候选服务只需实现原版协议，测试不要求服务端使用某种语言。

| 分组 | 方法数 | 在 C 注册表中的序号 |
| --- | ---: | --- |
| `core` | 14 | 2、5、7、12、15、34、40、42、51、52、88、121、133、135 |
| `paths` | 13 | 31、35、37、38、39、41、43、44、49、53、56、57、123 |
| `lists` | 12 | 1、4、8、13、14、17、54、55、99、100、136、139 |
| `history` | 5 | 19、45、46、50、89 |

## 依赖与复测

使用 uv、Python、Docker、锁定的 C 与原版客户端镜像、SQLite v1 归档，以及本机 MySQL 8.4 镜像。按 [Rust 仓库的基线说明](https://github.com/llwsb001/seafile-server-rs/blob/2fe3ef7/doc/tasks/00-replay.md) 准备隔离副本。单元测试在本仓库根目录运行。第二条命令只在已启动指定服务的 Linux 测试环境内运行，输入为本次副本的进程号、三库清单、拥有者和分组。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p test_read_rpc_matrix.py -v
uv run --offline --no-project python tests/read_rpc_matrix.py < input.json
```

## 通过条件

- 每个后端分别从同一停写快照启动两个独立 C 副本。通过真实 Unix socket 复用一条连接，核实进程号、服务名与客户端。每个方法至少有一次调用，按入口加入错误、缺失、分页和边界用例。避免原版不能安全处理的参数，不修改业务数据。
- 按请求逐项对照原始响应、JSON 和原版 Python 客户端的解码结果。对 Python 声明与 C 注册不一致的入口单独记录实际调用。报告不包含响应原文、个人信息或加密材料。
- 只在完整校验后输出摘要。覆盖分组选择、失败行为和连接复用。记录两端的验证结果、依赖版本及未测项。C 自比通过后，Rust 仍须在本端独立副本上逐项对拍。

## 调用约定

[采集器](../../tests/read_rpc_matrix.py)只需一个文件。原版客户端从锁定镜像的 `/opt/c-src/python/seafile/rpcclient.py` 加载。它连接 `$SEAFILE_DATA_DIR/seafile.sock`，要求调用进程与服务端共享 PID 命名空间。输入为 JSON 对象。

| 字段 | 来源 |
| --- | --- |
| `pid` | 已核实的受测服务进程号。采集器用 Linux `SO_PEERCRED` 核对连接对端。 |
| `repos` | 本端当前副本经校验的 `inventory["repos"]`，包含 `plain`、`virtual`、`encrypted` 及其提交、目录和文件明细。 |
| `owner` | 冻结 v1 中 `plain-repo` 的拥有者。MySQL 造数使用相同用户。 |
| `groups` | 可选的非空组名数组。可用 `["core"]` 或 `["paths","history"]` 等组合，不能重复。省略则按上表顺序全量回放。 |

每个请求先用原版传输直接发送，再调用未修改的原版 Python 方法。两次响应字节必须一致，解码后核对错误信息、空列表和对象属性名。原版装饰器按实际参数调用，不限制装饰器声明的个数。`seafile_diff` 实测 3 和 4 个参数，`seafile_calc_files_last_modified` 实测 2 和 3 个参数，`seafile_get_dirent_by_path` 按 C 注册及 Python 装饰器传 2 个参数。

输出中 `groups` 记录每组方法数、场景数和含 `err_code` 的场景数。`cases` 按输入组顺序及组内固定顺序记录方法名、组名和四项 SHA-256，依次对应请求、原始响应字节、规范化 JSON 和解码结果。比较同一后端同一快照的两份完整输出。没有仅核对原始调用的例外。原版客户端在解码前严格按 UTF-8 读取响应，因此重新按 UTF-8 编码能还原 JSON 负载字节。长度头由原版传输层消费。

## 复现 C 双副本回放

在本仓库工作树根目录导出脚本路径，再到 Rust 仓库运行。下例使用 Rust 提交 `edb32bd3b0fca7bb409714efbbc408a1c86fe0d6` 的 `ci/baseline`，可用已合入该回放入口的 `main`。Rust 主工作树的同级目录需有本仓库的主检出与 `fixtures/v1/storage.tar`。该归档不在 Git 中。Rust 侧的夹具读取固定到 `9d738db48823058c7761299006ba8bf795822d50`。

```sh
MATRIX="$PWD/tests/read_rpc_matrix.py"
cd /path/to/seafile-server-rs
uv run --offline --no-cache python -B - "$MATRIX" <<'PY'
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from ci.baseline import replay, verify_sqlite as v1

script = Path(sys.argv[1]).resolve(strict=True)
owner = next(r["owner"] for r in json.loads(v1.pinned(v1.default_compat_repo(), "fixtures/v1/repos.json"))
             if r["name"] == "plain-repo")


def probe(server, repos):
    data = {"pid": server.evidence["pid"], "repos": repos, "owner": owner}
    full = server.run(script, data)
    for group in full["groups"]:
        partial = server.run(script, {**data, "groups": [group]})
        expected = [c for c in full["cases"] if c["group"] == group]
        replay.require(partial["cases"] == expected, f"{group} 单独回放不符")
    return full


results = {}
for backend in ("sqlite", "mysql"):
    with TemporaryDirectory(prefix="read-matrix-") as tmp:
        root = Path(tmp)
        ids, snapshot, source = replay.prepare(backend, root)
        source["storage"] = replay.storage_manifest(root)
        first = replay.run_copy(root, ids, snapshot, source, probe)
        second = replay.run_copy(root, ids, snapshot, source, probe)
        ref = replay.compare(backend, source, first, second)
        rpc = ref["rpc"]
        results[backend] = [source.get("mysql_version"), ref["runtime"]["sha256"],
                            rpc["groups"], rpc["calls"], rpc["connections"], ref["rpc_sha256"]]
print(replay.canonical(results))
PY
```

## 验证记录

SQLite 与 MySQL 8.4.13 各自在两个独立实例上逐请求比对。每个实例全量回放一次，另逐组单独复跑，组内结果与全量中的相应部分一致。每次全量回放在一条连接上完成 538 次调用。回放前后各自的三库清单和对象目录摘要不变。C 二进制 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`。

| 分组 | SQLite 场景一致数 | MySQL 场景一致数 | 每端返回业务错误的场景数 |
| --- | ---: | ---: | ---: |
| `core` | 67/67 | 67/67 | 18 |
| `paths` | 124/124 | 124/124 | 39 |
| `lists` | 48/48 | 48/48 | 3 |
| `history` | 30/30 | 30/30 | 9 |
| 合计 | 269/269 | 269/269 | 69 |

本轮原始回放报告 SHA-256 在 SQLite 为 `1bbcaa4958c05f5b714f65e9c3d6cc2a1fe74ba3ffe67e1ae173103c0641c81c`，MySQL 为 `4e9aeee8062649980039a9f2b88617d23a0a6211c987e7c4a882a5e458a1cbb2`。MySQL 重建样本时库 ID、时间和摘要会改变。运行 `uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py' -v` 时，7 项新增和 6 项原有测试通过。

当前限制包括空回收站、没有孤儿库以及没有为路径转换新建分享关系。无参数入口只覆盖当前副本的正常查询。额外样本、数据库失败路径、真实旧安装和 Rust 服务对拍尚未验收。
