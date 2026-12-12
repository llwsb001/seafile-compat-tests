# 阶段 5 · 回放共享目录改名、移动与删除

## 范围与依赖

从原版运行结果建立独立断言，保留冻结输入。依据锁定 C 的 `server/virtual-repo.c:645–812,880–906`，在异步合并与清理时区分缺失、改名和读取失败。按来源提交与父提交的差异处理共享目录本身、祖先改名、目录消失、路径和基准更新、虚拟库改名提交与原有分享关系。依赖同轮双向合并的调用点。

原版服务、SQL 与 Python 客户端锁定提交 `6b13248efe65bf743883998050197dd80839843b`。将 `RUST` 指向 seafile-server-rs 的主工作树。候选启停沿用 environments/rust 下的适配。所有写入仅在隔离副本上进行，交接前先停服。SQLite 和 MySQL 分别与同端原版比较。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
for backend in sqlite mysql
do
    PYTHONPATH="$PWD/tests:$RUST" uv run --offline --no-cache python -B - "$backend" <<'PY' || exit 1
import sys
from ci.baseline import replay
import virtual_paths_fixture
print(replay.canonical(virtual_paths_fixture.run(replay, sys.argv[1])))
PY
done
```

双端各两份原版自比、另加候选一份。核实直接改名、上级目录改名、删除与无关路径，比较来源和视图的实际路径、名称、基准、权限、分享、提交原文、业务行、统计和事件。停服后重启，再交还原版 C 续写和回读。

原版自比、候选对照和 C 接管分别记录，包含程序和输入身份、步骤结果、等待后台任务的条件和未验证项。

## 输入与进程交接

[回放入口](../../tests/virtual_paths_fixture.py)使用 Rust 主工作树 `5d2e5b821cd0770735ccc5c5ee40ce3b96275da1` 的 `ci/baseline`。SQLite 从 v2 `granted` 还原五个库。MySQL 使用锁定 C 的建表 SQL 并导入对应业务行。两端均先校验 [v6 虚拟库请求](../../fixtures/v6/virtual.json)、[响应](../../fixtures/v6/virtual.expected.json)和 [69 字节载荷](../../fixtures/v6/cross-move-content.txt)的摘要。各端 C 造数 12 步，前两步沿用 v6 创建来源库和 `/team/nested`，再创建其他目录和文件，并向个人授予 `r`、向组 2 授予 `rw`。三个共享路径分别为 `/archive/item`、`/archive/sibling/deeper` 和 `/team/nested`。第一个路径下有 `payload.txt`，其余两处为空目录。

造数进程停服后导出，每份副本从同一后端的输入恢复。MySQL 使用独立实例，比较镜像与实例 UUID。可选的 `run(replay, backend, candidate, sql_dir=sql_dir)` 仅在两份原版自比通过后，才为第三份副本前两个阶段调用 `candidate(root, db)`。每次停服并导出，再用导出的数据启动下一进程。[探针](../../tests/repo_trash_probe.py)核对实际进程、socket 对端、配置、原客户端及请求摘要，记录同一次调用的响应原文和解码。

| 阶段 | 每份调用 | 验证内容 |
| --- | ---: | --- |
| 首启 | 104 | 直接改名两次、上级改名一次、删除上级和目录本身各一次、无关目录改名一次 |
| 重启 | 19 | 检查保留或删除的映射、个人与组权限、原库与视图文件和空事件队列 |
| C 接管 | 33 | 先回读，再通过 `seafile_move_file` 将 `/shelf/docs` 移到 `/team/relay`，核实旧路径、新映射和后续提交 |
| C 再次重启 | 19 | 检查移动后的回读、组权限和另外两个已删除的视图 |

## 原版行为与断言

- 将 `/archive/item` 改名为 `docs`，将 `/team/nested` 改名为 `renamed`。非空和全零根的空目录都保留已有视图 ID 和授权，更新路径与基准，创建同根、以旧视图提交为父的新提交。视图名称取新目录名，库描述为 `Changed library name`，提交说明为 `Changed library name or description`。
- 将 `/archive` 改为 `/shelf`，两个视图的路径分别为 `/shelf/docs` 和 `/shelf/sibling/deeper`，两条基准均指向来源新提交，视图各自的名称和提交均不变。删除 `/shelf/sibling` 和 `/team/renamed` 后，清除各自的映射、活动库、授权、分支、摘要和大小行，写入 `GarbageRepos`，保留 `RepoFileCount` 及已写出的对象。把 `/plain` 改为 `/unused` 时，保留视图的基准不变。
- 7 次变更各产生 1 条来源库 `repo-update`，均逐字核对内容与提交引用，随后检查队列为空。来源改名和视图改名不推进 `RepoSize.head_id`，来源删除与移动会推进来源统计。原版接管时同库移动再次更新视图名和基准，保留文件、块、权限和视图 ID。
- 每个写请求只发送一次。原客户端退出后取一致快照，来源分支和摘要必须已更新，其余受影响行逐项核对旧值或预期新值。通过路径、基准、库名、删除标记及统计判断收敛，上限 30 秒。无关改名没有后台写入可等待，跨过 1 秒调度周期后再次复查。SQLite 两副本中，上级改名或移动可能在首次采样时已完成，也可能尚未完成。分别保存即时状态摘要与最终结果。来源时间须落在写入窗口，视图改名时间须落在来源提交与收敛后首次取事件之间。
- [对象与行检查](../../tests/virtual_paths_rows.py)从初始树重建每次写入和同库移动的中间根，复算 ID，停服时逐字检查新提交及解压目录，校验历史对象、载荷和块、全部业务行与主键、其它模式及 MySQL 自增计数。造数、首启和接管停服后的提交数分别为 25、33、35，FS 对象数分别为 23、32、35，均有 1 个块。两次重启均不改变数据库和对象。

## 双端原版自比结果

夹具代码 `c8bbe9ac668b84eee8d3812418199a187768ae3b`。原版构建参数为 `--prefix=/opt/c --disable-static --disable-fuse`，镜像为 `sha256:d0a09ed3854996b258327ad1a6f1a380a4e1a6bc898f4d80f30059637cd06576`。`/opt/c/bin/seaf-server` 的 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，实际加载的 `/opt/c-src/python/seafile/rpcclient.py` 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。

| 后端 | 两份原版自比 | 共用的停服输入 SHA-256 | 完整 JSON 报告 SHA-256（含末尾换行） |
| --- | --- | --- | --- |
| SQLite | 每份 175 步通过 | `22109c118d540e280bcd87e672e90962857b4532bf71987928cb5e6b3dbd742e` | `bcc0533e32670e0567d40f7c0bb7773557209bf89865e97465962fe867666340` |
| MySQL 8.4.13 | 每份 175 步通过 | `23f4fca808b1c3b232dd0e66376b91fb709f55dddcdabfdce5c3de6836284862` | `88b9865ee9f4115cd7ebc3a427cb1f9ca438fe11a711b43ffa79aab0d02be867` |

两端独立核对后，造数 12 步的摘要均为 `5302c6d3e7acd4573156948f3e3945016f1e8119d078491c1108bc8b814020d3`，每份 175 步的 `replay.digest(report["cases"])` 均为 `f349d55fb7362f185f0159c71dfc8658db0b5426917d12524e8db3cc7d364ced`。输入、帧和报告包含本轮动态值，步骤摘要仅对已经核实的库 ID、对象引用、时间和事件内容做替换。

Python 3.15.2 下 `tests` 的 238 项和 `environments/rust` 的 9 项测试均通过。[7 项专项单测](../../tests/test_virtual_paths_fixture.py)覆盖冻结摘要、直接与祖先改名差异、删除残留、移动的中间根、异步行与错误主键、同一 ID 下的错误父链和名称、请求及解码差异、原版自比失败时阻止候选启动。

**待确认**　本页只计同端原版自比和原版数据的接管续写。Rust 候选及 C 接管 Rust 数据由 Rust 仓库单独记录。跨目录移动只在 C 接管阶段执行。尚未覆盖读取损坏对象、由虚拟库回写来源触发的嵌套清理、加密来源和并发修改。
