# 阶段 3 · 账号、配额、分享和令牌交接

## 范围与依赖

按 [v5 基础回读](../../fixtures/v5/baseline.json)和[跨模块交接](../../fixtures/v5/handoff.json)运行原有 4 步及 21 步，保留请求、顺序、原始响应、原客户端解码与 SQL 检查。使用 [v2 权限种子](../../fixtures/v2/README.md)的独立副本。仅使用冻结的合成账号和测试数据，不输出登录凭据或令牌原文。以 `6b13248efe65bf743883998050197dd80839843b` 的 C、Python 客户端和安装 SQL 为准，保留两个后端各自的结果。

依赖本机 Docker、C 镜像、MySQL 8.4 隔离实例和[原版回放入口](https://github.com/llwsb001/seafile-server-rs/tree/d70496fe45de26e75cf278e4f672d3272fc45c6d/ci/baseline)。不修改冻结样本和现有 Go 流程。

## 通过条件

- 两端分别由 C 创建初始用户、分享、配额和合成令牌。基于同一停服快照拆成两份原版和一份可选候选。每次核心切换都先停服并导出上一阶段副本，核实程序、socket 对端、原客户端、输入数据、容器和数据库身份。
- 由候选读取并更新权限、配额和角色，签发第二个测试令牌。核对重启、原版接管、原版撤销和再次重启后的持久化。逐次比较受影响的行与对象摘要。随机值仅按别名验证唯一性和关联。
- 失败、步骤遗漏、缺少接管或误连另一实例均须报错。分端记录 C 自比结果，接入 Rust 后再提交三份副本组合的证据。

## 复测命令

在兼容工作树执行两组单测，保留 `COMPAT`，然后切到 Rust 主工作树。

```sh
COMPAT="$PWD"
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
```

在 Rust 主工作树根目录执行。默认做两份独立 C 自比。需要增加第三份候选时，先将 `SEAF_RUST_BIN` 导出为本地 Linux 版 `seaf-server` 的绝对路径。示例使用[候选启动器](../../environments/rust/read_server.py)，校验实际产物摘要。

```sh
PYTHONPATH="$COMPAT/tests:$COMPAT/environments/rust:$PWD" uv run --offline --no-cache python -B - <<'PY'
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from ci.baseline import build_c, c_server, replay
from read_server import ReadServer
import identity_handoff_fixture as fixture

binary = os.environ.get("SEAF_RUST_BIN")

def candidate(root, db, *, config_append=""):
    mysql = {"mysql_id": db.container_id, "mysql_env": db.env} if db is not None else {}
    return ReadServer(root, binary, c_server.image_id(), config_append=config_append, **mysql)

with TemporaryDirectory() as tmp:
    sql = Path(tmp) / "mysql"
    build_c.export(build_c.main_root() / "repos/seafile-server", f"{build_c.REVISION}:scripts/sql/mysql", sql)
    for backend in ("sqlite", "mysql"):
        report = fixture.run(replay, backend, candidate if binary else None, sql_dir=sql)
        if binary:
            replay.require(report["programs"]["candidate"] == replay.file_sha256(Path(binary)), "候选产物不符")
        print(replay.canonical(report))
PY
```

[回放入口](../../tests/identity_handoff_fixture.py)的 `profiles` 分别记录 `baseline` 与 `handoff`。每个场景的 `cases` 保留阶段、方法和逐次证据，`sha256` 对整组 `cases` 取摘要。`setup.process` 记录交接场景共用的 C 造数进程。`instances[].processes` 按首次启动、重启、C 接管、C 再重启排序，附程序、镜像、配置摘要、容器、PID、socket、客户端路径、调用数及停服导出的数据库和对象摘要。MySQL 另记实例 UUID 和容器。候选只在第三份副本的前两个阶段启动。

## 验证结果

使用 [Rust 基线工具 6992aa9](https://github.com/llwsb001/seafile-server-rs/tree/6992aa98073bc64a9c1b082d368a6cce6dcd81a7/ci/baseline) 复测。原版 C 产物 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，原客户端为 `/opt/c-src/python/seafile/rpcclient.py`。兼容测试 95 项通过，其中[本次新增 7 项](../../tests/test_identity_handoff_fixture.py)。Rust 启动环境 7 项通过。

| 后端 | 场景 | 冻结步骤 | 补充回读 | SQL 检查 | 对照 SHA-256 |
| --- | --- | ---: | ---: | ---: | --- |
| SQLite | baseline | 4 | 1 | 31 | `694d150951953204314d402d234674120c6cfbc4d813397c9cc738cfa1a73454` |
| SQLite | handoff | 21 | 4 | 159 | `7e1e6d7d4ebf71498b2ec4ef60c550443ba1257e123f0ce7d3650d5c37169083` |
| MySQL 8.4.13 | baseline | 4 | 1 | 31 | `fe6d6cf0527b7dc4d0177dfa5cd783bcc62d444d6de9aacd30eb0f9bef726fba` |
| MySQL 8.4.13 | handoff | 21 | 4 | 159 | `ac087ceb850f077ec1e9201cef424b55134e86ed758bdb6155daf38b3687a8f8` |

两端各自两份原版 C 逐步一致。表中按一条完整流程计数，SQL 检查数为各步 `inspect` 项数之和。就绪探测另计。

- 基础回读按 2、1、1、1 步运行，检查所有者和写权限。交接场景先由 C 执行一次 4 步造数，再从同一停服快照复制。每份副本按 9、3、5、4 步运行。两端均能登录，初始权限为 `r`，配额 50 时增量 80 返回 -1。改为 `rw`、配额 200 和 `librarian` 角色后再次签发，重启后增量检查返回 0，两个库的令牌均可回读。
- 原版 C 接管并撤销分享，再次重启后权限仍为 `null`，登录、角色、配额及两个库的令牌均保持。每次切换核对其余业务行和 16 个提交、7 个 FS 对象，存储 SHA-256 为 `a8fbc57ee12bf52b0526826407b6f335e3adf3f88916c2074553f9bbefa0ca37`。
- [原客户端探针](../../tests/identity_handoff_probe.py)每步只发一次请求，同时取得原文及解码。签发值先验证格式、唯一性、主键和库及账号关联，原帧只替换已验证的令牌。首条随停服快照继承，第二条必须在各副本独立签发。数据库检查覆盖账号、角色、个人分享、配额和两张令牌表。SQLite 另核对账号自增序号，MySQL 保留安装表的 `is_department_owner` 列。这两组场景的原始响应和解码均一致，表中不同的摘要来自 SQL 证据。

本次只实跑原版 C 自比。候选工厂的切换顺序由单测覆盖，真实 Rust 接管、HTTP 上传及外部消费者待验证。
