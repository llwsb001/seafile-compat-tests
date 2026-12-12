# 阶段 5 · 验证虚拟库创建、路径复用与基准提交

## 范围与依赖

为 `create_virtual_repo` 和 `set_base_commit` 增加独立双库回放。取 v6 `virtual` 的实际请求并补充设置基准提交、失败及重启。保留冻结样本，使用 C 创建具有嵌套目录和文件的普通库作为来源。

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
import virtual_create_fixture
print(replay.canonical(virtual_create_fixture.run(replay, sys.argv[1])))
PY
done
```

在同端两份 C 自比后允许第三份候选。分别核验参数、原始响应、原客户端解码、提交与来源 FS、嵌套路径、所有者、重复创建、统计、事件、基准提交更新和失败副作用。先停服导出，再重启和交还 C 继续修改，记录真实进程、行、对象和未验边界。

记录两端的程序身份、输入及结果摘要、调用数和未验证项。原版自比与候选接管分别记录，未完成的项标为待确认。

## 回放范围

[夹具](../../tests/virtual_create_fixture.py)先核对 [v6 请求](../../fixtures/v6/virtual.json)、[原始及解码响应](../../fixtures/v6/virtual.expected.json)和[非空文件](../../fixtures/v6/cross-move-content.txt)的 SHA-256。每端从 v2 `granted` 开始，SQLite 使用冻结的五个数据库，MySQL 用锁定的安装 SQL 建两库并导入业务行。原版 C 执行 5 次造数，保留冻结的 `/team/nested` 空目录，另建 `/rejected` 和 `/archive/item/payload.txt`。文件 69 字节、一个块。沿 master 复算来源提交和当前目录、文件及块的 ID，核对父链、所有者和统计。

停服后复制同一输入。每份副本的四个核心依次启动，每次停服核对导出，下一进程才使用上一份导出。MySQL 造数和各份回放分别使用不同的数据库实例。指定 `candidate(root, db)` 后，第三份的前两个进程来自该工厂，后两个由 C 接管。造数的 5 步与四阶段分开计数。

| 阶段 | 每份请求数 | 检查项 |
| --- | ---: | --- |
| 首次运行 | 42 | 包含 7 个冻结步骤、创建虚拟库共 20 次、设置基准提交 12 次、来源只读与恢复、权限和文件回读 |
| 重启 | 9 | 冻结列表、复用拒写后残留的映射、权限和文件回读 |
| C 接管 | 11 | 打开空子库，恢复 `/team` 基准至来源 master，从 `/archive` 新建 `item` 子库，读取非空文件 |
| C 再次重启 | 9 | 用普通库绝对路径复用 C 新建的子库，核对文件、权限和统计 |

[客户端探针](../../tests/repo_trash_probe.py)核对运行程序、配置、客户端摘要和 socket 对端。每次只发送一次请求，同时核对参数、返回原文和原客户端解码。每阶段还取一次 `seaf_server.event`，要求没有更新事件。按调用核对 18 张表的全部业务行和主键，停服后核对其余表、模式和 MySQL 自增计数。跨副本比较前，仅把已经核实的动态值换为符号。每阶段另存未替换的实际请求、原文和解码的组合摘要。

## 原版观察

- `team/` 与 `/team` 返回相同的小写 UUID v4。从虚拟库创建的子库直接关联来源库和 `/team/nested`。同名的 `/archive` 使用另一个 ID。普通库只读时可以复用已有路径，新路径返回 500。虚拟库所有者和提交作者均为来源库所有者，其权限为 `rw`。请求中另填的账号没有权限。
- 从调用窗口内的 Unix 秒、来源子树、说明和作者复算初始提交。核对完整提交原文摘要，两个父 ID 均空。每个新库只增加自己的提交，完整导出不允许多出 FS 或块，旧对象按路径和字节摘要检查。造数、首次停服和 C 续写后分别有 21、25、26 个提交，始终为 18 个 FS 对象和 1 个块。
- 非空库的统计为 69 字节、1 个文件，空库也有两行零值统计。`RepoSize` 与 `RepoFileCount` 只允许同时发布，最迟 30 秒内收敛。开发期间 SQLite 有一次在创建后立即开启读事务，30 秒内未见两行统计。将新建后的首次采样移到客户端退出后、下一次 RPC 之前，沿用造数的隔离方式和原等待上限。下表两端最终回放均在首次采样看到两行。
- 对 `/rejected` 拒绝插入 `RepoInfo`，返回 500 和 `Failed to add repo info`，保留提交及 `VirtualRepo`、`Branch`、`RepoHead`、`Repo` 四行，没有所有者、摘要和统计。移除触发器前后重试都复用同一 ID，未补写缺失行。
- `set_base_commit` 接受格式有效但不存在的对象 ID。拒绝更新时仍返回 0，基准保持旧值。正常设置成来源父提交后，再次设置同值、复用路径和重启均保持该值，C 接管后可改回来源 master。普通库、缺失库、空参数、非法 UUID、长度错误、大写及非十六进制对象 ID 均返回 503。

## 验证记录

夹具提交 `898ee13610f590dd11cdd70c4d020ac254fb18f8`，Rust 回放库 `1fd82030da7a4ef1f9c3197065f9103e29e51376`。Python 3.15.2 下 `tests` 224 项、`environments/rust` 9 项通过，含 [11 项专项单测](../../tests/test_virtual_create_fixture.py)。覆盖双方同时漏步、请求与解码错误、错误父链、额外对象、拒写残留、实例复用和接管顺序。

两端均使用 `--prefix=/opt/c --disable-static --disable-fuse` 构建的原版。运行镜像 SHA-256 为 `d0a09ed3854996b258327ad1a6f1a380a4e1a6bc898f4d80f30059637cd06576`。实际 `/opt/c/bin/seaf-server` 的 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，实际加载的 `/opt/c-src/python/seafile/rpcclient.py` 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。

每端独立通过两份 C 自比。每份 71 次调用，含 16 次 503 和 4 次 500。两端 5 步造数协议摘要均为 `b43d05e70a7203b374daaf5778c48c3357d0f8fba1a816099231e41a88cf64b2`，每份 71 步的 `cases` 摘要均为 `ab0a7d92524837fcd98adb857049c30da14386f9b70a5e83ce2811977f57491a`。下表为本轮 SHA-256，输入含造数产生的随机库 ID 和时间，报告另含全部实例、行、帧和对象摘要。

| 后端 | 两份副本共用的停服输入 | 完整 JSON 报告（含末尾换行） |
| --- | --- | --- |
| SQLite | `5d363880462495a39290e93ee9e54bd9370dd03ab184e6073b2baf76c88a994c` | `df553d09e3579e2d2d6b00b86459e7b54f389f3dff57684975d35f78ebcc4151` |
| MySQL 8.4.13 | `f0dc3d9ef484b0252bbad24a9bb054c5de2b832900a18517e5420c67b520479e` | `73ead1f56646180259775dab97e5ab3f5f0a41fed0cfab91884efc738dd1dcfe` |

另在 SQLite 和 MySQL 分别调用 `run(replay, backend, candidate=replay.CServer)` 做进程身份负对照。各端先完成两份 C 自比，在第三份副本发送测试请求前按预期报「进程、后端或客户端不符」。

**待确认**　本页记录原版自比。两端的 Rust 候选和 C 接管候选数据由 Rust 仓库的专项脚本另验。加密来源、并发建库、双向合并以及其他写入点的故障注入尚未覆盖。
