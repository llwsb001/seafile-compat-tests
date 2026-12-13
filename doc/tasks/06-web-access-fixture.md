# 阶段 6 · 按锁定原版回放 Web 令牌和配置开关

## 范围与依赖

保持 v2、v4、v7 冻结样本不变。用锁定原版重新裁决 v4 请求，扩展隔离 Rust 启动适配，仅允许枚举的 fileserver 组合，不开放任意配置或环境变量注入。

与 Rust 仓库的阶段 6 任务配套，回放入口位于 Rust 仓库的 `ci/baseline/check_web_access.py`。兼容仓库提供测试、枚举配置和真实进程适配。

原版 C 服务、建库 SQL 和 Python 客户端固定到 `6b13248efe65bf743883998050197dd80839843b`。v4 和 v7 的清单引用较早提交 `fa46d4c43a9a23ff2f70acf92c14e6cb28955664`，只复用冻结场景和样本，保留历史预期。与当前基线有差异时记录实测，不替换业务基线。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
# 以下在 Rust 仓库的配套工作树执行
uv run --offline --no-cache --script ci/baseline/check_web_access.py
```

每端还原两份独立 C 副本，验证真实进程、数据库归属、原版 Python 客户端和返回原文、进程重启、有效期、单次和多次使用、有效操作和参数错误。追加内置 HTTP 的普通访问令牌场景，报告只记录令牌别名和不可逆摘要。

SQLite 与 MySQL 分别从同一后端的同一停写输入还原独立副本。先核对两份 C 进程实测，再单独验证 Rust 候选。核实原版客户端、服务端路径、程序摘要、连接归属、配置及数据库身份。比较业务表和对象清单。全程隔离，不共用写入副本。报告不得包含实际令牌、密钥、口令或校验器。

保留每端输入、实测步骤、程序和报告摘要。失败、跳过和未覆盖项单列，不能据此判定阶段 6 整体通过。

## 原版独立复测

本次兼容测试代码为 `deb8796b530ad3ff6ed6e086df075aed6563fac9`。准备锁定 C 镜像及本地 `mysql:8.4`，将 `COMPAT` 设为该兼容工作树的绝对路径。在支持 `web_profile` 的 Rust 工作树根目录执行以下命令，可单独复测双库原版。

```sh
PYTHONPATH="$COMPAT/tests:$PWD" uv run --offline --no-cache python -B - <<'PY'
from pathlib import Path
from tempfile import TemporaryDirectory
from ci.baseline import build_c, replay
import web_access_fixture as fixture

with TemporaryDirectory(prefix="web-sql-") as tmp:
    sql = Path(tmp) / "mysql"
    build_c.export(build_c.main_root() / "repos/seafile-server",
                   f"{replay.REVISION}:scripts/sql/mysql", sql)
    for backend in ("sqlite", "mysql"):
        report = fixture.run(replay, backend, sql_dir=sql)
        print(backend, report["calls"], replay.digest(report))
        for name, p in report["profiles"].items():
            print(name, p["calls"], p["sha256"], p["historical_differences"])
            print([i["input_sha256"] for i in p["instances"]])
PY
```

## 双库 C 自比结果

兼容仓库测试通过 363 项，Rust 启动适配器测试通过 12 项。本次每端各还原两份独立副本，每份在四组配置中启动五个进程、执行 92 次业务调用，合计 368 次，启动就绪探测另计。两端各自通过自比，原始 JSON 结构和原版 Python 解码结果与 v4 历史预期的 49 步均无差异。

| 配置 | 每份调用 | SQLite 与 MySQL 分别实测的相同场景摘要 |
| --- | ---: | --- |
| `lifecycle` | 44 | `0a2233a982beea39d6798f035d53fb579f4cb635fdbb9d0493b56c0d79255c58` |
| `leading-zero-ttl` | 3 | `049e61bde3aabc2b5d0bdeb59ea82de7e2b0bebdf4ddca5b3e84c3c91ea0c7fb` |
| `env-enabled` | 2 | `260012dc33fce5e5c3a9d6205a01a4189a3d804131beaf30279fde1b52d57c77` |
| 内置 HTTP 普通操作 | 43 | `0596ccce14db61a1d529cf162dc49e73e8a637a0f20e91df4b8fd318a968d60f` |

重启后，原进程签发且可重复使用的令牌查询为空，新进程签发的一次性令牌可查询一次。`web_token_expire_time=03` 下，立即查询有效，实测等待 3.20 至 3.22 秒后查询为空。外部模式覆盖 15 个操作和缺参、无效操作等错误。内置 HTTP 模式覆盖 11 个普通操作，分别验证 `0`、`-1` 和 `2` 的消费行为。四份副本各用 8 个独立客户端并发查询同一枚一次性令牌，均为 1 次成功和 7 次空，随后再查为空。四份记录均保留实际获胜的连接编号，比较时仅忽略获胜者顺序。

| 后端 | 停写输入 SHA-256 | 本次整份报告 SHA-256 |
| --- | --- | --- |
| SQLite | `6a49cf9db9b7d4c60e5ebbf3e79f24416e650c94f11eb9cf69b4e4be374ec78a` | `5ee63c4a5e857a45bcd332c87df413e9a049424215f0a42faa056f58dc90457b` |
| MySQL 8.4.13 | `984fcc409b5628265c24e777661b87248919db1ae339b88a804e04c05ed278d6` | `b849b20cc92e7ef33e25e7aafd4e6bfa92879731d9d4c9801ff9ad64a6de83de` |

锁定 C 产物 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，原版 Python 客户端 SHA-256 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。停服后各端业务库和对象清单与本端输入一致。场景摘要只替换签发响应中的动态值，保留原文字节格式、参数、步骤和解码差异。整份报告另含每次运行的容器、计时及签发摘要，复测时会变化。

本项 C 自比无失败或跳过。Rust 候选由配套检查验收。内置 HTTP 的 ZIP 后台任务、实际传输及其他路由未在此验收。
