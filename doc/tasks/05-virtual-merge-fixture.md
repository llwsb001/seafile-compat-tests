# 阶段 5 · 回放来源库和虚拟库之间的双向写入

## 范围与依赖

从原版运行结果建立独立断言，保留冻结输入。依据锁定 C 的 `server/virtual-repo.c:613–638,819–1160` 和 `server/repo-op.c`，在原 RPC 的写入点调度虚拟库合并。保留逻辑库与存储库的区别、排队与去重、无改动、单侧改动、两侧改动、兄弟和嵌套库的传播顺序。路径消失时的改名和清理由同轮独立任务补齐。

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
import virtual_merge_fixture
print(replay.canonical(virtual_merge_fixture.run(replay, sys.argv[1])))
PY
done
```

双端各两份原版自比、另加候选一份。用原版构造已知来源与虚拟库，分别从两侧写，核对共享与非共享路径、对象实际落点、合并提交、基准、事件、统计、重启及 C 接管后的续写。含双方改动、同名冲突与多视图，分别记录已覆盖的操作与剩余边界。

原版自比、候选对照和 C 接管分别记录，包含程序和输入身份、步骤结果、等待后台任务的条件和未验证项。

## 回放方法

[夹具入口](../../tests/virtual_merge_fixture.py) 的调用方式为 `run(replay, backend, candidate=None, *, sql_dir=None)`。从 v2 的 `granted` 快照和 v6 的来源库请求开始。SQLite 复制冻结的五个数据库，MySQL 使用锁定的安装 SQL 和相同业务行。两个原版进程先后执行 21 次造数调用，第二个进程从第一个的停服导出继续写。

1. 原版建立来源库，写入 `/archive/item/payload.txt` 的 69 字节冻结样本，再建立 `/team`、`/team/nested` 和 `/archive` 三个虚拟库。记录此时的来源 master 作为共同基准。
2. 对 `/archive` 和 `/team` 调用 `set_base_commit`，暂用合法但不存在的提交 ID。原版允许此操作。来源库覆盖 `payload.txt`，新增 `local.txt` 和 `/team/alpha.txt`，归档虚拟库新增 `remote.txt`。缺失基准时写入仍提交且统计更新，另一侧不跟随。停服后用这份分叉输入独立还原各副本，避免以线程执行先后决定分叉。
3. 同一后端先执行两份 C 自比。传入 `candidate(root, db)` 时，在自比通过后用第三份副本执行前两阶段，再交给原版 C。每个阶段只启动一个服务端核心，下个阶段使用上一进程停服后的完整导出。MySQL 每份副本有独立实例。

| 阶段 | 每份调用 | 新提交 | 来源库事件 | 核对内容 |
| --- | ---: | ---: | ---: | --- |
| 首次运行 | 30 | 4 | 2 | 恢复归档基准，虚拟库覆盖同名文件，引发双方合并。再写无关目录，检查缺失文件和同内容覆盖 |
| 重启 | 62 | 11 | 4 | 回读冲突与尚未同步的 `alpha.txt`，恢复团队基准，由虚拟库写 `beta.txt`。来源新增、嵌套子库新增、父视图覆盖后逐次验证传播 |
| C 接管 | 66 | 5 | 2 | 回读全部视图，通过来源库覆盖 `team.txt`，通过嵌套子库新增 `takeover.txt` |
| C 再次重启 | 30 | 0 | 0 | 核对来源、各视图、冲突块和路径隔离，确认表、统计和对象与接管停服时相同 |

## 判断依据与原版观察

- 每个进程核实镜像、程序路径与摘要、配置、后端、原版客户端和 socket 对端。原客户端每次只发一次请求。先核对实际参数、原始响应字节及解码，再将已核实的动态值换为符号。各阶段另记实际请求、响应和解码的组合摘要。
- 文件写入后在下一次 RPC 前读取 18 张业务表。首次采样要求直接写入的分支和摘要已发布，允许该采样已包含后台合并。统计只接受同一版本的大小、头和文件数。后续仅轮询数据库，等待变更分支、对应的 `RepoSize.head_id` 和受影响视图的 `base_commit`，上限 30 秒。逐行检查收敛结果及主键，事件和回读批次后复查。停服导出还核对其余表、模式和自增计数。
- [对象探针](../../tests/virtual_merge_probe.py) 逐次检查旧对象字节未改并收集新增对象。[对象断言](../../tests/virtual_merge_objects.py) 从输入内容和实测窗口内的时间重建块、文件、沿途目录和提交，复算 ID，检查完整原文、父链、作者、说明与存储库归属。逻辑库各存自己的提交，FS 和块均归来源库。缺失文件返回 503，同内容覆盖返回原文件 ID，二者都没有新增对象、改表或更新事件。
- 冲突时，原名保留来源端内容，虚拟端内容保存到 `payload (SFConflict writer@example.test 年-月-日-时-分-秒).txt`。时间取虚拟端文件的 mtime，锁定镜像为 UTC。两侧各自新增的文件均保留。无冲突分叉合并后两侧均有 `alpha.txt` 和 `beta.txt`。两种分叉都先出现直接写入的虚拟库提交，再分别出现虚拟库与来源库的单亲合并提交。自动更新的作者取对侧上一次提交作者。
- 写入嵌套子库时，来源库和父视图均跟随。父视图覆盖子目录内文件时，来源库和子视图也都跟随。未变子树的视图保留原基准。每次来源 master 推进只出现一条指向该提交的 `repo-update` 事件。每阶段末按提交、FS、块计数，造数为 28、32、5，首次运行后为 32、41、7，重启写入后为 43、56、11，C 接管后为 48、63、13。最终来源库有 10 个文件、60 字节。

## 验证记录

夹具提交 `4b171dd2ab918efd362d4200793a9f66d3efa398`，Rust 回放库 `5d2e5b821cd0770735ccc5c5ee40ce3b96275da1`。Python 3.15.2 下 `tests` 240 项、`environments/rust` 9 项通过，含 [9 项合并专项](../../tests/test_virtual_merge_fixture.py)，检查错误父链、错放对象、目录时间、统计混用、事件引用、漏步和重复实例等。

原版构建选项为 `--prefix=/opt/c --disable-static --disable-fuse`。原版镜像 SHA-256 为 `d0a09ed3854996b258327ad1a6f1a380a4e1a6bc898f4d80f30059637cd06576`，实际 `/opt/c/bin/seaf-server` 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，实际加载的 `/opt/c-src/python/seafile/rpcclient.py` 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。

两端各两份原版通过自比。每端的 21 次造数调用摘要为 `a4aa3acc4e9299af43135b942ae2d7627f24ecc491ce703469d7d3f1c36aaecc`，每份四阶段共 188 次调用，`cases` 摘要为 `fcc05e4f0ab82bc683f0acf7b652b13b0e0e234ea57dce5df1df10cf12ba9fa2`。下表为本轮 SHA-256，输入含动态生成的库 ID 和时间。

| 后端 | 两份副本共用的停服输入 | 完整 JSON 报告（含末尾换行） |
| --- | --- | --- |
| SQLite | `e5ff86b2adc344db6ad8e9e548d9cd6aa4686c914937e7c878c6a2e258d0810a` | `f31e5b22103258dbcbcc12f9a9ef3b7088f74e778e426da17487cfc25eaaf106` |
| MySQL 8.4.13 | `401f379ff92ae02a9b55c5dbb79b307e6ee975cc97bf43275a97e783d3968cb7` | `475c31de9a95d180c467af322b22cf5261fa246d38c9cbc443fb1792d35eee52` |

开发时 SQLite 首轮在 C 接管后的嵌套新增等待 30 秒未收敛，当时缺少逐表诊断，具体原因待确认。同一版本带诊断复跑通过。现保留第一次即时采样，后续 SQLite 每秒采样一次以减少与原版写事务争锁的机会，并在超时时列明未推进的分支、统计头或基准。没有重发写入或延长上限。表中为调整后的完整回放。

另在 SQLite 和 MySQL 分别以 `candidate=replay.CServer` 运行进程身份负对照。两端均先完成两份原版自比，第三份在发送业务请求前按预期报「进程、后端或客户端不符」。

**待确认**　本页记录同端原版自比和原版间的停服交接。Rust 候选的 92 次调用以及原版接管候选数据后的 96 次调用由 Rust 仓库专项脚本验证。串行回放能检测重复提交、对象和事件，未单独观测调度器内部的排队去重及并发上限。加密库、并发写竞争、故障注入、其它写入口未覆盖。路径改名和消失由独立任务验证。

## 首轮审查后的复验

初版即时检查分别接受各表的新旧值，可能漏掉先推进基准或统计、随后才发布分支的错误。修订提交 `90e956a31465845647acb8d56d7a0b832615e866` 按 `common/branch-mgr.c:364–370,485–487`、`server/virtual-repo.c:935–1034` 和 `server/size-sched.c:331–345,400–404` 检查首个一致快照。允许已发布分支的库信息或统计稍后更新。来源和虚拟分支都已发布才可推进基准，统计只可引用已发布的版本。双边分叉时须先完成虚拟库的合并提交才可更新来源。

新增两个测试，分别注入基准、库信息或统计提前更新，以及来源提交早于虚拟合并提交的状态。专项 11 项、兼容测试总计 242 项、适配测试 9 项通过。使用上述命令重跑两端各两份原版，各 188 步，协议摘要与上表一致。

| 后端 | 修订后共用的停服输入 SHA-256 | 修订后完整报告 SHA-256（含末尾换行） |
| --- | --- | --- |
| SQLite | `56e7647b5173e44e78fc8e6a3dec391e5829e9c61b5804a3ac6eb0eae769e29b` | `64699d2e3ca8a9f2c576ee6c7e66caa8e10453f752bcc631e2cdbc70e255e2d3` |
| MySQL 8.4.13 | `cea874f273b133cbb9d8d813a8f1f79b81953c5dad890aa82feaa4c5a2aefcc7` | `ba7bd574cc09721b4efc69ad3fc203ede6661ffac80a67aa546c197781c80897` |
