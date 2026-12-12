# 阶段 3 · 身份场景与账号读写对照

## 范围

[迁移方案](https://github.com/llwsb001/seafile-server-rs/blob/main/doc/rust-migration-plan.md) 要求以锁定的上游 C `6b13248efe65bf743883998050197dd80839843b` 为唯一裁决。沿用 [v2 身份场景](../../fixtures/v2/manifest.json) 的请求语义，使用本端锁定 C 新建 6 个合成用户、父部门、子组、无关组和 2 个组织，替换动态 ID 后分别执行。原 v2 快照由另一提交产生，保留原文件，不把其中响应直接当成本端预期。

对 15 项账号 Searpc 补齐查询、分页、角色、停用与恢复、改名、删除及重启。写操作每份副本只执行一次，从原版客户端捕获同一请求的原始响应和解码。仅在本次专用副本创建合成用户。比较确定性列、排序、状态和关联键，分别检查时间与随机字段，报告只输出脱敏结果。验证 C 接管回读和再次写入。

## 依赖与验收

- Rust 侧使用 `ci/baseline/replay.py` 和两套隔离数据库，本仓库复用原客户端探针与独立候选启动器。先以相同快照的两份 C 在 SQLite 和 MySQL 各自自比，再在 Rust 实现就绪后加上候选。核对服务进程、socket 对端、两端数据库、重启及接管结果。
- 用 `uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py' -v` 和 `uv run --offline --no-cache python -B -m unittest discover -s environments/rust -v` 验证。协议不一致、缺方法或缺副作用必须报错。只完成自比时标注候选仍未验证。
