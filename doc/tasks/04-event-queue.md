# 阶段 4 · 核对事件的发布、消费和重启

## 范围与依赖

按[v5 events](../../fixtures/v5/events.json) 的 22 步及重启后 3 步，核对第 124、125 项的 FIFO、一次性消费、空队列、消息内容、错误和重启语义。另验 C 接管后产生和消费本进程的新消息，再次重启后按原版验证状态。检查事件操作不额外修改业务表和存储对象。分支变更触发的自动事件由普通库专项另验。

原版仅取锁定的 C 提交 `6b13248efe65bf743883998050197dd80839843b`、安装 SQL 和 Python 客户端。依赖本机 C 运行镜像、独立 MySQL 8.4 容器、[Rust 侧回放库](https://github.com/llwsb001/seafile-server-rs/tree/6992aa98073bc64a9c1b082d368a6cce6dcd81a7/ci/baseline)与 v2 冻结种子。仅在隔离副本操作，不改变原始检出、冻结样本和旧流程。

## 验收命令与通过条件

先在本工作树执行两组单测。将 `RUST` 设为 Rust 主工作树的绝对路径。双库报告分开存入临时目录。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
COMPAT="$PWD"
cd "$RUST"
REPORT=$(mktemp -d)
REPORT="$REPORT" PYTHONPATH="$COMPAT/tests:$PWD" uv run --offline --no-cache python -B - <<'PY'
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from ci.baseline import replay
import event_queue_fixture as fixture

with TemporaryDirectory() as tmp:
    sql = Path(tmp)
    for name in ('ccnet', 'seafile'):
        (sql / f'{name}.sql').write_bytes(subprocess.check_output([
            'git', '-C', 'repos/seafile-server', 'show', f'{replay.REVISION}:scripts/sql/mysql/{name}.sql',
        ]))
    for backend in ('sqlite', 'mysql'):
        report = fixture.run(replay, backend, sql_dir=sql)
        (Path(os.environ['REPORT']) / f'{backend}.json').write_text(replay.canonical(report) + '\n')
        print(backend, report['calls'], report['profiles'][fixture.PROFILE]['sha256'])
PY
shasum -a 256 "$REPORT"/*.json
```

每端先核对同一停写快照中还原的两份原版。允许传入候选工厂再起第三份，同一时刻每份数据只有一个服务核心可写。逐次确认真实进程、镜像、数据库、socket 客户端归属、原始协议、原版解码及副作用。负对照包含启动了错误的程序、步骤缺失和业务结果错误。只取得 C 自比证据时保留 Rust 候选未验证状态。

## 实现和取证

[夹具](../../tests/event_queue_fixture.py) 按 SHA-256 校验请求与[冻结响应](../../fixtures/v5/events.expected.json)，从 v2 的 granted 快照生成独立副本。SQLite 使用五个原库文件，MySQL 按锁定的安装 SQL 建立两个逻辑库，导入业务行，导出后为各副本分配独立实例。每端的两份原版逐步一致后，传入的 `candidate(root, db)` 才会在第三份副本的前两个阶段启动。各阶段先停服导出，再由下个进程接手。

| 阶段 | 步数 | 检查内容 |
| --- | ---: | --- |
| 首次启动 | 22 | 不同频道各自按发布顺序消费，未知及排空频道返回空值，空串有效。错误后队列仍为空，最后发布一条未消费的消息。 |
| 首次重启 | 3 | 先确认旧消息已丢弃，再发布和消费新消息。 |
| C 接管 | 5 | 先检查空队列，发布并消费带中文及换行的消息，确认排空，再留一条未消费消息。 |
| C 再次重启 | 1 | 旧队列消失，第一次消费返回空值。 |

[容器探针](../../tests/event_queue_probe.py) 每步新建原版客户端连接，核对实际配置、客户端文件摘要和 socket 对端 PID。每个请求只发送一次，26 步同时取得原始响应和解码，5 步按冻结要求直接发送缺参或错误类型的原始帧。消息内容逐字核对，JSON 字符串不再解析。首次消费前明确跨过秒边界，每个 `ctime` 必须为对应发布调用时间窗内的整数秒。只替换原文中的这一处数字，保留键顺序、空白和转义，另存替换前的原文摘要。

每步核对存储对象、SQLite 五库逻辑导出或 MySQL 两库快照。每阶段停服后再次核对数据库与对象。报告保留实例、产物、配置、调用与数据摘要，各次运行的 PID、容器标识和时间窗会影响完整报告的摘要。

## 本轮结果

使用上述 Rust 回放库提交 `6992aa98073bc64a9c1b082d368a6cce6dcd81a7` 和兼容仓库基线 `e062eb33794ebce291b6defeb08dd499820aa6b7`。Python 3.15.2 下 `tests` 的 116 项和 `environments/rust` 的 7 项均通过，其中包含 [9 项事件单测](../../tests/test_event_queue_fixture.py)。

| 后端 | 双 C 自比、两次重启及接管 | 每份 31 步的对照 SHA-256 | 本次完整报告 SHA-256 |
| --- | --- | --- | --- |
| SQLite | 两份一致，业务库和对象不变 | `2f88dccb95a3428bc3ee8c283c44ae9ba341632828293216cb9f314410dc0067` | `51d9a4496baf04c8440afc74cfe8d6e6ea7d8b2c57c4ace9f395034894f7c33c` |
| MySQL 8.4.13 | 两份一致，业务库和对象不变 | `2f88dccb95a3428bc3ee8c283c44ae9ba341632828293216cb9f314410dc0067` | `c7b8f96808f94f71a0ca35d2272ec46a8fdba1829e8244809bd75ba746f52fdc` |

每份有 8 次成功发布、6 次取得消息、9 次空队列和 8 个预期的 503 错误。错误消息为 `Argument should not be null`，发布失败返回 `-1`，消费失败返回 `null`。两端各自核对了全部 16 个提交和 7 个 FS 对象。

- C 镜像 `seafile-rs-c:6b13248` 的 SHA-256 为 `d0a09ed3854996b258327ad1a6f1a380a4e1a6bc898f4d80f30059637cd06576`，构建参数为 `--prefix=/opt/c --disable-static --disable-fuse`。实际运行的 `/opt/c/bin/seaf-server` 的 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`。
- 原客户端 `/opt/c-src/python/seafile/rpcclient.py` 的 SHA-256 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。MySQL 镜像 SHA-256 为 `590434b762074df697911938e0af62bcc7934bd59fd54f0436cf5154856625d5`。

**未验证**　SQLite 和 MySQL 均未运行真实 Rust 候选。工厂顺序和错误进程有单测，实际 C → Rust → C 交接仍需对应产物复跑。本轮未覆盖分支变更自动发出的事件及并发发布消费，不能据此判定阶段 4 通过。
