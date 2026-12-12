# 阶段 5 · 冻结用户与群组目录分享的双库对照

## 范围与依赖

为第 63–65、72–74 项创建独立双库回放，保留 v6 `directory-shares` 样本。复用原版造数、用户与组数据、隔离副本和原客户端适配，覆盖实际创建及复用虚拟库、权限修改和撤销。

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
import directory_shares_fixture
print(replay.canonical(directory_shares_fixture.run(replay, sys.argv[1])))
PY
done
```

同端两份 C 自比后允许第三份候选，验证原始响应、解码、各类拒绝、重复授权、用户与组交叉、查询与实际权限、嵌套、失败副作用、数据库行、元数据和对象，先停服导出再重启与交还 C 续写。单列未验证项。

记录两端的程序身份、输入及结果摘要、调用数和未验证项。原版自比与候选接管分别记录，未完成的项标为待确认。

## 回放与证据

[回放入口](../../tests/directory_shares_fixture.py)依赖本仓库的 `tests`、`fixtures/v2`、`fixtures/v6` 和 [Rust 启动适配器](../../environments/rust/read_server.py)。本次采用 [Rust 基线工具 1fd8203](https://github.com/llwsb001/seafile-server-rs/tree/1fd82030da7a4ef1f9c3197065f9103e29e51376/ci/baseline)。SQLite 复制 v2 `granted` 的五库数据，MySQL 按锁定 C 的安装 SQL 建表并导入相同业务行。每端原版造数 4 次，其中 3 次来自 v6，另 1 次在独立的 `private` 库建 `/fault/group`。原库保留 `/team/nested` 与 `/sibling`。造数后停服导出，每份副本都从同一后端的这份输入恢复。

[步骤](../../tests/directory_shares_plan.py)保留冻结的 11 次首启、7 次重启和 2 次接管调用的相对顺序、原始响应、客户端解码与即时 SQL。附加步骤核对目录授权和撤销对两个原库、虚拟库和嵌套视图的影响。可选工厂签名为 `candidate(root, db, *, config_append="")`，只在同端前两份 C 比较成功后用于第三份独立副本的前两阶段。每阶段均校验进程、容器、镜像、配置、隔离数据库、socket 对端、实际请求、返回原文及原客户端解码。每次交接先停服并导出，后续进程使用该份导出。

| 阶段 | 调用数 | 其中六个分享 RPC | 验证内容 |
| --- | ---: | ---: | --- |
| 首启 | 86 | 68 | 新建、复用、重复、优先级、错误、SQL 拒写、组号和大小写 |
| 重启 | 17 | 8 | v6 撤权、权限继承、移除触发器后重试 |
| C 接管 | 10 | 5 | 回读撤权和重试结果，在原映射重新授权及改权，创建同级目录分享 |
| C 重启 | 7 | 0 | 个人与组按路径回读、嵌套与同级权限、原库隔离 |
| 每份合计 | 120 | 81 | 含 34 次错误码 503 和 9 次错误码 500 |

前两阶段个人与组分享分别 15 次和 15 次，修改权限 13 次和 10 次，撤销 11 次和 12 次。其余 27 次为权限检查、按路径查询、显式创建嵌套虚拟库和读取事件。后两阶段只计入 C 接管。

[数据库和对象检查](../../tests/directory_shares_rows.py)逐步比较业务行、主键及统计收敛结果，停服后再检查其它表、模式、MySQL 自增值和存储对象。虚拟库 UUID 必须唯一且符合 v4 格式。按来源目录、库名、所有者和调用窗口内的秒值独立重算无父提交，逐字核对提交内容，并保留原库的 FS 对象。造数后有 20 个提交和 14 个 FS 对象，四次停服分别有 24、24、25、25 个提交，FS 对象始终相同。

## 双端 C 自比结果

运行代码版本为 `3bc384ff4a21b7fd3e4701f1ec257c43fbc5970a`。两端使用同一 C 镜像 `sha256:d0a09ed3854996b258327ad1a6f1a380a4e1a6bc898f4d80f30059637cd06576`。服务 `/opt/c/bin/seaf-server` 的 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，原客户端 `/opt/c-src/python/seafile/rpcclient.py` 的 SHA-256 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。v2 原存储摘要为 `a8fbc57ee12bf52b0526826407b6f335e3adf3f88916c2074553f9bbefa0ca37`。v6 请求和预期文件分别按 `34305b5432375507a7c70c73808ff2f0476d39f69536ab30f380935070f7bb8c` 和 `ea41d8545873cd826ac3b4485cc769f5dcebac820a900f713620d35e2cd26753` 校验。

| 后端 | C 自比 | 停服输入摘要 | 步骤摘要 | 单行 JSON 含尾换行的 SHA-256 |
| --- | --- | --- | --- | --- |
| SQLite | 两份各 120 次通过 | `dca97c0da3cd5a23576dd42fd81b9ac7c1a456babae1ec148f32a49dffa64eeb` | `c19f6fc176b37ad7298934a2de31ce07dca0fe039632633433cf99eb2dfc01f3` | `b20bca6029f75e54f87dce08fc8437c614d82c1d0f0edfdc7001ddea73e7bb3f` |
| MySQL 8.4.13 | 两份各 120 次通过 | `cc8c16001dd450edadbec702201be45a6a67a4e1c97b6e194572042003c3dc8f` | `8f3331f745f734c36b9a9cbb202ce04deeda48a03e8ec38f1db5534100c0e559` | `ad336ce439fe553d67f0fc9a6af2b6143beface80be6f51bb8f10a3769a8cb6d` |

停服输入取 `report["instances"][0]["input_sha256"]`。步骤摘要取 `replay.digest(report["cases"])`。完整输出及输入包含本次运行的动态信息，仅步骤摘要在验证过 UUID、提交、时间和引用关系后使用占位符。

- 重复个人分享返回已有虚拟库 ID，权限保持不变。重复组分享返回错误码 500，MySQL 消耗一个自增号。
- 所有者和接收者仅大小写不同时，个人分享成功并以小写写入。个人改权将两者转为小写。撤销保留入参原文，混合大小写在 SQLite 保留授权，在 MySQL 撤销成功。组写入保留所有者大小写，更新与撤销也分别核对两个后端的匹配结果。
- 通过虚拟库分享相对路径可复用映射。按该虚拟库和相对路径改权或撤销会返回 0，原授权保持不变。使用原库与完整路径能实际改写授权。
- 六个临时触发器分别拒绝个人与组的新增、改权、撤销。首次个人分享失败后，映射、提交、分支、所有者和统计已经存在，授权行缺失。重启前撤销触发器并复核模式，重试复用该映射。

初版候选在 SQLite 的 `create-nested-virtual-view` 后曾遇到 30 秒统计未收敛。为避免只读探针在后台统计提交时抢锁，SQLite 新建虚拟库的调用现在等原客户端退出后再取一致快照。每条写入只执行一次，下一条 RPC 前仍检查完整业务行，只允许两张统计表同时保留旧值或同时更新，最长等待 30 秒。调整前后双端的各 120 个原版步骤逐项一致。MySQL 复跑首次在造数前的 `docker start` 超时，独立重跑通过，表中记录完整复跑结果。

Python 3.15.2 下 `tests` 的 220 项和 `environments/rust` 的 9 项测试通过。[专项负对照](../../tests/test_directory_shares_fixture.py)覆盖冻结摘要、拒写条件、大小写、重复组分享的自增值、错误解码、提交时间、错误父链及额外对象。

**待确认**　本记录只计 C 自比。实际 Rust 运行及 Rust 切回 C 后的验证由 Rust 仓库单独记录。此回放未覆盖加密库、并发分享或跨客户端写入。
