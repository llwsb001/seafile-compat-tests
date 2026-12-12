# 阶段 3 · 账号、配额、分享和令牌交接

## 范围与依赖

按 [v5 基础回读](../../fixtures/v5/baseline.json)和[跨模块交接](../../fixtures/v5/handoff.json)运行原有 4 步及 21 步，保留请求、顺序、原始响应、原客户端解码与 SQL 检查。使用 [v2 权限种子](../../fixtures/v2/README.md)的独立副本。仅使用冻结的合成账号和测试数据，不输出登录凭据或令牌原文。以 `6b13248efe65bf743883998050197dd80839843b` 的 C、Python 客户端和安装 SQL 为准，保留两个后端各自的结果。

依赖本机 Docker、C 镜像、MySQL 8.4 隔离实例和[原版回放入口](https://github.com/llwsb001/seafile-server-rs/tree/d70496fe45de26e75cf278e4f672d3272fc45c6d/ci/baseline)。不修改冻结样本和现有 Go 流程。

## 命令与通过条件

在本工作树执行两组单测。设置 `COMPAT` 为当前兼容工作树绝对路径，再从 Rust 主工作树启动自比。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
PYTHONPATH="$COMPAT/tests:$PWD" uv run --offline --no-cache python -B - <<'PY'
import tempfile
from pathlib import Path
from ci.baseline import replay, build_c
import identity_handoff_fixture
with tempfile.TemporaryDirectory() as tmp:
    sql = Path(tmp) / "mysql"
    build_c.export(build_c.main_root() / "repos/seafile-server", f"{build_c.REVISION}:scripts/sql/mysql", sql)
    for backend in ("sqlite", "mysql"):
        print(replay.canonical(identity_handoff_fixture.run(replay, backend, sql_dir=sql)))
PY
```

- 两端分别由 C 创建初始用户、分享、配额和合成令牌。基于同一停服快照拆成两份原版和一份可选候选。每次核心切换都先停服并导出上一阶段副本，核实程序、socket 对端、原客户端、输入数据、容器和数据库身份。
- 由候选读取并更新权限、配额和角色，签发第二个测试令牌。核对重启、原版接管、原版撤销和再次重启后的持久化。逐次比较受影响的行与对象摘要。随机值仅按别名验证唯一性和关联。
- 失败、步骤遗漏、缺少接管或误连另一实例均须报错。分端记录 C 自比结果，接入 Rust 后再提交三份副本组合的证据。
