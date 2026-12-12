# 阶段 4 · 冻结删除、批量删除与改名后的双库回读

## 范围与依赖

为第 26、27、30 项新增隔离 C 对照入口。复用普通库首文件、空文件和目录的真实提交链，对照 v6 `file-writes` 的适用请求。保留原有冻结输入，明确阶段 5 移动类 RPC 的未验影响。

原版服务、SQL 与 Python 客户端锁定提交 `6b13248efe65bf743883998050197dd80839843b`。将 `RUST` 指向 Rust 主工作树，`REPORT` 指向本轮新建的临时目录。由 Rust 的 `ci/baseline` 生成隔离副本，回放入口支持 `run(replay, backend, candidate=None, *, sql_dir=None)`。SQLite、MySQL 分别对照，两份同端 C 通过后才测试候选。所有写入仅在专用副本执行，交接时先停服并导出，禁止 C 与 Rust 同时写入同一数据。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
for backend in sqlite mysql
do
    PYTHONPATH="$PWD/tests:$RUST" uv run --offline --no-cache python -B - "$backend" <<'PY' > "${REPORT:?}/$backend.json" || exit 1
import sys
from ci.baseline import replay
import file_changes_fixture
print(replay.canonical(file_changes_fixture.run(replay, sys.argv[1])))
PY
done
shasum -a 256 "$REPORT/sqlite.json" "$REPORT/mysql.json"
```

每端两份 C 自比，支持可选第三份候选。区分成功、幂等、重名、缺失、非法路径、多个文件、跨多个父目录与非空目录，查响应原文、原版解码、提交和 FS 原文及父链、分支与统计、事件、失败残留和 C 接管续写。

记录两端的程序身份、输入及结果摘要、调用数和未验证项。原版自比与候选接管分别记录，未完成的项标为待确认。

## 样本和交接

从本工作树运行，依赖 [Rust 回放工具](https://github.com/llwsb001/seafile-server-rs/tree/243d5a12eed207cf0d0b91a2fa47e9d353908145/ci/baseline)、本机锁定 C 镜像和 `mysql:8.4`。[入口](../../tests/file_changes_fixture.py) 复用[首次写文件](04-first-file.md)的 14 次造数请求，以及[空文件和目录](04-empty-paths-fixture.md)的原版客户端、进程身份、统计、事件和导出校验。可将同一兼容提交的 `tests`、`environments/rust` 和 `fixtures/v6` 导出为同名目录。可选 `candidate(root, db)` 工厂返回与 [ReadServer](../../environments/rust/read_server.py) 相同接口的上下文管理器。

- 每端先由 C 创建普通库及 14 字节的 `/docs/z-已有.txt`，随后停服。两份原版及可选第三份候选分别还原该端快照，核对起始对象、业务数据库和系统模板。启动前只把目标库 `RepoInfo.status` 改为 1。MySQL 每份都有独立数据库服务。两份原版逐项对齐后才启动候选。
- 每份副本的 `first` 负责写入，`restart` 用同一程序重启回读。随后原版在 `takeover` 读取上一步留下的目录、文件、块列表和提交，向空目录 `/outgoing` 写入 `handoff.txt`，将真实文件从 `Café.txt` 再改为 `终稿.txt`，写入 17 字节的 `a-C.txt`。最后原版在 `verify` 重启回读。每次先停服、导出并核对完整历史，再把该份导出交给下一进程。
- [v6 原始请求](../../fixtures/v6/file-writes.json) 的 SHA-256 为 `4f53cdac0d62e9def3d78c3b08ebd491f9c9d2cf2355f52554c3c95060ff676d`。五个目标写请求只替换库和用户符号，保留嵌套 JSON 原串。还复用建目录、空文件、错误输入、重启后的四项查询和接管写入。两次库内移动改由夹具预建同名的 `review.txt` 和 `review (1).txt`，原目录仍有内容。这里核对删除、改名及其前后状态，未复现移动的提交和冲突改名链。v6 原快照的分享和权限预检也未计入。

## 双端核验内容

- 每个写请求只发一次。比较原版客户端实际请求、响应原文和 Python 解码。新提交后的首次 RPC 取出 `repo-update`，逐字核对库、提交和事件内容，校验提交及事件秒值都落在本次写入窗口内。再次取队列须为空，幂等、失败和重启时也须为空。报告的 `cases` 记录已核验动态字段的替换结果，`instances[].phases` 保留未替换的帧摘要、更新链、统计和停服数据摘要。
- 按已有目录树、预期命中项和实测时间推导目录项、FS 字节、块及提交 ID。删除最后一项后根为全零 ID，重建普通文件复用已有块。改名保留原文件时间、作者、内容和祖先时间。单目录删除按目录项顺序选择描述里的首个命中项，重复和缺失项不计数，逐层更新祖先时间。批量删除只更新直接父目录时间，描述按非空输入计数，包含重复和缺失项。只提交缺失路径时会产生新提交，根 ID 保持不变。
- 缺失父目录时单目录删除只返回 `{"ret":-1}`。JSON 不完整、空数组、对象及混入非字符串时，单目录删除返回 500，批量删除返回 0 且无提交。双斜线父目录下，单目录删除返回 500，改名返回 503。另核对空参数、错误库、缺失项、重名、过长名称、NFC 同名和非空目录。
- 每步核对对象的新增集合和旧对象摘要，检查 `Branch`、`RepoInfo`、`RepoSize`、`RepoFileCount` 等业务表及主键。目录创建和改名保留统计头。文件写入、删除和批量删除允许两张统计表同时为旧值或新值，限 30 秒收敛。改名后紧接着删除旧名，即使没有新提交，也应把统计推进到改名的提交。统计原本已是最新时，只能核对结果，无法从行状态推断任务是否实际执行。
- 每次停服按解压后的 FS 字节、提交原文及父链、文件对象和块逐一复核，包含已经删除的内容和递归建目录的中间根。失败不能新增对象或改变业务表。[反例测试](../../tests/test_file_changes_fixture.py) 还覆盖旧文件对象或块缺失、提交 ID 不变但父链被改、改名覆盖、统计分支错误和时间越界。

## 原版 C 实测

本轮锁定兼容夹具提交 `f12c22833a13721315dac2424b3ebc5b73d02e64`。Python 3.15.2 下 `tests` 共 162 项、`environments/rust` 共 8 项通过，含本次 8 项专项测试。

- C 镜像 `seafile-rs-c:6b13248` 的 SHA-256 为 `d0a09ed3854996b258327ad1a6f1a380a4e1a6bc898f4d80f30059637cd06576`。构建参数为 `--prefix=/opt/c --disable-static --disable-fuse`。`/opt/c/bin/seaf-server` 的 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`。
- 两端实际加载 `/opt/c-src/python/seafile/rpcclient.py`，SHA-256 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。MySQL 版本为 8.4.13，镜像 SHA-256 为 `590434b762074df697911938e0af62bcc7934bd59fd54f0436cf5154856625d5`。

两端各两份原版在同一后端内逐步比对通过。下表依次记录每份副本启动前的数据库与存储联合摘要、`cases` 摘要和含末尾换行的完整报告摘要。库 ID、时间和容器信息每轮会变化。

| 后端 | 输入 SHA-256 | 424 次调用 SHA-256 | 报告 SHA-256 |
| --- | --- | --- | --- |
| SQLite | `1c4810a34c61e4d5390385793fc1c52b4c05fb02049c62e31fb2a168cb343b34` | `66e7e5a1159b6a7ffaadf8813c39a037dad97d890259245a3a3bc28a2adc3e14` | `8cf3903367605e929aca57bb9d91e8282bffc39263da35fda390b02c6f557a77` |
| MySQL | `4f1d79921ed3a53f06407632bcf08fdf35736d890de09d5a1f570f7467c2bb38` | `d7705e0843dcc12d689709e3a1ba5fc7d81f9f8b2648206bed5ed5fc82e752d4` | `699480d91cc81a8c39d9fb66eccf44e966adc90fe49e2f7274a02d77c2e00813` |

每份副本的写入、重启、原版接管、最终重启分别有 351、15、41、17 次调用。首次 59 个写请求中，第 26、27、30 项各 14、12、15 次。23 次发布、10 次返回 0 但未发布、26 次失败。失败中 19 次为 503、6 次为 500、1 次只返回 −1。接管另有 3 次发布，含 1 次改名。共核对 26 条自动事件。

首次停服后当前树有 1 个文件、14 字节，含系统模板和历史共 27 个提交、54 个 FS 对象、2 个块。原版续写后有 3 个文件、31 字节，共 30 个提交、61 个 FS 对象、3 个块。两次重启后业务表和对象保持不变。两份副本合计 50 次预期统计更新或幂等检查，SQLite 有 35 次首次采样仍为旧值，MySQL 首次采样均已收敛。

**失败记录**　加入空根步骤后，首次同时运行两端自比时，SQLite 原版在 `file` 步骤等待 30 秒仍未观测到统计追上分支，未计为通过。原因待确认。表中 SQLite 结果来自全新隔离副本的独立复测，保留同一时限和全部断言。

## 共享夹具回归与未验证项

用相同命令将导入行改为 `import empty_paths_fixture as file_changes_fixture`，另存到新目录。两端分别重跑两份原版串行副本，并用 Rust 回放工具 `check_empty_paths.serial` 检查步骤、统计和接管链。每份原有 314 步通过，本轮调用摘要分别为 SQLite `99c00ed7c86e87a045d72aaf4e655455de99a6b3b596dbfe5f56fa7125def3ae`、MySQL `102a88aa3bf8aa2da2781595ded1a16d53c79685341308f50c7032dc0357bafb`。

**待确认**　本报告只统计原版自比及原版之间的停服交接。真实 Rust 候选与原版接管结果由 Rust 仓库单独记录。第 26、27、30 项的并发合并、故障注入、虚拟库和加密库，以及阶段 5 的库内移动与冲突改名仍须另验。
