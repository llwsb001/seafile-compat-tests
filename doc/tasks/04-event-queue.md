# 阶段 4 · 核对事件的发布、消费和重启

## 范围与依赖

按[v5 events](../../fixtures/v5/events.json) 的 22 步及重启后 3 步，核对第 124、125 项的 FIFO、一次性消费、空队列、消息内容、错误和重启语义。另验 C 接管后产生和消费本进程的新消息，再次重启后按原版验证状态。检查事件操作不额外修改业务表和存储对象。分支变更触发的自动事件由普通库专项另验。

原版仅取锁定的 C 提交 `6b13248efe65bf743883998050197dd80839843b`、安装 SQL 和 Python 客户端。依赖本机 C 运行镜像、独立 MySQL 8.4 容器、[Rust 侧回放库](https://github.com/llwsb001/seafile-server-rs/tree/6992aa98073bc64a9c1b082d368a6cce6dcd81a7/ci/baseline)与 v2 冻结种子。仅在隔离副本操作，不改变原始检出、冻结样本和旧流程。

## 验收命令与通过条件

先在本工作树执行两组单测。设置 `COMPAT` 为本工作树的绝对路径，再在 Rust 主工作树执行下面的双库命令。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
PYTHONPATH="$COMPAT/tests:$PWD" uv run --offline --no-cache python -B - <<'PY'
from tempfile import TemporaryDirectory
from pathlib import Path
from ci.baseline import build_c, replay
import event_queue_fixture as fixture
with TemporaryDirectory() as tmp:
    sql = Path(tmp) / 'mysql'
    build_c.export(build_c.main_root() / 'repos/seafile-server', f'{build_c.REVISION}:scripts/sql/mysql', sql)
    for backend in ('sqlite', 'mysql'):
        print(replay.canonical(fixture.run(replay, backend, sql_dir=sql)))
PY
```

每端先核对同一停写快照中还原的两份原版。允许传入候选工厂再起第三份，同一时刻每份数据只有一个服务核心可写。逐次确认真实进程、镜像、数据库、socket 客户端归属、原始协议、原版解码及副作用。负对照包含启动了错误的程序、步骤缺失和业务结果错误。只取得 C 自比证据时保留 Rust 候选未验证状态。
