# 阶段 4 · 核对普通建库与 C 续写

## 范围与依赖

按[v6 ordinary](../../fixtures/v6/ordinary.json) 的 7 步。依次验证真实空库创建、事件、所有者和空目录，重启并交还原版，C 创建空文件后再次重启。验证创建及续写对应的库、所有者、分支、初始提交、父链、对象树、摘要和统计。区分实际服务工厂和共用造数。验证动态库 ID、提交 ID 和时间的格式、计算和引用。保留两端默认模板库的原版表现。未加密库为本任务范围。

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
import repo_create_fixture as fixture
with TemporaryDirectory() as tmp:
    sql = Path(tmp) / 'mysql'
    build_c.export(build_c.main_root() / 'repos/seafile-server', f'{build_c.REVISION}:scripts/sql/mysql', sql)
    for backend in ('sqlite', 'mysql'):
        print(replay.canonical(fixture.run(replay, backend, sql_dir=sql)))
PY
```

每端先核对同一停写快照中还原的两份原版。允许传入候选工厂再起第三份，同一时刻每份数据只有一个服务核心可写。逐次确认真实进程、镜像、数据库、socket 客户端归属、原始协议、原版解码及副作用。负对照包含启动了错误的程序、步骤缺失和业务结果错误。只取得 C 自比证据时保留 Rust 候选未验证状态。
