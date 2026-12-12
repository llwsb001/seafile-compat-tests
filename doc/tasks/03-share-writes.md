# 阶段 3 · 普通库分享写入

## 范围与通过条件

按 [v3 清单](../../fixtures/v3/manifest.json) 的原始顺序回放个人、群组、标准模式内部公开和云模式内部公开。清单中的旧 C 提交和 `expected.json` 不参与裁决。保留冻结文件，校验 v3 清单、[v2 授权快照](03-permission-replay.md)及对象归档的 SHA-256。预期来自同一后端的两份独立原版 C，提交锁定为 `6b13248efe65bf743883998050197dd80839843b`。

- 64 个原有写入步骤包含重复分享、无效权限、大小写、锁失败与重试、改权和撤销。另加 7 步验证第 83 项 `seafile_remove_repo_group` 按分享者及整组删除，使用原本没有分享的第 3 组。第 16 项 `seafile_repo_set_access_property` 单独回放 11 步，同时核对 `WebAP` 和属性回读。
- 每个写请求只发一次，包括 v3 标记为 `raw` 的缺参请求。使用原版客户端记录本次请求、响应原文和解码结果的摘要，核对进程、服务名、socket 对端、数据库及配置。每步先按主键读取 `SharedRepo`、`RepoGroup`、`InnerPubRepo` 和 `WebAP`，再读三组有效权限及第 87 项 `repo_has_been_shared` 的两种群组参数。
- SQLite 在独立连接执行 `BEGIN IMMEDIATE`。MySQL 仅在新建的隔离实例内将 InnoDB 锁等待设为 1 秒，在服务启动前生效。另一连接对目标表执行 `SELECT COUNT(*) … FOR UPDATE`，确认持锁后再发送写请求。要求失败时分享表及有效权限不变，释放锁后按清单重试并确认写入生效。
- 每个场景从还原的副本开始，依次执行写入、同程序重启回读、原版 C 接管回读及续写、原版 C 再重启回读。前一个服务停服并导出数据后才启动下一个服务。每次停服核对分享行、其余业务行和存储对象摘要。

## 复测命令

在兼容工作树运行单测。本次分别通过 51 项和 6 项，其中 8 项为新增分享回放检查。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
```

使用 Rust 仓库 [66cd09b 的 C 启动器](https://github.com/llwsb001/seafile-server-rs/commit/66cd09b774c043420cc6afdf65f40a72244c13d2)。预先准备锁定的 C 镜像和本机 `mysql:8.4`，将 `COMPAT` 设为本兼容工作树的绝对路径，在 Rust 工作树根目录运行。可将循环中的后端改成单个 `sqlite` 或 `mysql`。命令只打印版本、计数和摘要。

```sh
for backend in sqlite mysql; do
  PYTHONPATH="$COMPAT/tests:$PWD" uv run --offline --no-cache python -B - "$backend" <<'PY'
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from ci.baseline import build_c, replay
import share_write_fixture as fixture

with TemporaryDirectory(prefix="share-sql-") as tmp:
    sql = Path(tmp) / "sql"
    build_c.export(build_c.main_root() / "repos/seafile-server",
                   build_c.REVISION + ":scripts/sql/mysql", sql)
    report = fixture.run(replay, sys.argv[1], sql_dir=sql)
    print(report["backend"], report["c_revision"], report["client"],
          report["source"].get("mysql_version"), report["writes"], report["calls"])
    for name, profile in report["profiles"].items():
        print(name, profile["writes"], profile["calls"], profile["sha256"],
              sum(c.get("error") is not None for c in profile["cases"]),
              profile["instances"][0]["processes"][0]["sha256"])
PY
done
```

[回放入口](../../tests/share_write_fixture.py) 为 `run(api, backend, candidate=None, *, sql_dir=None)`。若提供 `candidate(root, db, *, config_append="")`，第三份独立副本先由候选程序写入和重启，再交原版 C 续写和重启。候选与原版的产物摘要必须不同。MySQL 使用锁定安装 SQL 建表，移植 v2 的 18 张业务表，不传入正式部署配置或凭据。

## 双库原版自比

SQLite 和 MySQL 8.4.13 各自两份原版逐步一致。C 产物为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，客户端为 `/opt/c-src/python/seafile/rpcclient.py`。下表计数按每端每份副本统计，共 82 次写入和 525 次读取。607 次请求均同时比较原文和解码，启动器自身的就绪探测另计。

| 场景 | 写请求 | 全部请求 | 带错误码 | SQLite 对照摘要 | MySQL 对照摘要 |
| --- | ---: | ---: | ---: | --- | --- |
| 个人 | 21 | 146 | 6 | `6c92dc76ffb1798776cf2f8b2bb2545919407bdfb52ddb17e8daf3de88526fcf` | `230fc05629b7c5fac79611a42bf5d29e7c9a81dc1eedf3cc37e55cf773a875ae` |
| 群组 | 24 | 164 | 6 | `f841f7c250e9fad56e18b3b76ef41770ce3218f071ccbb287d1a1cdcba3e2f6b` | `90e7fa6e3c5555d8c159eca56db5728b990fc350002db3cb38aaab469697223d` |
| 内部公开 | 13 | 98 | 3 | `e7346348b610d959f2e17c4361528d20e4e5f64e1ef05bec73b15013c2f8b7c0` | `3eda8cdb44dcca6df7cf084faf676b6d601450e8d06d873a640f217a8b89ba85` |
| 云模式内部公开 | 13 | 98 | 3 | `6d02425d60b821a7341808b85e0353b2f33b201efd6ed98590ae3cbdf99e8331` | `818ab27084e50badea9d10eef27edb36babc5f0254be0ee9b3e3c40d7dbdd545` |
| 访问属性 | 11 | 101 | 6 | `823f15e90c8207a8b35e313b11d5a4c3729a0923f34692eba61699d8df4a98ae` | `1d558f0960f68f8d0f5a31d6ec6b63c10caf9fe28f9ea37d5c4b13add46ffbdf` |

两个后端都能用大写邮箱添加个人分享并改成 `rw`。使用大写邮箱撤销时，SQLite 仍保留 `rw`，MySQL 已删除该行。两端重复添加个人分享均返回 0 并保留旧权限，重复群组分享则返回 -1。撤销祖先群组后权限回落为子组的 `r`，再撤销子组即无权读取。

标准与云模式均写入内部公开行，写入空权限会保留 SQL NULL。云模式访客始终没有该项授权。内部公开与 `WebAP` 均不会单独使 `repo_has_been_shared` 返回 1。原版 C 接管时读到 `private`，改为 `own` 后重启仍读到 `own`。

本轮未运行 Rust 候选。v5 列表、目录分享、真实 Seahub 消费和并发写入不在本次验收范围内。未采用 Go 专属启动开关、范围限制或并发预期。
