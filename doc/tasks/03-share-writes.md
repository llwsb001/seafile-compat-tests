# 阶段 3 · 普通库分享写入

## 范围与通过条件

按 [v3](../../fixtures/v3/README.md) 逐个场景对照个人分享、群组分享、标准模式与云模式的内部公开。覆盖重复写入、无效权限、大小写、锁失败和重试，逐步检查三张分享表及有效权限，停服重启后由原版 C 接管续写并验证。补测 `seafile_repo_set_access_property`、`WebAP`、`seafile_remove_repo_group` 和 `repo_has_been_shared`。保留原始请求次数，写入不能重复执行。仅在隔离副本演练写入。

## 验证

用 Rust 仓库的 [C 启动器](https://github.com/llwsb001/seafile-server-rs/commit/66cd09b774c043420cc6afdf65f40a72244c13d2)和原版 Python 客户端。锁定原版 C `6b13248efe65bf743883998050197dd80839843b`，使用 [v2 权限副本](03-permission-replay.md)。SQLite 和 MySQL 各自恢复两份独立原版及可选的第三份 Rust。表结构来自各自原版，MySQL 使用锁定安装 SQL。核对客户端、进程、数据库、原始响应、解码、列表顺序、即时状态及停服导出的对象。不修改冻结数据，不采用 Go 专属开关或预期，不打印凭据。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
```

在 Rust 工作树设置 `COMPAT` 为本任务的工作树，按[权限回放的复测入口](03-permission-replay.md#复测入口)准备隔离实例和 `sql_dir`，分别执行两个后端的回放。单端、缺失的业务场景和未运行的候选都独立标记。 回放入口为 `tests/share_write_fixture.py` 的 `run(api, backend, candidate=None, *, sql_dir=None)`。
