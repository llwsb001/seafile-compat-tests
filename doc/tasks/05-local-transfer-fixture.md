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

[夹具代码](../../tests/local_transfer_fixture.py)初版为 `3075e41345794127f2d64e723bf29c97b86084d3`，本轮使用 Rust 主工作树 `9f531f134847a590691ded281dfe270bd45fef38` 的 `ci/baseline`。复用[共享路径造数](../../tests/virtual_paths_fixture.py)，从 v2 `granted` 还原 SQLite，在 MySQL 8.4 上使用锁定 C 的建库 SQL 和对应业务行。每端原版造数 12 步。来源库的 `/archive/item/payload.txt` 是 [v6 的 69 字节文件](../../fixtures/v6/cross-move-content.txt)，`/archive/item`、`/archive/sibling/deeper`、`/team/nested` 三个目录分别向个人授予 `r`、向组 2 授予 `rw`。

每份副本从同一后端的停服输入恢复。造数和四个回放阶段均独立启动进程，交接前停服并导出。MySQL 还要检查容器镜像以及每份副本与造数实例的 UUID 各不相同。传入 `run(replay, backend, candidate, sql_dir=sql_dir)` 时，前两份 C 自比全部通过才启动第三份副本。候选工厂 `candidate(root, db)` 只负责第三份的前两个阶段。后两个阶段由原版 C 接管。

[探针](../../tests/repo_trash_probe.py)核对二进制路径及摘要、配置、原版 Python 客户端、socket 对端 PID 和实际请求。每次调用仅发送一次，原始响应与原版解码值分开核对。每个成功写入后先取业务行快照，再等分支、统计、虚拟库映射和名称收敛，上限 30 秒。直接写入要在返回时发布。传播提交允许先更新分支，再更新库摘要和基准。共享目录改名则先推进路径和基准。两张统计表必须对应同一已发布版本。

[对象检查](../../tests/local_transfer_objects.py)从已有树推导目标和源目录的变化，检查同库移动先插入后删除时的中间根、文件大小和修改人、祖先时间、目录排序、逻辑库提交和来源库 FS 的完整字节。提交 ID 不含父 ID，另核对完整父链、作者和说明。每步清点新增对象，保留所有旧对象和块。停服时复核对象清单、业务表及主键、其他表和模式、MySQL 自增计数。回读检查个人和组权限、来源与视图中的文件路径、块列表、库大小和事件队列。

## 初版线性提交的实测行为

| 阶段 | 每份调用数 | 主要场景 | 停服后的提交 / FS / 块 |
| --- | ---: | --- | --- |
| 造数 | 12 | 原版创建来源库、文件和三个共享视图 | 25 / 23 / 1 |
| 首启 | 102 | 50 个错误请求、创建空文件、规范化、同目录批量复制、跨目录批量移动、覆盖和复制嵌套目录 | 31 / 37 / 1 |
| 重启 | 86 | 来源与虚拟库双向复制、移动，虚拟库内文件改名，跨目录移动非空共享目录 | 44 / 58 / 1 |
| C 接管 | 73 | 从改名后的视图复制文件回来源库，再把来源库空文件移入该视图 | 48 / 65 / 1 |
| C 再次重启 | 33 | 回读接管前后的文件、权限、大小、块和空队列 | 48 / 65 / 1 |

- 成功复制和移动均返回 `{"ret":{"background":false,"task-id":null}}`，原版客户端解码为 `task_id`。本组覆盖 `need_progress=1, synchronous=0` 和 `need_progress=0, synchronous=1`。相对路径及多余尾斜杠可接受，JSON 名单中的分解字符规范化为 `Café.txt`。重名复制落为 `Café (1).txt`，提交说明仍为 `Added "Café.txt" and 1 more files`。批量移动说明采用源名单第一项。用非空文件覆盖空文件时，来源库大小不变，文件数减一。
- 50 次错误的 `ret` 都是 `null`。两种方法各检查空参数早于 UUID、库存在性早于名单解析、名单长度早于查文件、源项早于目标项、目录不能移入或复制到子目录。缺失源目录为 516 和 `Path does not exists /missing`。同库移动缺失目标目录为 503 和 `move file failed`，复制或向虚拟库移动遇到缺失目标目录为 500 和 `Failed to cp file`。整批错误后核对业务行、对象和空事件队列。
- 本轮线性结果中，来源和虚拟库互移时先发布目标新增，再发布源删除，最后在来源库合并虚拟库中的变化。每次移库有两个来源库事件，顺序与来源提交一致。虚拟库内改名的直接说明为 `Moved "from-origin.txt"`，来源自动说明为 `Renamed "from-origin.txt".` 并带末尾换行。将共享目录从 `/archive/item` 移到 `/team/relay` 后，保留同一视图和授权，视图名称变为 `relay`，库描述为 `Changed library name`，提交说明为 `Changed library name or description`。视图根和统计头保持原值，基准指向新来源提交。
- 每份回放共新增 23 个提交，逐条核验来源库的 17 个 `repo-update` 事件。原版接管后来源库共 483 字节、8 个文件，改名视图共 138 字节、3 个文件，零字节文件的 ID 为 40 个零。再次重启时提交、对象与表均保持不变。

## 初版双端原版结果

使用原版镜像 `sha256:d0a09ed3854996b258327ad1a6f1a380a4e1a6bc898f4d80f30059637cd06576`，构建选项为 `--prefix=/opt/c --disable-static --disable-fuse`。`/opt/c/bin/seaf-server` 的 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，实际加载的 `/opt/c-src/python/seafile/rpcclient.py` 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。

| 后端 | 两份 C 自比及重启、C 续写 | 停服输入 SHA-256 | JSON 报告 SHA-256，含末尾换行 |
| --- | --- | --- | --- |
| SQLite | 每份 294 步通过 | `24fdeeaa70d1e143d4b6ad1bf0d032a6c97f9277d815cc01c62720c324fc2619` | `66d1cd3956a6647274b678f554f5af256c498f88f05ec5fd9ee8178bc4fc57ea` |
| MySQL 8.4.13 | 每份 294 步通过 | `ede9d572c56ad30010a6d57bf5e760053c80182b20207e351763501636c62ef7` | `8e686c804db02127e96b2efea595b9ec3a73644ea4294f132fcf637c9babc6af` |

各端独立验收后，造数 12 步的 `replay.digest(report["source"]["cases"])` 均为 `5302c6d3e7acd4573156948f3e3945016f1e8119d078491c1108bc8b814020d3`。每份 294 步的 `replay.digest(report["cases"])` 均为 `f624a01a4cd3167b895da0c8329f984bd411f75979068b62dc21d8a19548ae56`。完整报告另含本轮实例、帧、实际提交、对象和业务行摘要。

Python 3.15.2 运行 `tests` 的 257 项与 `environments/rust` 的 9 项测试全部通过。[8 项专项单测](../../tests/test_local_transfer_fixture.py)覆盖名单及参数、错误顺序、漏掉移动中间根、错放存储库、错误时间、同提交 ID 下的错误父链、统计和映射抢先发布、事件缺失或乱序，以及原版自比失败后禁止启动候选。

**待确认**　上表仅记录两端各自的 C 自比及 C 数据接管。Rust 候选和 C 接管 Rust 数据由 Rust 仓库单独记录。初版这两次回放均未覆盖加密库、并发冲突、故障中断、同一批内多次重复同名、独立存储库间的后台任务与取消。

## 复审发现的双亲提交与修复

初版两端自比均通过，随后 #107 复审在 SQLite 原版 `C-move` 复现了一次失败。该副本的来源分支发布 `bb063b7ce9e89b245bc20d321a6ad425d4e2c5fc`，根为 `8d2086e279a40a863ab70c50769c33a1852c3817`，第一亲本为 `774369c879f097fa7aa2d4b2820c3b04ba286108`，第二亲本为 `bc1279e506bad5ade5903fb4c1eaf10c8ca201a8`，提交说明为 `Auto merge by system`，带 `new_merge=1`。初版固定要求回写提交为线性父链，误拒了这个原版结果。该失败保留在这里，下面的复验使用全新的隔离输入。

锁定 C 的 `server/repo-op.c:3631–3634` 在删除来源文件前已调度目标虚拟库合并。`server/virtual-repo.c:951–968` 按异步线程读到的来源头回写子树，并把基准设置为这次回写实际发布的提交。根据 `server/repo-op.c:448–455,475–531,599–600`，删除与回写可能各自在同一旧头上创建提交，抢先更新分支的一方成为第一亲本，另一方原本创建的提交成为第二亲本。两处变更位于不同的顶层目录，按 `common/merge-new.c` 的三方目录合并规则分别保留变更一侧的条目。

| 虚拟库新增后的来源发布顺序 | 第二亲本（如有） | 最终视图基准 |
| --- | --- | --- |
| 先删除，再回写或由回写线程合并 | 未发布的回写提交 | 来源最终头 |
| 先回写，再删除或由删除线程合并 | 未发布的删除提交 | 来源第一条发布的回写提交 |

修复提交 `90919793bd1d75d0c98cae72cee0ecfab7c10d6d` 只对 `move-into-view` 和 `C-move` 接受这两种顺序。在线性结果中，第二条发布基于第一条继续计算。遇到双亲时，分别从原来源头重建删除和回写分支，逐字核验各自的目录、提交、时间和相同父 ID。再从两棵已验树保留各自改动的子目录项，复算合并根、合并提交及两个父 ID。合并时间须晚于或等于两个亲本的创建时间，直接删除必须在请求返回前发布。回写先发布时，首次快照中的同步删除也必须已经完成，仅允许基准与统计暂时滞后。

每次仍只有三条实际发布的提交。报告在合并节点下另列 `second_parent` 和 `new_merge`，`automatic` 表示是否由回写线程创建。未发布的第二亲本须有独立的提交和根对象，不得出现在即时统计、事件或视图基准中。两个来源事件逐条匹配发布的来源提交并检查顺序和时间。每命中一次双亲，线性结果之外多一个提交对象和一个来源 FS 根，协议步骤数和摘要不变。

### 修复后双端常规复验

| 后端 | 两份 C 自比及重启、C 续写 | 停服输入 SHA-256 | JSON 报告 SHA-256，含末尾换行 |
| --- | --- | --- | --- |
| SQLite | 每份 294 步通过 | `635721648a1e64cad943ddef69486c605c99bda8de4e082e94a3a2d5288cadc4` | `6fa1fa498424700c9711b69ababffdbe3be946a7773f84a4ff66aad6120db632` |
| MySQL 8.4.13 | 每份 294 步通过 | `27509cbca828ab92ffa1b5dd05da358c1bc955a3b70bb3344dcac12192809368` | `21e360704e38c35ead5642b58596b70f9c94f9d1582def6405b4f7e962f2f51a` |

常规复验四份原版副本的 8 次来源移入视图均为先删除后回写的线性结果，造数、协议摘要和对象数与初版线性结果一致。单测共通过 262 项及 Rust 启停环境 9 项，包含 13 项复制移动专项测试。两个移动场景分别构造两种发布顺序下的线性及双亲对象，反例覆盖同基点不符、分支树或合并树错误、第二亲本对象缺失、缺少合并标记、错误基准、未发布的统计及发布超时。

**常规复验局限**　这四份常规副本未再次自然触发双亲，不能从这些结果推断其出现频率。SQLite 不启用 MySQL 行锁控制。两个互不重叠路径之外的并发冲突、更多写入方或多次冲突重试仍待确认。

### MySQL 双亲定向复验

`0ba2760b1b4743a7ad142dbd6fbc8e188504a366` 增加隔离副本专用的行锁控制。只在两次来源移入视图时，独立事务用 `SELECT … FOR UPDATE` 锁定来源库的 master 并核实旧头。只发一次移动，观察到专用实例中有两个不同事务在 Branch 或 GCID 上等待后回滚放行。未观察到等待、未出现双亲、提交或映射与复算不一致均判失败。启动命令如下。

```sh
PYTHONPATH="$PWD/tests:$RUST" uv run --offline --no-cache python -B - <<'PY'
from ci.baseline import replay
import local_transfer_fixture
print(replay.canonical(local_transfer_fixture.run(replay, "mysql", force_race=True)))
PY
```

MySQL 8.4.13 的两份隔离 C 副本各通过 294 步。两份的两次移动均先发布删除，再由回写线程合并。重启写入后分别有 45 个提交、59 个 FS、1 个块，接管续写后为 50 个提交、67 个 FS、1 个块。4 个未直接发布的第二亲本分别从旧头复算，来源事件每份仍为 17 条。停服输入 SHA-256 为 `10f30fc4dc8f4a35887c0f31e5006475f05d95afcbfaae8672715647515bed97`，完整 JSON 报告含末尾换行的 SHA-256 为 `e13e8c18d5f5be2e2a47b267200fd263fe528ab73c616570ecaf5009b1592dbb`。协议摘要与常规复验一致。

兼容单测 267 项、Rust 启停环境 9 项通过。仅定向覆盖专用 MySQL 实例，先回写再删除的顺序在本次定向复验中仍仅有构造测试。
