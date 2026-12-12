# 阶段 4 · 验证库、文件及目录历史恢复的双库行为

## 范围与依赖

冻结第 18、47、48 项的历史请求与副作用。用同一基线 C 造出有内容和空目录的多个历史版本，按实际 C 请求顺序及错误映射回放。覆盖旧根与当前根、文件和目录路径、冲突及缺失，分别验证重启、原版接管和继续写入。复用 v8 `repo-revert` 的 `owner-rollback` 和 `file-restore` 的 `ordinary`、`recreate_parents`、`readonly`、`no_grant`。虚拟库在阶段 5 联合验证。

原版服务、SQL 与 Python 客户端锁定提交 `6b13248efe65bf743883998050197dd80839843b`。将 `RUST` 指向 Rust 主工作树。由其中的 `ci/baseline` 生成隔离副本，回放入口支持 `run(replay, backend, candidate=None, *, sql_dir=None)`。SQLite、MySQL 分别对照，两份同端 C 通过后才测试候选。所有写入仅在专用副本执行，交接时先停服并导出，禁止 C 与 Rust 同时写入同一数据。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
for backend in sqlite mysql
do
    PYTHONPATH="$PWD/tests:$RUST" uv run --offline --no-cache python -B - "$backend" <<'PY' || exit 1
import sys
from ci.baseline import replay
import history_restore_fixture
print(replay.canonical(history_restore_fixture.run(replay, sys.argv[1])))
PY
done
```

核对每次历史恢复新增或保留的所有对象、完整父链、重名选择、事件、容量、文件数、旧数据可读性和权限。独立验证响应原文和原版 Python 可用的解码结果。

记录两端的程序身份、输入及结果摘要、调用数和未验证项。原版自比与候选接管分别记录，未完成的项标为待确认。

## 锁定输入与运行方式

[历史恢复夹具](../../tests/history_restore_fixture.py)和[单次变更探针](../../tests/history_restore_probe.py)取兼容仓库提交 `b2091bd31d12bd9fe87cfa2a4b77837e7789f8b0`。原版启动与隔离工具取 Rust 仓库提交 `ed5b9f3ae4dac5a8e3f725b0603657e5970d4714` 的 `ci/baseline`。从兼容仓库导出 `tests/`、`environments/rust/` 和两份 v8 请求。冻结的 JSON、对象归档和预期结果均未改写。

| 基线材料 | SHA-256 |
| --- | --- |
| [整库回退请求](../../fixtures/v8/repo-revert.json) | `0efd398d3fbbf9a8eccbd3546926e140ea23af735b5dc6585111853da9b568ff` |
| [文件和目录恢复请求](../../fixtures/v8/file-restore.json) | `a3dc9344ee06d7ac7ac55b24da4bf038ec594c2954fad904035d342e8503718e` |
| 原版 Linux 镜像 | `d0a09ed3854996b258327ad1a6f1a380a4e1a6bc898f4d80f30059637cd06576` |
| `/opt/c/bin/seaf-server` | `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202` |
| `/opt/c-src/python/seafile/rpcclient.py` | `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52` |
| MySQL 8.4.13 镜像 | `590434b762074df697911938e0af62bcc7934bd59fd54f0436cf5154856625d5` |

原版构建选项为 `./configure --prefix=/opt/c --disable-static --disable-fuse`。两端分别加载锁定的安装 SQL，配置 `create_tables=false` 和 `use_go_fileserver=false`。核对实际二进制、配置、客户端摘要、隔离网络和 socket 对端 PID。每次进程交接前先停服、导出，检查完整历史和全库数据，下一阶段只用这一份导出启动。

每端由原版先执行 14 步创建普通 v1 库和首个文件，再用 346 步生成多个版本并授权只读用户。组合五组 v8 请求时，用这次生成的库和提交 ID 替换原样本引用。设定只读状态和撤去只读状态后分别验证所有者和未获授权者写入。补父时按顺序取出两个事件，其余发布后也立即读回事件并确认队列已空。原版接管时检查各历史根与当前可见内容，在最终恢复链上新增 `handoff.txt` 和有内容的 `/docs/a-C.txt`，再启动核对两次追加。

## 原版行为与反例

- 整库回退到当前提交也发布一个新提交，复用原根，父指向回退前的 head。文件或目录恢复到当前提交时，即使目标不存在也返回 0，不产生新提交。以文件接口恢复目录或反过来，返回 `{"ret":-1}`，原版客户端解码为整数 -1。根路径和空串返回 503 `Invalid dir`。
- 只保留 head 的策略未阻止显式使用旧提交。已有同名文件时覆盖不同内容，内容相同则跳过。目录占用 `notes.txt` 和 `notes (1).txt` 时覆盖 `notes (2).txt`。无扩展名的 `README` 恢复为 `README (1)(null)`。目录恢复遇同名文件或内容不同的同名目录时追加序号，保留子文件及空子目录。复用旧文件的内容、修改者和时间，提交作者使用请求传入的用户。
- 初次造数将 `blocked` 设为空文件，SQLite 与 MySQL 都在检查失败后数据库不变时发现差异。v8 的占位文件有内容，按该条件重放返回 500 `internal error`，分支不动。另保留空文件反例，同样返回 500，原版却发布 `Added directory "blocked/nest"`，产生一个提交、两个 FS 对象和一条事件。根中的 `blocked` 仍为零字节普通文件，ID 指向含 `nest` 的目录。分支和库摘要推进，统计仍指向前一提交。随后通过整库回退恢复原根，异常历史对象仍逐字检查。
- 文件和空目录各验证一次两层补父。先检查中间目录、mkdir 提交和事件，再检查最终提交引用该父并发第二条事件。按调用窗口约束每个新增时间，按旧提交时间生成 UTC 描述。对每个步骤独立重算新增与复用对象，核对提交字节和完整父链、FS 解压原文、块内容、数据库行与主键、其它模式及 MySQL 自增值。每个阶段的 `added` 保留每次变更的提交、FS 和块数量。不同秒值可能影响去重，数量按每份副本的实际引用复算。
- `745981ac22342122bf0191acdd33212b4fc0258b` 有一次 SQLite 原版首次造数时等待统计超过 30 秒，尚未进入回放。未保存这次原版日志，具体原因待确认。参考[文件导入的争锁记录](04-file-import-fixture.md#sqlite-采样争锁与复测)，本夹具把同样的 10 毫秒间隔扩展到 SQLite 造数首写。写后先核对旧对象未被改写，再等待并于同一探针内读取一致快照。全程不重发请求，保留下一次 RPC 前的检查及 30 秒收敛上限。MySQL 使用原有一致快照。

## 双库原版自比

每端各两份隔离副本。每份 675 次调用，首次 437 次、重启 64 次、原版接管 108 次、再次启动 66 次。首次包含整库回退 9 次、文件恢复 23 次、目录恢复 14 次。分别核对同次请求的原始响应和原版 Python 解码，按步骤比较错误码和副作用。首次共发布 20 个提交及对应事件，最终可见 11 个文件共 179 字节。接管再发布两个提交及两条事件，最终可见 13 个文件共 196 字节。造数、原版接管与重启分别计数。

| 后端 | 两份副本的共同输入 SHA-256 | 675 步对照 SHA-256 |
| --- | --- | --- |
| SQLite | `d9aa4b3caac2ce3084d76ac0f52207d0dc1ea93f1e7a3735daf0753a0245d7d4` | `be2cf369c27f74179b0cdb662659c86db3207300b8771c685ba705c89eb8a1e1` |
| MySQL 8.4.13 | `3c7e9859d5680c9dc5726090f615dbe0b8fd9de4d87e2c097d97269ed3a63316` | `8dcda2b63f2641ecb01b71c0a59e219975ceafd64931b3a23e681f8cf904fee7` |

| 后端 | 第一份 C 接管后存储 SHA-256 | 第二份 C 接管后存储 SHA-256 |
| --- | --- | --- |
| SQLite | `42e7d4e9705fe8ba890065d78d0c0d2813b0191b1339f670a914ef9b882121cc` | `533824b10e6d9cec8c51d4d9934b6235b8dd3bbfe914986cd2ba47a396b06212` |
| MySQL 8.4.13 | `241c9334292f4aacb8950205a8b492680097866f0e80991d8f326975aa70524f` | `dca5910c64608f2f49c34ac59578970a26e0b00388fa696a566f126ee424091c` |

摘要对应本次运行的随机库 ID 和实际时钟。四份副本均从含模板的 32 个提交、70 个 FS 对象和 9 个块开始。首次写入后分别为 52、101、9，接管后分别为 54、105、10。每份 23 次要求统计收敛的调用在首次采样时均已追上目标 head。`immediate` 表示首次采样时的观测值，无法据此推断 RPC 返回瞬间的统计状态。

兼容仓库 205 项测试和 Rust 启停适配 8 项通过，含[历史恢复专项 10 项](../../tests/test_history_restore_fixture.py)。负对照覆盖改写父提交但保留提交 ID、缺失异常目录、越界时间、颠倒原文键序、伪造解码和双 C 不一致时禁止启动候选。另对两端实际报告的内存副本各篡改一次空文件挡路请求摘要、原文摘要、解码摘要、错误码，共 8 个差异均被拒绝。

**待确认**　这两份报告均为 `candidate_checked=false`。Rust 候选及其交回 C 的结果由 Rust 仓库另记。虚拟库、加密库、v0、HTTP、并发分支竞争和在线 GC 不在本次范围内。
