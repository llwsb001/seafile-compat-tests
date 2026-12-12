# 阶段 4 · 冻结历史保留与库状态的双库对照

## 范围与依赖

以 v8 `history-retention` 和原版状态写入为基础，增加第 103、120、132、134 项的独立回放。保留既有样本，记录哪些历史查询、更新、无效参数和虚拟库行为经过 C 自比。

原版 C、安装 SQL 和 Python 客户端锁定提交 `6b13248efe65bf743883998050197dd80839843b`。复用 [Rust 仓库的回放工具](https://github.com/llwsb001/seafile-server-rs/tree/3c723b99a9492feb6db18cc6644b45e672704b1a/ci/baseline)。暴露可传入候选服务工厂的 run 入口。补充实测双库命令与证据。所有写入只在隔离副本进行，同一份数据停服并导出后才交下一进程接管。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
```

每端从相同快照恢复两份 C 和可选一份候选。核对原始响应、原客户端解码、实际进程、数据库行与主键、时间范围、历史列表、状态传播、无关数据和对象不变。停服后重启，再由原版接管并续写验证。分别记录 SQLite 和 MySQL 的结果，未验证项标为待确认。
