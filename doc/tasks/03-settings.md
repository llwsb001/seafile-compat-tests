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
