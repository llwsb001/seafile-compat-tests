# 阶段 3 · 群组、部门和组织的双库回放

## 范围

以锁定原版 C `6b13248efe65bf743883998050197dd80839843b` 为准，在每端隔离副本中建立 v2 身份数据，执行 [v5 群组](../../fixtures/v5/groups.json)与[组织](../../fixtures/v5/organizations.json)场景，补齐注册名和边界。区分原版 SQLite 的三个身份库与 MySQL 的 ccnet_db。只在测试副本内注入事务回滚、组织关联失败和删除失败。观察部分写入、层级、人员角色、列表顺序和原版接管。

原始夹具保持不变。由本端 C 生成快照和预期，不采用 Go 的预期覆盖。遇到两个数据库的自增号行为不同，按实测保留返回 ID，后续使用同端 ID 引用。为还未接入分享方法的服务提供群组和组织独立运行入口，明确列出暂未纳入的步骤。

## 验证与依赖

复用 [账号探针](https://github.com/llwsb001/seafile-compat-tests/pull/79)及 Rust 工作树 `ci/baseline` 内的 C 镜像、原客户端和独立数据库驱动。先运行 `uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py' -v`。在 SQLite 和 MySQL 上按相同快照各执行独立两份 C 自比，比较响应字节、解码、数据库行与重启后可见结果。再按 Rust 任务进度传入候选工厂，比较第三份副本并执行 C 接管。未运行的候选步骤单列，不计为通过。

## 复测

从有本地锁定 C 镜像和 `mysql:8.4` 的 Rust 工作树执行。Rust 驱动使用提交 `769540b0bb504684d445fa0dc3c19bb24fb44585`。以下示例的 `COMPAT` 指向包含这次变更的兼容工作树。

```sh
PYTHONPATH="$COMPAT/tests:$PWD" uv run --offline --no-cache python -B - <<'PY'
from ci.baseline import replay
from group_fixture import run
for backend in ("sqlite", "mysql"):
    for part, shares in (("groups", False), ("groups", True), ("organizations", False)):
        result = run(replay, backend, part=part, shares=shares)
        print(replay.canonical(result), flush=True)
PY
```

每条写请求只执行一次。记录实际请求、原始响应和原版 Python 解码的摘要。群组与组织的创建时间按微秒检查本次操作的时间范围及跨请求、跨重启的稳定性后再比较，其余字段和顺序保留。MySQL 和 SQLite 的组织关联故障分别用临时实例内的触发器和副本内的触发器制造。

## C 自比与待核对项

| 后端 | 群组 | 加上群组分享 | 组织 | 父部门创建失败后新建的三个 ID |
| --- | --- | --- | --- | --- |
| SQLite | 25 项，85 步 | 30 项，100 步 | 23 项，89 步 | 4、5、6 |
| MySQL 8.4.13 | 25 项，85 步 | 30 项，100 步 | 23 项，89 步 | 5、6、7 |

增加分享的 100 步包括群组的 85 步，不重复计数。群组检查 10 项即时查询，组织检查 47 项。组织建组的关联被拒时，已创建的群组和部门路径保留。删除组织的最后一步被拒时组织行仍在，先前已删除的账号和群组没有恢复。两端均在重启后再次核实这两种部分写入。冻结断言内的 `go_expected` 不参与裁决。

- SQLite 临时副本上追加的正常 `remove_org_group` 请求遇到原版连接中断。该项目前只对照原版有响应的非法参数和关联保留状态。有效关联删除的兼容性未验证，不能据此判定组织功能可切换。
- 一次 MySQL 双 C 重跑中，`unique-members-across-groups` 的原始及解码摘要均不同。原版使用无排序子句的 `SELECT DISTINCT`，没有证据确定具体原因。在临时副本还原后先对 `GroupUser` 执行 `ANALYZE TABLE` 再启动只读场景。仍按返回顺序逐字比较，出现差异直接失败。
- 此处只记录 C 对 C 的结果，脚本在提供候选时才执行第三份独立副本。Rust 对照结果须由相应的服务端任务另行验收。
