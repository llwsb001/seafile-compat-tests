# 阶段 3 · 身份场景与账号读写对照

## 范围

[迁移方案](https://github.com/llwsb001/seafile-server-rs/blob/main/doc/rust-migration-plan.md) 要求以锁定的上游 C `6b13248efe65bf743883998050197dd80839843b` 为唯一裁决。沿用 [v2 身份场景](../../fixtures/v2/manifest.json) 的请求语义，使用本端锁定 C 新建 6 个合成用户、父部门、子组、无关组和 2 个组织，替换动态 ID 后分别执行。原 v2 快照由另一提交产生，保留原文件，不把其中响应直接当成本端预期。

对 15 项账号 Searpc 补齐查询、分页、角色、停用与恢复、改名、删除及重启。写操作每份副本只执行一次，从原版客户端捕获同一请求的原始响应和解码。仅在本次专用副本创建合成用户。比较确定性列、排序、状态和关联键，分别检查时间与随机字段，报告只输出脱敏结果。验证 C 接管回读和再次写入。

## 依赖与验收

- Rust 侧使用 `ci/baseline/replay.py` 和两套隔离数据库，本仓库复用原客户端探针与独立候选启动器。先以相同快照的两份 C 在 SQLite 和 MySQL 各自自比，再在 Rust 实现就绪后加上候选。核对服务进程、socket 对端、两端数据库、重启及接管结果。
- 用 `uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py' -v` 和 `uv run --offline --no-cache python -B -m unittest discover -s environments/rust -v` 验证。协议不一致、缺方法或缺副作用必须报错。只完成自比时标注候选仍未验证。

## 复跑与结果

在 [Rust 回放工作树](https://github.com/llwsb001/seafile-server-rs/tree/64830c7/ci/baseline)根目录设置 `CONTRACT` 指向本次兼容测试检出。从冻结文件只取请求、SQL 造数模板与检查项。从锁定 C 的实际创建结果取群组与组织 ID，保留组织 ID 类型错误用例。登录库和冲突库分别使用当次建出的普通库和加密库。

```sh
PYTHONPATH="$CONTRACT/tests:$PWD" uv run --offline --no-cache python -B - <<'PY'
from ci.baseline import replay
import ccnet_fixture as cc
for full in (False, True):
    for backend in ("sqlite", "mysql"):
        print(replay.canonical(cc.run(replay, backend, full_identity=full, tokens=full)))
PY
```

- 默认模式每副本 66 次调用，含 v2 身份组的 6 个账号用例、[v5 账号](../../fixtures/v5/accounts.json)的 33 个步骤、22 个边界调用、4 个部分失败步骤和 1 个重启后回读。接管前覆盖 15 个账号 RPC。带令牌的那一步依赖 `seafile_list_repo_tokens_by_email`，默认不计入。
- 同时打开两项开关，每副本 98 次调用，覆盖全部 37 个 v2 身份请求和 34 个 v5 账号步骤。每端每模式从同一停写快照派生两条独立的 C 执行链。分别停服、重启、接管改密、再次重启确认持久化。每次重启都使用刚停服的最新副本。核对进程、socket、对象清单、原始响应与解码摘要，以及关键操作后的 SQL 结果。
- 新用户创建时间必须为本批调用期间的微秒数，多次读取一致。校验新用户随机字段格式、仅改状态时不变、改密时变化、重启后可按原版验证。比较报告中只替换该用户三个指定响应里的时间和随机字段。原有用户来自共同快照，不替换其字段。
- 账号改名时原版遇到群组成员唯一值冲突会保留此前成功的所有者修改，群组和账号维持原样。指定非 DB 来源删除时角色先删除，即使接口随后返回 -1。两端的实际行和返回均符合该行为。
- 初始 MySQL 造数使用 `CONVERT`，与原库列比较时触发 1267。改用带字符集的十六进制字面量，原安装表的排序规则保持不变。

原版 C 产物 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`。每次重新造数都会产生独立 ID、时间和随机字段，下表为本轮协议与即时检查的合并摘要。

| 模式 | SQLite | MySQL 8.4.13 |
| --- | --- | --- |
| 默认 66 次 | `23ed5ed4b72797c56e1ca548f72ba77b6382fe0a0f18d42fb4d21b0235d315c8` | `ab31099af8e7a187caec3cda4735e12b13402adc7ed2b6605688d90be0944a4d` |
| 完整 98 次 | `36e91d2752ab3bc5915262fb926a98ed8dc2759d41d9080b9ce9729c843d067f` | `a6f89f247d936aa7de429a76ab11ace52f03afd7eb390c2d0d96f0c41c9d423d` |

两种模式双端两份 C 均一致。单测 21 加 4 项通过。上述记录的 `candidate_checked` 均为假。Rust 任务传入候选工厂后，将另核对第三条执行链。

## 首审修复

首审实测将 `replay.CServer` 本身误传给 `candidate` 时，夹具把第三条链的同一 C 产物也当成合格的候选。修复后按执行链与重启步骤判定预期角色。即使传入的是原版构造函数，第三条链的前两次启动也必须运行与 C 摘要不同的产物，随后两次接管则必须运行原版。Rust 仓库的调用入口还独立核对当次构建的确切 SHA-256。

两端实际运行 `cc.run(replay, backend, candidate=replay.CServer)` 都报告服务端身份不符，新增单测覆盖直接传入和包装原版工厂。22 加 4 项单测通过。复跑完整 98 步双 C 自比与重启接管，SQLite 合并摘要为 `b5cf686144c3ffc6275a9ef34d16a85c43683185a65cdbc0840427868b9dbda2`，MySQL 为 `a7d905e85d9f2ce1d9dc15ddd06c1ecf9f6672bf31e7b63930be7ce926e63772`。
