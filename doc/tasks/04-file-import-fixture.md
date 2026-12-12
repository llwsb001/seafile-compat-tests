# 阶段 4 · 冻结普通库多文件导入和覆盖的双库回放

## 范围与依赖

为第 21、22 项扩展隔离 C 对照，复用普通库首文件、目录和事件夹具，保留冻结样本。`seafile_post_multi_files` 走原始帧，`seafile_put_file` 同时保留原版字符串及客户端实际解码。Go 增加的约束不作为预期。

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
import file_import_fixture
print(replay.canonical(file_import_fixture.run(replay, sys.argv[1])))
PY
done
```

核对空文件、多个源、替换、重名、重复内容、旧 head 及失败与重试。分别对照原文、可用的 Python 解码、父链和所有对象、临时文件、事件、统计和行，检查重启及原版续写。

记录两端的程序身份、输入及结果摘要、调用数和未验证项。原版自比与候选接管分别记录，未完成的项标为待确认。

## 实测环境与回放边界

[回放入口](../../tests/file_import_fixture.py)和[容器内探针](../../tests/file_import_probe.py)锁定在 `bd2c3c3258527b226fd4d272e53618782f5c1615`。本轮使用 Rust 仓库 `d85c1ca7a4775d5a9ede1b63f0bffa0c93a2ebcd` 的 `ci/baseline`。调用方可从上述兼容仓库提交导出 `tests/` 和 `environments/rust/`。候选工厂接收隔离副本目录和可选 MySQL 实例，返回 `ReadServer`。省略候选只做原版自比。

原版镜像为 `sha256:d0a09ed3854996b258327ad1a6f1a380a4e1a6bc898f4d80f30059637cd06576`，沿用 `./configure --prefix=/opt/c --disable-static --disable-fuse` 构建。两端均关闭 Go 文件服务，按安装 SQL 建表，核对每个实例的镜像、配置、网络、程序摘要和 socket 对端 PID。

| 文件 | SHA-256 |
| --- | --- |
| `/opt/c/bin/seaf-server` | `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202` |
| `/opt/c-src/python/seafile/rpcclient.py` | `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52` |

每端先由 C 执行 14 步，建立普通未加密 v1 库、`/docs` 和 14 字节的 `z-已有.txt`。原版停服后，分别恢复到两份独立副本。沿用空目录夹具将目标库状态设成 1，确认只改这一列。MySQL 每份副本使用独立数据库实例。每个阶段先停服、导出，逐字核对全部提交、FS 和块，检查分支、库摘要、统计及其他业务表，再启动下一进程。两份原版必须逐步相等才允许在同端第三份副本启动候选。

## 原版行为与断言

- `seafile_post_multi_files` 只调用一次原始帧。先确认锁定的客户端没有此方法，报告中 `decoded` 为 `null`。回执为内层 JSON 字符串，逐字检查名字、ID、大小、键序、空格和数组顺序。同批重名自动加序号，开启替换时同名两项都出现在回执，目录只保留后一项。数组长短不等时按较短一侧发布，所有源仍会被索引，提交描述按文件名个数生成。
- `seafile_put_file` 用原版 Python 方法发一次请求并截取同一次响应。虽然装饰器声明返回整数，实际原文和解码都保留文件 ID 字符串。空内容为全零 ID。两种方法错误帧的 `ret` 均为 `null`。额外检查父目录、文件名和 JSON 字符串解码后的 NFC 规范化。
- 同一旧基点上，当前分支先新增根文件，再按旧 head 覆盖 `/docs` 中的文件。原版保留当前 head 为第一父、基于旧 head 创建的修改提交为第二父，发布无冲突的 `Auto merge by system`。只在最终发布时发出事件。分别以旧 head 和当前 head 提交各自已有内容时，返回对应版本的文件 ID，分支和事件均不变。
- 每次导入核对来源目录中文件的名称、内容摘要和服务端 `tmpfiles` 文件清单。批量导入缺父目录返回 504，第二个源缺失返回 500，两者各留下一个文件对象和一个块，分支与业务表均不变。补齐第二个空文件重试，复用已有对象。失败残留、同批被替换的对象和多余源的对象均须在重启后保留。
- `cases` 按步骤记录请求摘要、原文摘要、可用的解码摘要和错误码。导入步骤另记 `sources_sha256` 和 `added`。合并的 `updates` 含 `second_parent`、`base` 与 `conflict`。各副本分别记录未替换动态值的帧摘要、每次发布的父链与事件时间、统计采样和停服后的表与存储摘要。核对秒值在请求窗口内，再按输入独立复算目录、根及提交 ID。

## SQLite 采样争锁与复测

初版 `d3aa9c1386aeda07006956f7dd95137deeb1b48c` 首次双库 C 自比均通过。随后 SQLite 原版复跑有一次在 `put-nfc` 的统计等待超时，Rust 仓库集成入口也分别在原版自比的 `multi-replace` 和 `multi-duplicates` 超时，均未进入候选。三次失败未计为通过。

单个隔离 C 副本按原顺序执行首次 36 个写请求和额外 40 次覆盖，没有再现超时。另取全新隔离副本，在单个容器内连续运行导入探针，每次用不同内容覆盖已有文件。初版在第二次覆盖时观察到分支已更新、统计仍在旧 head，并记录以下原版日志。将只读事务移到对象和来源核对之后仍在一次诊断中复现同样日志。这是独立复现，最初三次超时未保留 C 日志，具体原因待确认。

```text
../common/seaf-db.c(1426): sqlite3_exec failed COMMIT: database is locked
size-sched.c(407): [scheduler] failed to store repo size and file count
```

固定 C 的 `common/seaf-db.c` 在 `sqlite3_blocking_exec` 中只对 `SQLITE_LOCKED` 执行等待。独立进程读取可能让写事务提交遇到 `SQLITE_BUSY`。此时 `server/size-sched.c` 的统计事务回滚，任务结束。修订版只在 SQLite 导入探针中先核对对象与来源，再等 10 毫秒打开首个只读事务。两份 C 和候选执行相同步骤，仍在同一探针内、下一次 RPC 前核对分支、摘要和两张统计表。全程不重发写请求，不改变统计等待的 30 秒上限。MySQL 保持原样。报告的 `immediate` 表示首次采样时统计已经追上分支，不能据此断定 RPC 返回瞬间的统计状态。

相同连续覆盖诊断在加入间隔后通过 90 次，未再次发现该日志。诊断仅用于排查时序，未计入正式回放。本次正式重测从两端各自的新隔离快照开始。

## 双后端 C 自比结果

每端两份 C 各通过 306 步。首次 169 步，含批量导入 18 次、覆盖 17 次和建目录 1 次，共 12 次发布、2 次同内容成功、22 次预期失败。错误码 503 有 19 次，517、504、500 各 1 次。重启回读 38 步。另一原版接管 58 步，先回读再导入并覆盖 `接管.txt`，最后再启动回读 41 步。每份副本合计 14 条自动事件。首次写完共 10 文件 335 字节，含模板有 17 提交、38 FS、12 块。接管后共 11 文件 346 字节，含模板有 19 提交、44 FS、14 块。

| 后端 | 两份副本共同输入 SHA-256 | 306 步对照 SHA-256 |
| --- | --- | --- |
| SQLite | `b8b5efb4d9766ed27e8b270f9389fdcfe78b2cc1a8afe124e9be586fb66a230c` | `d7c757ff84f005dc754df065ed3c52df45f35c1f35149d0345b815687eef1e47` |
| MySQL 8.4.13 | `831964e9784bc0da47893de405f3e26596f3832f5aa26368c13806c698d812be` | `3aaddc1c6db883075a1a299dd5ada1676477057a790a626e2fac2cc322500ead` |

| 后端 | 第一份 C 接管后存储 SHA-256 | 第二份 C 接管后存储 SHA-256 |
| --- | --- | --- |
| SQLite | `a5646f3f74a390db5b503af931e40b056a0f644c2524cf56f884cf3b30daa8c8` | `06ac951f2657bf63b53123d38f579f1651067ecf5d2f0a0169399d0d8f7b5c5b` |
| MySQL 8.4.13 | `9207141eb939dd799a8eb748b0c73368cf36746268f8c0d07b0a8ff378cf8ef5` | `1f859a356bf045d6654dfea12a0647481e188ec56686a84d5fb7aaabaa8ef296` |

摘要仅对应这次生成的随机库 ID 和实际时钟。四份副本各有 13 次文件发布，均在首次采样时就已追上分支。建目录时统计仍指向之前的文件提交。

兼容仓库 185 项单测和 Rust 启停适配 8 项通过，含[新增 11 项](../../tests/test_file_import_fixture.py)。反例覆盖伪造解码、重复请求、变更来源文件、残留临时文件、失败后丢失索引对象、第二父错误、越界时间及两份 C 不一致时禁止启动候选。

**待确认**　本次 `candidate_checked=false`，Rust 候选与交回 C 的结果由 Rust 仓库单独记录。旧 head 在本夹具仅覆盖显式传入旧基点的无冲突合并、同内容和缺目标。并发竞争、冲突副本、在线 GC、加密库、虚拟库、v0 及 HTTP 另验。
