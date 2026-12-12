# 阶段 2 · 仓库摘要补写与接管回读

## 范围

对照锁定 C 的 `server/repo-mgr.c:884–927,2399–2425`。构造两类可从 head 获取元数据的仓库，分别删除 `RepoInfo` 行和留空 `last_modifier`。检验 `seafile_list_owned_repos` 的当次响应、补写后的行以及下一次查询。另核对真实回收站、孤立库、虚拟库、父群组与个人分享下的路径转换。保留原有夹具不变，新增内容都在隔离副本上生成。

## 依赖与通过条件

依赖 [锁定源](../../versions.lock)、原版 C 镜像与 Python 客户端、uv、Docker、SQLite v1 样本和隔离的 MySQL 8.4。使用 Rust 项目的隔离容器及快照工具运行。每端先用同一快照的两份独立 C 副本核对基线，再对照候选。只把经过核对的 PID、样本标识和测试操作交给容器探针，输出不得泄露响应明文或凭据。

- 既有行的状态与类型应保留。补写行按列与 C 比较，核对两次列表、库 head、数据库受影响范围和存储清单。控制组不触发更新。
- 停候选后用原版 C 接管该副本，回读并追加空文件，确认父提交和全零文件 ID，再由 C 重启确认最新内容。禁止两套核心并发写同一份数据。
- 在兼容仓库运行 `uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'`。分别记录 SQLite 和 MySQL 的真实对照，只有 C 自比通过不能算作 Rust 通过。

## 复测和结果

使用 [Rust 回放工具](https://github.com/llwsb001/seafile-server-rs/tree/c5220b2/ci/baseline)，在 Rust 工作树根目录设置 `CONTRACT` 指向本次兼容仓库检出，运行以下命令。

```sh
PYTHONPATH="$CONTRACT/tests:$PWD" uv run --offline --no-cache python -B - <<'PY'
import owned_repo_fixture as fixture
from ci.baseline import replay
for backend in ("sqlite", "mysql"):
    print(replay.canonical(fixture.run(replay, backend)), flush=True)
PY
```

使用锁定的原版 `6b13248`，产物 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`。两端各两份原版实例，每份 39 例、78 次调用，协议和解码一致。每份补入 1 行并原位修复 1 行，既有主键、状态、类型、其余表行与对象清单不变。C 接管后检查 head，续写 `next.txt` 后核对父链，重启后再次核对最新 head 和空文件。每次独立造数会产生新的库 ID，表中摘要用于定位本轮结果。

| SHA-256 | SQLite | MySQL 8.4.13 |
| --- | --- | --- |
| 输入 | `7477881494e6578db23d382f4a37089e438397e7f5244369a5d861c501bc9f9a` | `98a6fd117d5b23ef1ce0393d0e2c6b8870e5824a17459d5628b63e7326fc664a` |
| 协议 | `601ad40ab21671813e8973175420af702b0161c098e1b9251e3a3c7312646ce1` | `94d2a59c4b237e2b137fbdb1bb4a2e2d64431e56a3c817d785970d03ee96d701` |
| 补写后摘要和主键 | `6bf770aa4618157df896c2f7a1ef6101b7f9d2c8620a88be1f8464db234a48d2` | `bb7c450e0230557063566c297bc3cbe3ee5d3ac240a6919952601a6ece8c7983` |

通过 `tests/` 的 17 项单测和 `environments/rust/` 的 4 项单测。本次 `candidate_checked` 为假，Rust 与 C 对照由 Rust 任务接入同一入口，传入候选进程工厂后才会执行。
