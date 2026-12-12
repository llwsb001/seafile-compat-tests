# 阶段 4 · 冻结空文件及目录写入与原版续写

## 范围与依赖

从同一 C 快照回放第 23、24、25 项的普通未加密 v1 库写入。覆盖空文件、新建目录、递归建目录、规范化、已有路径及无效路径。保留原有样本，复用普通文件和建库的对端、停服及交接核验。

原版 C、安装 SQL 和 Python 客户端锁定提交 `6b13248efe65bf743883998050197dd80839843b`。复用 [Rust 仓库的回放工具](https://github.com/llwsb001/seafile-server-rs/tree/3c723b99a9492feb6db18cc6644b45e672704b1a/ci/baseline)。暴露可传入候选服务工厂的 run 入口。补充实测双库命令与证据。所有写入只在隔离副本进行，同一份数据停服并导出后才交下一进程接管。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
```

每端恢复两份 C 自比和可选候选副本，核对原版客户端请求和解码、失败副作用、对象原文及 ID、父链、统计、事件、重启和原版接管续写。每次先停服后导出。记录动态字段和未验证项。分别记录 SQLite 和 MySQL 的结果，未验证项标为待确认。

## 串行回放

在本工作树执行以下命令。将 `RUST` 设为 Rust 主工作树的绝对路径，预先准备上面的锁定 C 镜像及 `mysql:8.4`。这里只运行两端各两份原版。两次运行的随机库 ID、时间、对象 ID 及进程信息会不同。

```sh
REPORT=$(mktemp -d)
for backend in sqlite mysql
do
    PYTHONPATH="$PWD/tests:$RUST" uv run --offline --no-cache python -B - "$backend" <<'PY' > "$REPORT/$backend.json" || exit 1
import sys
from ci.baseline import replay
import empty_paths_fixture
print(replay.canonical(empty_paths_fixture.run(replay, sys.argv[1])))
PY
done
shasum -a 256 "$REPORT/sqlite.json" "$REPORT/mysql.json"
```

[主夹具](../../tests/empty_paths_fixture.py) 的入口为 `run(replay, backend, candidate=None, *, sql_dir=None)`。默认从锁定 C 提交只读提取对应后端的安装脚本，也可传入已导出并通过摘要核验的 SQL 目录。复用[首次写文件](04-first-file.md)的原版造数、系统模板、父链及对象校验。每端先执行 14 次造数 RPC，建立普通库、`/docs` 和 14 字节的 `z-已有.txt`。两份 C 和可选第三份候选都使用该端同一停服快照。每份副本启动前将目标库的 `RepoInfo.status` 设为 1，检查只改变这一列。

`candidate(root, db)` 返回与 [ReadServer](../../environments/rust/read_server.py) 相同接口的上下文管理器。只有两份 C 自比通过后才会启动第三份。该份的写入和重启使用候选，接管续写及最终验证使用原版。各阶段核对镜像、实际二进制、原版客户端、配置、数据库网络和 socket 对端，再停服、导出、核对上一步产物。代码依赖只需导出兼容仓库的 `tests` 和 `environments/rust`，保留已有冻结样本不变。

### 核验内容

- [容器探针](../../tests/empty_paths_probe.py) 对每个写请求只发送一次，从同一调用取得原文和 Python 解码，核对请求前后的对象集合。每次新提交后的第一条 RPC 用 `pop_event("seaf_server.event")` 取出自动事件，逐字检查内层 `repo-update` 字符串的键序、空格、库 ID 与提交 ID。事件秒数须落在写请求时间窗内且不早于提交。随后再次取队列，要求已空。幂等、失败和每次重启也要求队列为空。
- 第 23、24 项对父路径和名称做 NFC 归一，接受相对父路径与末尾斜线。第 25 项保留分解字符，接受反斜线表示根，按已存在的前缀只创建缺少的部分。用例还覆盖空名文件、单点目录、同名及跨类型重名、空参数、非法和不存在的库、缺父目录、256 字节名、绝对路径、内部空分量、`..` 与非空文件下建目录。
- 第 25 项对已有目录、同名普通文件和空相对路径返回 0，不写提交和对象。对根目录下的 `two//parts` 返回 500 和 `Failed to put dir`，分支、统计、队列不变，但留下包含空目录 `two` 的中间根。正常两层递归建目录也先保存中间根。只允许请求时间窗内的秒值，独立重算应有对象并核对新增集合。停服后逐字验证全部历史提交及其父链、解压后的 FS 原文和块，包含不可达中间根，并核对其余业务表和模板未变。
- 每次检查 `Branch.master`、`RepoInfo`、库状态及目录项。目录写入后 `RepoSize.head_id` 留在上次文件提交。空文件和第 20 项普通文件写入允许两张统计表同时处于旧版或新版，最多等待 30 秒收敛。重启回读全部目录及文件大小、块列表和非空名文件的路径查询。空文件与空目录均以全零 ID 表示，不生成实体块。C 接管后在候选新目录下创建空文件、继续递归建目录，并写入 17 字节的 `a-C.txt`。
- 报告的 `cases` 对已校验的秒值、目录和提交标识作符号替换，保留请求、响应原文及解码摘要。`instances[].phases` 记录未替换字段的调用摘要、数据库和对象摘要、更新链及统计观测。`stats` 的 `head` 是实际统计行所指的提交。目录步骤的 `scheduled` 与 `converged` 均为假，表示本次无文件统计任务。

### 串行验证结果

串行夹具提交 `61791e551e36bf7c89741def32d92cd93035d652`，Rust 回放工具提交同上。Python 3.15.2 下 `tests` 138 项与 `environments/rust` 7 项通过，包括 [10 项专项单测](../../tests/test_empty_paths_fixture.py)。

| 后端 | 同快照两份原版 | 本轮两份共 12 次文件统计首次观测 | 本轮每份 314 次调用的对照 SHA-256 |
| --- | --- | --- | --- |
| SQLite | 写入、重启、C 接管续写与再启动均通过 | 12 次先见旧值，随后收敛 | `97b01218b2759f800df6cd78a8a7508d636ed9ed2bcd329f3a1b716883224158` |
| MySQL 8.4.13 | 写入、重启、C 接管续写与再启动均通过 | 12 次均已收敛 | `f28e80c8705f3d63383221a9910912010c79f07d5d41c8902f92f308d3865114` |

首次观测时机受调度影响，验收允许上述两种情况。每份副本共 288 个成功响应、20 个 503 和 6 个 500，含 12 条自动事件。四个阶段分别有 179、27、74、34 次调用。第 20、23、24、25 项分别调用 2、13、10、16 次。首次写完有 5 文件、283 字节，含模板共 13 个提交、28 个 FS 对象、2 个块。C 续写后有 7 文件、300 字节，含模板共 16 个提交、38 个 FS 对象、3 个块。两次重启都保留了对应的分支、父链、业务表和完整存储。

- 原版 C 镜像 `seafile-rs-c:6b13248` 的 SHA-256 为 `d0a09ed3854996b258327ad1a6f1a380a4e1a6bc898f4d80f30059637cd06576`。构建参数为 `--prefix=/opt/c --disable-static --disable-fuse`。`/opt/c/bin/seaf-server` 的 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`。
- 客户端 `/opt/c-src/python/seafile/rpcclient.py` 的 SHA-256 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。
- 完整报告的 SHA-256 分别为 SQLite `85235380a91069e0dee59f1370218a0c55f251ae569943812913ef4845bb7912` 和 MySQL `9181c7f345f06fe6bf4b2ec94a18bfcbef84ad6c410731a79d323370313b0924`。

**待确认**　上述结果仅含原版自比。真实 Rust 进程交接须用候选产物另验。串行场景未覆盖并发合并、故障注入、虚拟库、加密库或多块写入，不能据此判定阶段 4 通过。

## 并发回放

并发夹具提交 `f8f60ee9aab1ec435257086c612013df6c85d193`。复用上述命令，将 `import empty_paths_fixture` 改为 `import empty_paths_concurrent as empty_paths_fixture`，报告另存到新的临时目录。[并发入口](../../tests/empty_paths_concurrent.py) 的参数与串行入口一致，直接使用普通库快照的原始状态。

[并发探针](../../tests/empty_paths_concurrent_probe.py) 用两条原版客户端连接，在同一个隔离服务内同时请求。SQLite 在该副本的业务库上启动 `BEGIN IMMEDIATE`，MySQL 在临时实例中持有 `Branch` 行锁。观察到两个独立的新提交后放锁，要求它们同出上一轮的分支头。分四轮覆盖不同名的目录和空文件、相同父目录下递归创建 `common/x` 和 `common/y`、同名空文件，以及同名文件和目录冲突。

每轮校验两个普通提交和一个合并提交的 ID、双亲、作者、描述、实际分支、目录排序及两条发布事件。竞争顺序可以不同，按实测合并结果分别检查冲突副本的名称、作者与类型。首次停服后用 C 回读最终目录原文，写入 `handoff.txt`，等待统计到 5 文件、14 字节，再停服核对续写提交的父 ID。每份副本实际调用 26 次，其中前一个进程执行 8 次并发写、12 次取事件和 4 次列目录，接管进程读写各一次。报告的 `cases` 和 `calls` 仅计入跨副本直接比较的 9 次写。其余读回和双亲关系单独按各份的先后顺序核验。

| 后端 | 同快照两份 C 自比及接管 | 9 次写的对照 SHA-256 | 完整报告 SHA-256 |
| --- | --- | --- | --- |
| SQLite | 四轮均通过 | `414513e989c80726eadc65f2de44e4fca4b5d8249d52afe8b31b72e3e78fbc7c` | `219af4c06988aa6336e859ae2ff48d4f27661c684bb4e3e03513fb83c9ec4d2a` |
| MySQL 8.4.13 | 四轮均通过 | `a68d42238e30d4df1c86694452a6af14ccb3beefdb8f7c0986c591e87891f635` | `fc91eef9600f385e17f1cdfec605d0726d13c6fe81f2da6d93d9ca2e0c3e389a` |

加入 [3 项并发单测](../../tests/test_empty_paths_concurrent.py) 后，`tests` 共 141 项、`environments/rust` 共 7 项通过。并发结果仅证明以上四组原版行为。真实 Rust 候选、更多并发方及失败恢复待确认。

## 审查后的导出复核

首轮独立审查在 SQLite 的停服导出副本中移除合并的第二父提交，原版仍可读取当前目录并续写，旧检查未报错。修订 `c277a7bed5fd467f6a5b461c5ff8b43306c55c98` 在两次导出后均逐字核对原有提交和并发写入的 12 个提交，复算 ID，并从每个根向下核对目录、文件和块。新增反例覆盖缺失第二父、提交 ID 未变但父链被改、只存在于另一侧的目录对象丢失。

142 项单测和 7 项适配器测试通过。两端分别重跑两份 C 副本，四轮并发及原版续写均通过。首次停服均为 16 个提交、31 个 FS 对象、1 个块。含随机库 ID 的 9 次写入摘要在本次 SQLite 为 `de60bf50c445287b8fa2eee2705d363c42beba7618f75d7942920f191056eec4`，MySQL 为 `1508aaa58b50ff61a65920518bf0b0102d0fa4f780073818fc52511918b4aa98`。
