# 阶段 4 · 冻结空文件及目录写入与原版续写

## 范围与依赖

从同一 C 快照回放第 23、24、25 项的普通未加密 v1 库写入。覆盖空文件、新建目录、递归建目录、规范化、已有路径及无效路径。保留原有样本，复用普通文件和建库的对端、停服及交接核验。

原版 C、安装 SQL 和 Python 客户端锁定提交 `6b13248efe65bf743883998050197dd80839843b`。复用 [Rust 仓库的回放工具](https://github.com/llwsb001/seafile-server-rs/tree/3c723b99a9492feb6db18cc6644b45e672704b1a/ci/baseline)。暴露可传入候选服务工厂的 run 入口。补充实测双库命令与证据。所有写入只在隔离副本进行，同一份数据停服并导出后才交下一进程接管。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
```

每端恢复两份 C 自比和可选候选副本，核对原版客户端请求和解码、失败副作用、对象原文及 ID、父链、统计、事件、重启和原版接管续写。每次先停服后导出。记录动态字段和未验证项。分别记录 SQLite 和 MySQL 的结果，未验证项标为待确认。
