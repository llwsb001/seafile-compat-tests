# 阶段 3 · 群组成员顺序与前缀

## 范围

针对 [Rust 群组实现](https://github.com/llwsb001/seafile-server-rs/pull/29) 的两次独立审查，固定带撇号的合法姓名、分页和跨组成员列表的回归测试。复用[群组与组织回放](../../tests/group_fixture.py)和同一份原版客户端探针，单独运行本专项。保持原有 85 步和冻结样本不变。

SQLite 覆盖原版默认表、执行 `ANALYZE GroupUser` 后、增加复合索引并更新统计后三种状态。MySQL 使用与原版群组只读回放相同的表和统计。比较 1 至 65,536 个 ID 的代表性请求，以及重复、倒序和稀疏输入。校验返回列表非空、去重与原始顺序，不在客户端排序。前缀与分页场景先在隔离副本添加一位成员，重启、让 C 接管回读并删除，重启再次验证。

## 入口与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
```

以 `tests/group_order_fixture.py` 的 `run(api, backend, candidate=None)` 为入口。按 Rust 仓库 `ci/baseline/replay.py` 的 API 在 SQLite、MySQL 分别执行两份锁定原版 C `6b13248efe65bf743883998050197dd80839843b`，再与同端第三份 Rust 进程逐项比对。核对原始帧、客户端解码、隔离实例和停服导出。各阶段结果和未验证范围随任务记录。
