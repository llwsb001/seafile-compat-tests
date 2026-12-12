# 阶段 5 · 回放同库与来源库和虚拟库之间的复制移动

## 范围与依赖

用原版造数和两份独立 C 自比确定断言，保持冻结样本不变。对照锁定 C 的 `common/rpc-service.c:3041–3192`、`server/repo-op.c:2943–3230,3447–3689`，接入 `seafile_copy_file` 和 `seafile_move_file`。处理同库、来源与其虚拟库双向路径，保留 JSON 名单、规范化、校验顺序、重名与覆盖规则、目录树更新、提交发布、异步合并和统计。两个独立库的任务由并行工作衔接。

原版服务、建库 SQL 和 Python 客户端均固定到 `6b13248efe65bf743883998050197dd80839843b`。将 `RUST` 指向 seafile-server-rs 主工作树，复用其中的原版隔离环境和本仓库的 Rust 启停适配。所有写入仅在隔离副本中执行。每次交接先停服并导出一致快照，原版与 Rust 禁止同时写入同一份数据。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
for backend in sqlite mysql
do
    PYTHONPATH="$PWD/tests:$RUST" uv run --offline --no-cache python -B - "$backend" <<'PY' || exit 1
import sys
from ci.baseline import replay
import local_transfer_fixture
print(replay.canonical(local_transfer_fixture.run(replay, sys.argv[1])))
PY
done
```

SQLite 和 MySQL 分别以本端原版为准。每端先从相同输入还原两份原版独立自比，再用第三份执行候选、重启及原版续写。原版自比和候选结果分列。覆盖非空文件、空对象、嵌套目录、跨目录移动、批量、重名、失败及原版接管。核对调用原文、类型、提交、对象内容与归属、统计、事件、重启和已有共享关系，按端列出未验边界。

记录测试进程身份、输入和输出摘要、实际执行步数、失败与未验证项。单测不能替代双端原版运行结果。

## 输入和对照方法

[夹具代码](../../tests/local_transfer_fixture.py)锁定在 `3075e41345794127f2d64e723bf29c97b86084d3`，本轮使用 Rust 主工作树 `9f531f134847a590691ded281dfe270bd45fef38` 的 `ci/baseline`。复用[共享路径造数](../../tests/virtual_paths_fixture.py)，从 v2 `granted` 还原 SQLite，在 MySQL 8.4 上使用锁定 C 的建库 SQL 和对应业务行。每端原版造数 12 步。来源库的 `/archive/item/payload.txt` 是 [v6 的 69 字节文件](../../fixtures/v6/cross-move-content.txt)，`/archive/item`、`/archive/sibling/deeper`、`/team/nested` 三个目录分别向个人授予 `r`、向组 2 授予 `rw`。

每份副本从同一后端的停服输入恢复。造数和四个回放阶段均独立启动进程，交接前停服并导出。MySQL 还要检查容器镜像以及每份副本与造数实例的 UUID 各不相同。传入 `run(replay, backend, candidate, sql_dir=sql_dir)` 时，前两份 C 自比全部通过才启动第三份副本。候选工厂 `candidate(root, db)` 只负责第三份的前两个阶段。后两个阶段由原版 C 接管。

[探针](../../tests/repo_trash_probe.py)核对二进制路径及摘要、配置、原版 Python 客户端、socket 对端 PID 和实际请求。每次调用仅发送一次，原始响应与原版解码值分开核对。每个成功写入后先取业务行快照，再等分支、统计、虚拟库映射和名称收敛，上限 30 秒。直接写入要在返回时发布。传播提交允许先更新分支，再更新库摘要和基准。共享目录改名则先推进路径和基准。两张统计表必须对应同一已发布版本。

[对象检查](../../tests/local_transfer_objects.py)从已有树推导目标和源目录的变化，检查同库移动先插入后删除时的中间根、文件大小和修改人、祖先时间、目录排序、逻辑库提交和来源库 FS 的完整字节。提交 ID 不含父 ID，另核对完整父链、作者和说明。每步清点新增对象，保留所有旧对象和块。停服时复核对象清单、业务表及主键、其他表和模式、MySQL 自增计数。回读检查个人和组权限、来源与视图中的文件路径、块列表、库大小和事件队列。

## 实测行为

| 阶段 | 每份调用数 | 主要场景 | 停服后的提交 / FS / 块 |
| --- | ---: | --- | --- |
| 造数 | 12 | 原版创建来源库、文件和三个共享视图 | 25 / 23 / 1 |
| 首启 | 102 | 50 个错误请求、创建空文件、规范化、同目录批量复制、跨目录批量移动、覆盖和复制嵌套目录 | 31 / 37 / 1 |
| 重启 | 86 | 来源与虚拟库双向复制、移动，虚拟库内文件改名，跨目录移动非空共享目录 | 44 / 58 / 1 |
| C 接管 | 73 | 从改名后的视图复制文件回来源库，再把来源库空文件移入该视图 | 48 / 65 / 1 |
| C 再次重启 | 33 | 回读接管前后的文件、权限、大小、块和空队列 | 48 / 65 / 1 |

- 成功复制和移动均返回 `{"ret":{"background":false,"task-id":null}}`，原版客户端解码为 `task_id`。本组覆盖 `need_progress=1, synchronous=0` 和 `need_progress=0, synchronous=1`。相对路径及多余尾斜杠可接受，JSON 名单中的分解字符规范化为 `Café.txt`。重名复制落为 `Café (1).txt`，提交说明仍为 `Added "Café.txt" and 1 more files`。批量移动说明采用源名单第一项。用非空文件覆盖空文件时，来源库大小不变，文件数减一。
- 50 次错误的 `ret` 都是 `null`。两种方法各检查空参数早于 UUID、库存在性早于名单解析、名单长度早于查文件、源项早于目标项、目录不能移入或复制到子目录。缺失源目录为 516 和 `Path does not exists /missing`。同库移动缺失目标目录为 503 和 `move file failed`，复制或向虚拟库移动遇到缺失目标目录为 500 和 `Failed to cp file`。整批错误后核对业务行、对象和空事件队列。
- 来源和虚拟库互移时先发布目标新增，再发布源删除，最后在来源库合并虚拟库中的变化。每次移库有两个来源库事件，顺序与来源提交一致。虚拟库内改名的直接说明为 `Moved "from-origin.txt"`，来源自动说明为 `Renamed "from-origin.txt".` 并带末尾换行。将共享目录从 `/archive/item` 移到 `/team/relay` 后，保留同一视图和授权，视图名称变为 `relay`，库描述为 `Changed library name`，提交说明为 `Changed library name or description`。视图根和统计头保持原值，基准指向新来源提交。
- 每份回放共新增 23 个提交，逐条核验来源库的 17 个 `repo-update` 事件。原版接管后来源库共 483 字节、8 个文件，改名视图共 138 字节、3 个文件，零字节文件的 ID 为 40 个零。再次重启时提交、对象与表均保持不变。

## 双端原版结果

使用原版镜像 `sha256:d0a09ed3854996b258327ad1a6f1a380a4e1a6bc898f4d80f30059637cd06576`，构建选项为 `--prefix=/opt/c --disable-static --disable-fuse`。`/opt/c/bin/seaf-server` 的 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，实际加载的 `/opt/c-src/python/seafile/rpcclient.py` 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。

| 后端 | 两份 C 自比及重启、C 续写 | 停服输入 SHA-256 | JSON 报告 SHA-256，含末尾换行 |
| --- | --- | --- | --- |
| SQLite | 每份 294 步通过 | `24fdeeaa70d1e143d4b6ad1bf0d032a6c97f9277d815cc01c62720c324fc2619` | `66d1cd3956a6647274b678f554f5af256c498f88f05ec5fd9ee8178bc4fc57ea` |
| MySQL 8.4.13 | 每份 294 步通过 | `ede9d572c56ad30010a6d57bf5e760053c80182b20207e351763501636c62ef7` | `8e686c804db02127e96b2efea595b9ec3a73644ea4294f132fcf637c9babc6af` |

各端独立验收后，造数 12 步的 `replay.digest(report["source"]["cases"])` 均为 `5302c6d3e7acd4573156948f3e3945016f1e8119d078491c1108bc8b814020d3`。每份 294 步的 `replay.digest(report["cases"])` 均为 `f624a01a4cd3167b895da0c8329f984bd411f75979068b62dc21d8a19548ae56`。完整报告另含本轮实例、帧、实际提交、对象和业务行摘要。

Python 3.15.2 运行 `tests` 的 257 项与 `environments/rust` 的 9 项测试全部通过。[8 项专项单测](../../tests/test_local_transfer_fixture.py)覆盖名单及参数、错误顺序、漏掉移动中间根、错放存储库、错误时间、同提交 ID 下的错误父链、统计和映射抢先发布、事件缺失或乱序，以及原版自比失败后禁止启动候选。

**待确认**　上表仅记录两端各自的 C 自比及 C 数据接管。Rust 候选和 C 接管 Rust 数据由 Rust 仓库单独记录。两端均未覆盖加密库、并发冲突、故障中断、同一批内多次重复同名、独立存储库间的后台任务与取消。
