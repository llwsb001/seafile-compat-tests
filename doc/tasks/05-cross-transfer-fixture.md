# 阶段 5 · 回放跨库复制移动及进度和取消

## 范围与依赖

用原版造数和两份独立 C 自比确定断言，保持冻结样本不变。按锁定 C 的 `server/repo-op.c:2301–2779,3080–3115,3231–3446,3640–3689`、`server/copy-mgr.c`、`common/rpc-service.c:3041–3205`，接入不同库间的同步和后台复制移动，以及 `get_copy_task`、`cancel_copy_task`。核对递归复制、块和 FS、配额、数量与大小限制、提交顺序、原库删除、进度和结束后取回行为。与同库任务共用原 RPC 入口和目录发布，保留加密与旧版数据的后续专项验收。

原版服务、建库 SQL 和 Python 客户端均固定到 `6b13248efe65bf743883998050197dd80839843b`。将 `RUST` 指向包含 `ci/baseline/c_server.py` 固定 `WEB_COPY` 配置的 seafile-server-rs 工作树，复用其中的原版隔离环境和本仓库的 Rust 启停适配。所有写入仅在隔离副本中执行。每次交接先停服并导出一致快照，原版与 Rust 禁止同时写入同一份数据。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
reports=$(mktemp -d) || exit 1
for backend in sqlite mysql
do
    PYTHONPATH="$PWD/tests:$RUST" uv run --offline --no-cache python -B - "$backend" > "$reports/$backend.json" <<'PY' || exit 1
import sys
from ci.baseline import replay
import cross_transfer_fixture
sys.stdout.write(replay.canonical(cross_transfer_fixture.run(replay, sys.argv[1])))
PY
done
```

SQLite 和 MySQL 分别以本端原版为准。每端先从相同输入还原两份原版独立自比，再用第三份执行候选、重启及原版续写。原版自比和候选结果分列。在隔离库中覆盖跨库成功、错误、只复制与移动、同名处理、目录和多文件、跟踪与不跟踪进度、任务取消及取回。对比响应、持久化、源与目标各自的提交和统计、事件、重启和原版接管。不得把未捕获的取消时序计作通过。

记录测试进程身份、输入和输出摘要、实际执行步数、失败与未验证项。单测不能替代双端原版运行结果。

## 输入、调度与交接

[回放夹具](../../tests/cross_transfer_fixture.py)及[容器探针](../../tests/cross_transfer_probe.py)锁定在 `4b1606d7d21c95507459c433d6f0c23ae232be3d`。SQLite 使用 v2 的 `granted` 副本。MySQL 用锁定 C 的建库脚本装入同一批合成业务行。每端由原版单独执行 12 次造数请求，前六次沿用 [v6 跨库移动输入](../../fixtures/v6/cross-library-move.json)和[原始响应与客户端解码](../../fixtures/v6/cross-library-move.expected.json)。另外写入一个空文件、28 字节的第二个文件和 1 MiB 文件，再设置并检查配额。两库拥有者相同，操作人不同，递归复制后文件的修改人必须随之改变，修改时间保留源值。

只放行固定追加配置 `[web_copy]\nmax_files=3\nmax_size=1\n`。组合一个含两个文件的目录和一个文件，恰好到达文件数上限，允许复制。再增加一个文件时的任务失败原因为 `Too many files`。大文件和另一个文件合计超过 1 MiB 时为 `Folder or file size is too large`。单独复制该大文件时大小未超限，目标拥有者用量加上文件大小恰好等于配额，返回 `Quota is full`。三者进度均为 0/0。若文件已复制而目标父目录不存在，失败进度为 1/1，错误为 `Internal error when copy or move`。

取消用例先对第二个文件的源 FS 对象取得 Linux 写租约。若容器复制保留了宿主 UID，探针仅在临时副本中改为自己的 UID，退出时恢复。后台尝试打开该对象会触发 `SIGIO`。探针最多等 10 秒，收到信号后先从实际任务读到 1/2，再依次调用两次取消，最后释放租约。缺信号、缺进度或响应不同均失败。此时目标库只新增首个文件的 FS 和块，块与来源同卷硬链接。两库都没有发布提交、改变统计或产生事件。

调用 `run(replay, backend, candidate, sql_dir=sql_dir)` 时，两份 C 自比通过后才还原第三份。工厂 `candidate(root, db, config_append=CONFIG)` 负责第三份的前两个阶段，随后交还 C。每份从同一后端停服输入恢复。所有服务实例核对容器、进程、执行文件、配置、原版客户端及连接对端，MySQL 另核对隔离网络、实例 UUID 和镜像。每次交接前均停服导出。

## 双端原版实测

| 阶段 | 每份调用数 | 检查结果 | 停服后的提交 / FS / 块 |
| --- | ---: | --- | --- |
| 独立造数 | 12 | 源库 1,048,742 字节、5 个文件，目标库 0 字节、1 个文件 | 24 / 24 / 3 |
| 首启 | 98 | 9 次复制、7 次移动，含失败、受控取消、跟踪与不跟踪任务 | 34 / 42 / 5 |
| 重启 | 22 | 读取两库、文件及块，未取回的已完成任务消失 | 34 / 42 / 5 |
| C 接管 | 44 | 先回读，再反向移动两个非空文件，两库都可续写 | 36 / 44 / 5 |
| C 再次重启 | 20 | 源库 1,048,673 字节、3 个文件，目标库 373 字节、8 个文件 | 36 / 44 / 5 |

- 已完成的成功任务在取回前调用取消返回 -1。运行中取消返回 0，再次取消返回 -1。成功、失败和取消三种终态均只能取回一次，之后查询返回空值，取消返回 0。无进度的后台请求返回 `background=true` 和空任务 ID。
- 同步移动的覆盖参数有效，后台移动传入同一参数仍将文件改名为 `report (2).txt`。复制后的空文件有独立 FS，ID 为 `c5d52a60cac7b22bb1d170f10d7a848a8d9583af`。每次移动均先发布目标，再发布来源删除，事件顺序一致。
- 每次传输都逐字核对响应及原版解码，检查首次采样和最终业务行。成功写入的分支及统计收敛最多等 30 秒。逐个复算文件、目录、提交和块，另查提交父链、事件、硬链接及旧对象完整性。每次停服后核对对象清单、表数据、索引和自增计数。

镜像为 `sha256:d0a09ed3854996b258327ad1a6f1a380a4e1a6bc898f4d80f30059637cd06576`，构建选项为 `--prefix=/opt/c --disable-static --disable-fuse`。`/opt/c/bin/seaf-server` 的 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，加载的 `/opt/c-src/python/seafile/rpcclient.py` 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。

| 后端 | 两份 C 自比、重启和 C 续写 | 停服输入 SHA-256 | 本次报告 SHA-256，不含末尾换行 |
| --- | --- | --- | --- |
| SQLite | 每份 184 步通过 | `8d9a5949359cf8a9091a7195d25c2f0d5b1fda3f9295a608d679cacaa7eb2967` | `d998c4be3ee0698b32574c38f6c19366dc9580314534ef56c6c01253af8e5b6d` |
| MySQL 8.4.13 | 每份 184 步通过 | `d0bed25d7d1e712a3e31f40e9e10579b05609c9710b85c73a8750e2ed839b9ef` | `fd013c08568a6347e057899309b4a2d553cfe76b40ba6ebb19de2e8348b22e26` |

两端独立生成的造数调用摘要均为 `7121ed4573daf1fa6f5f48ebfa0549db8c352c6d7f6dcc47e01b1031ff5210b6`，184 步协议摘要均为 `efb2a39940d3b15e76d1a11df2bc1d4fb710c2d951a54f77fe7a77000d1c2359`。每端前两阶段共 120 步，含 21 次进度查询和 16 次取消。原版接管及重启占 64 步。兼容库 258 项测试和 Rust 启停适配的 10 项测试全部通过，含 [9 项跨库单测](../../tests/test_cross_transfer_fixture.py)。

**待确认**　此处仅报告两端独立的 C 自比和 C 数据接续。Rust 候选及 C 接管 Rust 数据的结果由 Rust 仓库另记。加密库、v0、跨卷复制、GC 并发和进程中断恢复不在本组覆盖范围内。
