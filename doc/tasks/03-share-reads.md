# 阶段 3 · 普通库分享列表和组织授权查询

## 范围与通过条件

逐端验证 [v5 普通分享](../../fixtures/v5/shares.json)和[组织分享](../../fixtures/v5/org-shares.json)的个人、群组、内部公开、跨组织及目录查询。补齐原清单中的按子目录查用户和群组。核对原始返回与 Python 解码、按组和按用户的顺序、分页及撤销前后数据。只执行一次写操作，验证服务重启、C 接管与持久化。Python 声明和 C 注册不一致时保留 C 返回。只在隔离副本造数。

## 验证

用 Rust 仓库的 [C 启动器](https://github.com/llwsb001/seafile-server-rs/commit/66cd09b774c043420cc6afdf65f40a72244c13d2)和原版 Python 客户端。锁定原版 C `6b13248efe65bf743883998050197dd80839843b`，使用 [v2 权限副本](03-permission-replay.md)。SQLite 和 MySQL 各自恢复两份独立原版及可选的第三份 Rust。表结构来自各自原版，MySQL 使用锁定安装 SQL。核对客户端、进程、数据库、原始响应、解码、列表顺序、即时状态及停服导出的对象。不修改冻结数据，不采用 Go 专属开关或预期，不打印凭据。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
```

在 Rust 工作树设置 `COMPAT` 为本任务的工作树，按[权限回放的复测入口](03-permission-replay.md#复测入口)准备隔离实例和 `sql_dir`，分别执行两个后端的回放。单端、缺失的业务场景和未运行的候选都独立标记。 回放入口为 `tests/share_read_fixture.py` 的 `run(api, backend, candidate=None, *, sql_dir=None)`。
