# 阶段 3 · 带权限的目录浏览、授权与撤销

## 范围

用[冻结的 v2](../../fixtures/v2/README.md)两份快照和原始请求，在标准和云模式下逐端核对 `check_permission`、`check_permission_by_path` 和 `list_dir_with_perm`。锁定上游 C `6b13248efe65bf743883998050197dd80839843b` 是唯一裁决依据。场景覆盖所有者、直接分享、群组祖先、内部公开、虚拟库、授权撤销、目录查找和无权限的请求。

SQLite 从经过摘要校验的临时副本启动。MySQL 在独立的全新实例用锁定安装 SQL 建表，取相同的合成场景和对象，按原表结构重建有效业务关系，再由该端 C 实测。不得修改原始夹具。服务仅在隔离网络运行，固定内部 HTTP 配置，云模式只通过受限的测试参数打开。持久化断言和返回值分开比较，禁止在报告中输出用户密码。

## 命令和通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
```

每端独立恢复快照并运行两份 C，对比请求、原始返回、Python 解码、进程身份、数据库和对象摘要。接入候选后，同一场景在第三份副本比较，保留预期授权和拒绝。其余分享写入、真实 Seahub 登录与目录确认由服务端和后续任务分别验收。

## 复测入口

在 [Rust 启动器 #31](https://github.com/llwsb001/seafile-server-rs/pull/31) 的工作树 `f89eafc2a4fc2ff9ef7d3f80317510c6760ff62e` 运行。把 `COMPAT` 设为本兼容工作树，预先准备已锁定的 C 镜像和本地 MySQL 8.4 镜像。默认仅运行两份 C。可向 `run` 传入第三个参数 `candidate(root, db, *, config_append)` 以增加 Rust 副本。

```sh
PYTHONPATH="$COMPAT/tests:$PWD" uv run --offline --no-cache python -B - <<'PY'
from pathlib import Path
from tempfile import TemporaryDirectory
from ci.baseline import build_c, replay
import permission_fixture as p
with TemporaryDirectory(prefix="permission-sql-") as base:
    sql=Path(base)/'sql'
    build_c.export(build_c.main_root()/"repos/seafile-server", build_c.REVISION+":scripts/sql/mysql", sql)
    for backend in ("sqlite","mysql"):
        print(replay.canonical(p.run(replay,backend,sql_dir=sql)),flush=True)
PY
```

## 双库原版自比

锁定 C 产物为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`。每端分别恢复两份副本，每份回放 29 个冻结请求及 35 个补充请求，独立比对响应原文和原客户端解码，共 128 次调用。停服导出后，数据库和存储对象均与启动前一致。MySQL 8.4.13 使用锁定的安装 SQL，按 18 张业务表逐一核对造数行数。SQLite 使用 v2 归档中的五个数据库。两个后端各自运行同一组权限、空参数、错误目录、分页、父组授权、撤销及云模式检查。

| 场景 | 例数 | 其中带错误码 | SQLite 对照摘要 | MySQL 对照摘要 |
| --- | ---: | ---: | --- | --- |
| 标准 | 51 | 17 | `5ecf5fdbd75a15fddc89ed32b8f003ed3bf923878c521ab68a64b11a9785174c` | `591171a53bf18c92be587c6cdd98eb2ea93650fbc3935f4663bffd7c9cdd3c0b` |
| 云模式 | 7 | 1 | `22c0d9dfafd1ae170a8c1db2e41a4f211eeff3026bd25b092ee027428bbd2d3f` | `22c0d9dfafd1ae170a8c1db2e41a4f211eeff3026bd25b092ee027428bbd2d3f` |
| 撤权 | 6 | 2 | `df166a76ceddaa3142f5a12488a804123f7d6cfe4e5034d595e24bd8f3d32dac` | `df166a76ceddaa3142f5a12488a804123f7d6cfe4e5034d595e24bd8f3d32dac` |

直接分享的收件人用全大写邮箱查询时，SQLite 返回 null，MySQL 返回 `r`。两端分别断言。普通所有者能看到根目录中 `docs` 的分享标记，普通读者看到的同一目录不带标记。撤销个人和父组授权后，两个目录请求都收到 `Access denied`。

本次只验证原版及候选适配器的输入约束。Rust 权限实现及真实 Seahub 浏览仍待对照。
