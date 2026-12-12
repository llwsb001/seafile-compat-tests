# 阶段 4 · 核对普通建库与 C 续写

## 范围与依赖

按 [v6 ordinary](../../fixtures/v6/ordinary.json) 的 7 步创建空库、核对所有者和事件，重启后读取空目录，再由 C 接管、创建空文件并再次重启。验证创建及续写对应的库、所有者、分支、初始提交、父链、对象树、摘要和统计。区分实际服务工厂和共用造数。验证动态库 ID、提交 ID 和时间的格式、计算和引用。保留两端默认模板库的原版表现。未加密库为本任务范围。

原版仅取锁定的 C 提交 `6b13248efe65bf743883998050197dd80839843b`、安装 SQL 和 Python 客户端。依赖本机 C 运行镜像、独立 MySQL 8.4 容器、[Rust 侧回放库](https://github.com/llwsb001/seafile-server-rs/tree/6992aa98073bc64a9c1b082d368a6cce6dcd81a7/ci/baseline)与 v2 冻结种子。仅在隔离副本操作，不改变原始检出、冻结样本和旧流程。

## 验收命令与通过条件

设置 `RUST` 为 Rust 主工作树的绝对路径。在兼容工作树根目录执行两组单测，再切到 Rust 根目录运行双库命令。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
COMPAT="$PWD"
cd "$RUST"
PYTHONPATH="$COMPAT/tests:$PWD" uv run --offline --no-cache python -B - <<'PY'
from tempfile import TemporaryDirectory
from pathlib import Path
from ci.baseline import build_c, replay
import repo_create_fixture as fixture
with TemporaryDirectory() as tmp:
    sql = Path(tmp) / 'mysql'
    build_c.export(build_c.main_root() / 'repos/seafile-server', f'{build_c.REVISION}:scripts/sql/mysql', sql)
    for backend in ('sqlite', 'mysql'):
        print(replay.canonical(fixture.run(replay, backend, sql_dir=sql)), flush=True)
PY
```

每端先核对同一停写快照中还原的两份原版。允许传入候选工厂再起第三份，同一时刻每份数据只有一个服务核心可写。逐次确认真实进程、镜像、数据库、socket 客户端归属、原始协议、原版解码及副作用。负对照包含启动了错误的程序、步骤缺失和业务结果错误。只取得 C 自比证据时保留 Rust 候选未验证状态。

## 回放和判定

[夹具](../../tests/repo_create_fixture.py)固定 v6 请求和预期的摘要，从 v2 的 `permissions` 场景恢复 `granted`。SQLite 复制 5 个数据库和存储归档，MySQL 用锁定的原版安装 SQL 初始化两库，再移入种子业务行并保存停写快照。v2 和 v6 清单中的旧 C 版本只记录样本来源。两端的实际程序、客户端和 MySQL 建表脚本均取自本任务锁定的版本。

`run(replay, backend, candidate=None, *, sql_dir=None)` 先运行同后端的两个原版副本。自比通过且提供 `candidate(root, db)` 工厂时，第三份副本才由候选建库并重启。建库请求在被测进程执行。每次停服导出后，下一个进程才使用上一份导出。MySQL 每份副本有独立实例，四个进程依次使用同一个实例。

| 进程 | 每份调用数 | 核对内容 |
| --- | ---: | --- |
| 建库 | 4 | 创建普通未加密库，检查所有者，取一次事件确认没有更新事件，读取默认模板 ID |
| 重启 | 2 | 初始根目录原始返回 `null`，原版 Python 解码为 `[]`，另读默认模板 ID |
| C 接管 | 5 | 读空目录，写入 `/handoff.txt`，检查所有者、新根目录和默认模板 ID |
| C 再次重启 | 6 | 检查所有者、新旧根目录、空文件 ID、库容量和默认模板 ID |

[探针](../../tests/repo_create_probe.py)检查实际可执行文件、配置和原版客户端摘要。每个请求只调用一次原版 Python 方法，核对 socket 对端、请求、响应原文和解码。库 ID 必须是各副本独立的小写 UUID v4。提交和目录项的 Unix 秒必须落在对应写入的时间窗内。逐字段核实后，报告的 `cases` 用符号代替动态值。各阶段另存原始请求、响应和解码的组合摘要。

每次调用后核对 9 张表的行与主键，包含模板、虚拟库和其他已有库。建库只新增 `Repo`、`RepoHead`、`Branch`、`RepoInfo` 和 `RepoOwner` 各一行。空库没有统计行。续写立即更新主分支和库摘要，`RepoSize` 与 `RepoFileCount` 必须一起出现，最多等待 30 秒。停服后再比对其他表及模式，MySQL 还要求各相关表的自增值等于最大主键加一。

按实际秒值和固定输入重建完整提交与目录，复算 ID。每次停服都逐字核对提交、父链、解压后的目录 JSON 及全部历史，原有对象按 SHA-256 检查。初始根与新空文件均为全零 ID，不能多写空文件对象或块。

## 本轮结果

兼容测试提交 `a1256b4796dad798b9ca50742c9ca592950bd014`，Rust 回放库 `6992aa98073bc64a9c1b082d368a6cce6dcd81a7`。Python 3.15.2 下 `tests` 的 119 项和 `environments/rust` 的 7 项全部通过，包含 [12 项专项单测](../../tests/test_repo_create_fixture.py)。单测覆盖两份都漏跑事件、响应或解码错误、程序与客户端不符、错误父链和统计回退等负对照。另在 SQLite 实跑 `fixture.run(replay, "sqlite", candidate=replay.CServer)`，两份 C 自比完成后，第三份在写入前因进程身份不符被拒绝。

| 后端 | 同快照两份 C | 续写后首次观察统计 | 每份 17 次调用对照 SHA-256 |
| --- | --- | --- | --- |
| SQLite | 两份均完成重启、接管续写、再次重启，结果一致 | 两份均先无统计行，随后收敛 | `e9f7952f349c79c85b32e098d99c3e02c52c6ce9beae182b0c4098864c647e6a` |
| MySQL 8.4.13 | 两份均完成重启、接管续写、再次重启，结果一致 | 两份均已收敛 | `e9f7952f349c79c85b32e098d99c3e02c52c6ce9beae182b0c4098864c647e6a` |

两端均保留种子中的 `System` 模板库。由 16 个提交、7 个目录对象增至 18 个提交、8 个目录对象。最终新库有 1 个文件、0 字节、0 个块，初始提交仍可读。首次观察统计的时机仅记录本轮实测，不要求固定调度顺序。

- C 镜像 `seafile-rs-c:6b13248` 的 SHA-256 为 `d0a09ed3854996b258327ad1a6f1a380a4e1a6bc898f4d80f30059637cd06576`，构建参数为 `--prefix=/opt/c --disable-static --disable-fuse`。
- `/opt/c/bin/seaf-server` 的 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`。实际加载的 `/opt/c-src/python/seafile/rpcclient.py` 的 SHA-256 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。
- 双库 JSONL 报告包含每轮生成的库 ID、时间和实例信息，本轮 SHA-256 为 `bedf4be9065c910144c5007ddca768c17402fd9c95f6fa278cad158cd2054f0a`。

**未验证**　SQLite 和 MySQL 都尚未运行真实 Rust 候选，未验证 Rust 建库后由 C 接管续写。加密库、虚拟库、并发建库和写入故障注入均不在本次范围。不能据此判定阶段 4 通过。
