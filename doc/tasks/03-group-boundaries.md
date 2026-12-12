# 阶段 3 · 大型部门继承与姓名前缀

## 范围与依赖

[群组复审](https://github.com/llwsb001/seafile-server-rs/pull/29)发现两处超出[成员顺序专项](03-group-order.md)的差异。把它们作为独立断言加入同一入口，保留原有测试和冻结样本。原版只用 `6b13248efe65bf743883998050197dd80839843b` 的 C 服务和 Python 客户端，使用已有 Rust 基线工具、隔离 MySQL 8.4 和原版镜像。

## 命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
```

按[成员专项运行方式](03-group-order.md)重放。每个后端独立恢复两份原版副本，接入候选后追加一份 Rust。核对请求、原始响应、客户端解码、服务身份、起始数据与存储对象，保留原有成员写入、重启与原版接管检查。任何写入只在测试副本上进行。

- 给合成成员 `d'angelo@example.test` 增加带反斜杠和撇号的前缀。SQLite 预期空，MySQL 按本端原版预期匹配。
- 对 SQLite 深度 64、3,907 个叶子和 MySQL 深度 16、4,096 个叶子的部门树，检查直接成员、不含祖先、少一个叶子的祖先继承和完整继承。各端两份 C 及 Rust 必须都返回 `[1, 0, 1, 1]`。单独统计四步，避免批量成员查询的成功掩盖继承失效。
