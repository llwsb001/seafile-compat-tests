# 阶段 4 · 冻结删库、回收站清理和原版恢复续写

## 范围与依赖

为第 3、137、138、140、141 项提供[双端隔离回放入口](../../tests/repo_trash_fixture.py)。使用 `fixtures/v8` 的 `repo-trash`、`repo-prune`、`repo-restore`，复用同端 v2 快照、原始响应、客户端解码、分支提交和停服导出校验。保留冻结文件原貌，按原版 SQL 分别准备触发器和行。

原版服务、SQL 与 Python 客户端锁定提交 `6b13248efe65bf743883998050197dd80839843b`。将 `RUST` 指向 Rust 主工作树。由其中的 [ci/baseline](https://github.com/llwsb001/seafile-server-rs/tree/243d5a12eed207cf0d0b91a2fa47e9d353908145/ci/baseline) 生成隔离副本，回放入口支持 `run(replay, backend, candidate=None, *, sql_dir=None)`。SQLite、MySQL 分别对照，两份同端 C 通过后才测试候选。所有写入仅在专用副本执行，交接时先停服并导出，禁止 C 与 Rust 同时写入同一数据。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
for backend in sqlite mysql
do
    PYTHONPATH="$PWD/tests:$RUST" uv run --offline --no-cache python -B - "$backend" <<'PY' || exit 1
import sys
from ci.baseline import replay
import repo_trash_fixture
print(replay.canonical(repo_trash_fixture.run(replay, sys.argv[1])))
PY
done
```

SQLite 直接复制 v2 `granted` 的五个冻结数据库。MySQL 用锁定的 `scripts/sql/mysql` 安装脚本建表，仅移入快照的合成行。未传 `sql_dir` 时从 Rust 主工作树的原版检出按提交读取。导出夹具需保留 `tests`、`fixtures/v2`、`fixtures/v8`、`fixtures/v6/cross-move-content.txt`。候选可用 [ReadServer](../../environments/rust/read_server.py) 包装成 `candidate(root, db, *, config_append="")`。

每组只做一次原版造数。每份回放都从本组同一停写快照开始，各份使用独立数据库副本。MySQL 每组开始前重置专用沙箱。每阶段都检验镜像、运行中程序的路径及摘要、后端、配置、客户端与 socket 对端，再停服导出交给下一进程。提供候选时先完成六个场景的两份 C 自比，再在第三份的前两阶段启动候选，后两阶段仍由 C 接管。

| v8 场景 | 原版造数 | 冻结回放 | 首次 | 重启 | C 接管 | C 再次重启 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `library-and-virtual-view` | 6 | 17 | 13 | 1 | 3 | 4 |
| `scope-and-retry` | 6 | 8 | 6 | 1 | 3 | 1 |
| `active-library-protection` | 0 | 1 | 1 | 1 | 2 | 1 |
| `failed-mark-is-retryable` | 0 | 1 | 1 | 2 | 2 | 1 |
| `alternate-delete-restore-and-continue-writing` | 4 | 10 | 5 | 3 | 2 | 5 |
| `missing-trash-head-remains-retryable` | 0 | 4 | 3 | 1 | 3 | 1 |
| 合计 | 16 | 41 | 29 | 9 | 15 | 13 |

每份 66 次，含 41 次冻结回放和 25 次补充调用。前两阶段 38 次，其中写请求 19 次。后两阶段 28 次，其中写请求 9 次。写请求计入失败与重试。原版造数单列在 `setup`，不计入 66 次。

[容器探针](../../tests/repo_trash_probe.py)每步只调用一次原版客户端，核对实际请求、响应字节及解码。按[业务表模型](../../tests/repo_trash_rows.py)逐步核对 18 张表的全部行及主键，另执行 v8 指定的即时查询。停服后核对其余表、模式及 MySQL 自增计数。删除秒值须处于调用窗口内，列表秒值与存储一致。复算新增提交的 ID，再单独核对不参与散列的父链。逐字检查完整提交、目录、文件对象与块内容。每份实例保留各阶段真实帧和停服数据的摘要。跨运行比较时，只对已校验的动态库 ID、提交和时间使用占位符。

## 双端原版结果

夹具代码 `ae9241b9e498f34004817d35dd45968c7ef0cc1b`。原版镜像 `seafile-rs-c:6b13248` 的构建参数为 `--prefix=/opt/c --disable-static --disable-fuse`，镜像 SHA-256 为 `d0a09ed3854996b258327ad1a6f1a380a4e1a6bc898f4d80f30059637cd06576`。两端均运行 `/opt/c/bin/seaf-server`，SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`。客户端 `/opt/c-src/python/seafile/rpcclient.py` 的 SHA-256 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。

v2 初始存储含 16 个提交和 7 个目录对象，清单摘要为 `a8fbc57ee12bf52b0526826407b6f335e3adf3f88916c2074553f9bbefa0ca37`。69 字节载荷的 SHA-256 为 `2548e81f4aea3e5004b03c58538a1149edf18fb3933d462449555e94a8675f6c`。六个冻结请求和预期文件的摘要见报告 `source.suites`。下表的输入取各组 `instances[0].input_sha256`，结果取各组 `cases`，均按场景名组成字典后执行 `replay.digest`。输入和完整报告含本次造数的动态值。

| 后端 | 两份 C 自比 | 输入摘要 | 步骤结果摘要 | 本轮 JSON 含尾换行 SHA-256 |
| --- | --- | --- | --- | --- |
| SQLite | 各 66 次通过 | `c7521eb07e99dd849ddb1418ab14189603cb80a460f5cec24f6c396349038ae2` | `ea7c4d8932ea3a47b0e40623fba67a2175def1fbce896749e36d571c6a27a187` | `a34dfc07f6b04b195f152286eb32f95b51c08af69f9bf4e8808ae6a60c3313cb` |
| MySQL 8.4.13 | 各 66 次通过 | `e6dc0e55a5af7f3f252bc40e8351e5ce3da544d8c31471f22bea9b3e24f2b4de` | `6575467cc5cbb557881a9f9fec97059e0488dbfb7b8b8d3b8f60b423bb401cb2` | `f922264b16f85eb744df5072a4588f587a794664f6853dbc6c9c82aef3c25571` |

- 软删除原库后，两端都删除普通分享、群组、内部公开、历史策略和虚拟映射。原库进回收站，虚拟库单独写入 `GarbageRepos`。两库的文件计数行均保留。SQLite 忽略多表删除的语法错误，成对令牌、设备各留一行。MySQL 同时移除两行，恢复时也不补回。
- 单库清理重试通过 `REPLACE` 重分配标记主键。按所有者及全局清空会跳过缺失 head 的行，指定 ID 仍能标记。第 141 项原始结果为 0，原客户端第二次声明按对象解码得到 `None`。拒绝标记写入时报 500，原行不变，停服移除触发器后重启重试成功。
- `active-library-protection` 按 C 结果验证。给活跃库调用第 137 项，保留 `Repo` 和分支，删除 `RepoInfo`，写入垃圾标记。缺失 head 的恢复返回 -1，无错误码。重启和原版接管后重试仍保留原回收站记录。
- 在 `library-and-virtual-view` 中 C 恢复原提交，续写 `handoff.txt`。交替恢复组先恢复 C 的载荷，再写 `next.txt` 并二次删除，C 恢复该新提交后写 `C-after-restore.txt`。两组均再次重启回读文件和授权，保留原始 69 字节载荷。

首轮开发时 SQLite 在 C 续写后有一次 `RepoSize` 和 `RepoFileCount` 未达到预期。为避免探针读锁干扰，触发统计的请求返回后，另启只读探针采集数据，仍要求两张统计表同时收敛。调整后两次完整 SQLite 自比的步骤摘要一致。

在独立导出的夹具及其专项测试中，Python 3.15.2 下 `tests` 163 项及 `environments/rust` 8 项通过，含 9 项[回收站专项测试](../../tests/test_repo_trash_fixture.py)。另在 SQLite 实跑进程身份负对照。两份 C 自比通过后，第三份传入原版 C 工厂，在请求发出前因候选身份不符被拒绝。

**待确认**　本表仅记录两端原版 C 自比。真实候选回放、候选重启及切回 C 的结果由 Rust 侧单独记录。未运行物理 GC、回收站定时任务、并发写入、事件与通知投递或 HTTP 传输。
