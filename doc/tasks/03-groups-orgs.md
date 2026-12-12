# 阶段 3 · 群组、部门和组织的双库回放

## 范围

以锁定原版 C `6b13248efe65bf743883998050197dd80839843b` 为准，在每端隔离副本中建立 v2 身份数据，执行 [v5 群组](../../fixtures/v5/groups.json)与[组织](../../fixtures/v5/organizations.json)场景，补齐注册名和边界。区分原版 SQLite 的三个身份库与 MySQL 的 ccnet_db。只在测试副本内注入事务回滚、组织关联失败和删除失败。观察部分写入、层级、人员角色、列表顺序和原版接管。

原始夹具保持不变。由本端 C 生成快照和预期，不采用 Go 的预期覆盖。遇到两个数据库的自增号行为不同，按实测保留返回 ID，后续使用同端 ID 引用。为还未接入分享方法的服务提供群组和组织独立运行入口，明确列出暂未纳入的步骤。

## 验证与依赖

复用 [账号探针](https://github.com/llwsb001/seafile-compat-tests/pull/79)及 Rust 工作树 `ci/baseline` 内的 C 镜像、原客户端和独立数据库驱动。先运行 `uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py' -v`。在 SQLite 和 MySQL 上按相同快照各执行独立两份 C 自比，比较响应字节、解码、数据库行与重启后可见结果。再按 Rust 任务进度传入候选工厂，比较第三份副本并执行 C 接管。未运行的候选步骤单列，不计为通过。
