# 阶段 3 · 服务配置的原客户端回放

## 目标

为 [v5 配置请求](../../fixtures/v5/config.json)接入 C 和 Rust 两种候选模式。原始夹具和预期保持不变，按锁定上游 C `6b13248efe65bf743883998050197dd80839843b` 的实测结果裁决。只向无外网的临时服务追加经过校验的固定配置段。配置文件原始空白、中文、转义、空值、边界整数与数据库覆盖都要验证。对象保持不变。

## 验收

从兼容仓库执行下列单测。再用同轮 Rust 配套任务的 `ci/baseline/c_server.py`、原版 Python 客户端、SQLite 和 MySQL 独立副本各跑两份 C 自比。写操作只调用一次，核对 55 步的原始响应、可用的 Python 解码以及 SeafileConf 行。原版接管后额外写入与重启回读。检查传入原版 C 冒充候选会失败。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
```

Rust 对照复用上述同一流程，单独记录候选产物、后端、重启及接管。只有两端都通过才能认定配置场景回放完成。

## C 自比结果

从 [Rust 验收驱动提交 db460dc](https://github.com/llwsb001/seafile-server-rs/commit/db460dc10fd5a53321c23e2db066fb2adc38fb91) 根目录执行，`COMPAT` 指向本任务的兼容测试工作树。需要锁定的 C 镜像和本地 `mysql:8.4`。

```sh
PYTHONPATH="$COMPAT/tests:$PWD" uv run --offline --no-cache python -B - <<'PY'
from ci.baseline import replay
from config_fixture import run
for backend in ("sqlite", "mysql"):
    print(replay.canonical(run(replay, backend)), flush=True)
PY
```

| 后端 | 各副本调用 | 取得 Python 解码 | 即时 SQL 检查 | 254 个 x 后追加“界” |
| --- | --- | --- | --- | --- |
| SQLite | 71 | 67 | 25 | 写入返回 0，保留 255 字节，末两字节为 78E7。再次读取返回 `{}` |
| MySQL 8.4.13 | 71 | 67 | 25 | 写入返回 -1，未插入行。再次读取返回 `{"ret":null}` |

55 步冻结请求中，三个空参数和一次截断后读取只比较原始帧。另有 16 步验证重复行、数据库 NULL、排序规则、完整的 255 个字节、插入和更新失败、原版接管后将历史期限改为 51 并重启回读。固定断言来自上述双 C 实测。两端分别按 60、5、5、1 步重启，配置变更不改变对象清单。同一份 C 作为候选时两端都以“服务端身份不符”拒绝。25 项场景单测和 5 项适配器单测通过。

本 PR 只报告 C 自比。双库候选验收由 [Rust 配套 PR](https://github.com/llwsb001/seafile-server-rs/pull/31) 实施。
