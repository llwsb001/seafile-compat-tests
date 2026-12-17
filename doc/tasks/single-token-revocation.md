# 单条同步令牌吊销对照

保留 v5 冻结输入和原有 C 自比。按调用方显式选择的单条吊销例外，对照 SQLite 原版多表删除失败和 MySQL 未登记设备时返回成功但保留令牌。使用同一后端的两份原版和一份 Rust 隔离副本，分别检查原始回包、两张表、内置 HTTP 缓存、失败回滚、重启与 C 接管。测试只使用合成令牌。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_sync_token*.py'
```

双后端运行入口由 seafile-server-rs 的 `ci/baseline/check_quota_tokens.py --part tokens` 提供。不得修改冻结文件或把预期差异报告为等价。
