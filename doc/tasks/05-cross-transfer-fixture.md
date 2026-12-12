# 阶段 5 · 回放跨库复制移动及进度和取消

## 范围与依赖

用原版造数和两份独立 C 自比确定断言，保持冻结样本不变。按锁定 C 的 `server/repo-op.c:2301–2779,3080–3115,3231–3446,3640–3689`、`server/copy-mgr.c`、`common/rpc-service.c:3041–3205`，接入不同库间的同步和后台复制移动，以及 `get_copy_task`、`cancel_copy_task`。核对递归复制、块和 FS、配额、数量与大小限制、提交顺序、原库删除、进度和结束后取回行为。与同库任务共用原 RPC 入口和目录发布，保留加密与旧版数据的后续专项验收。

原版服务、建库 SQL 和 Python 客户端均固定到 `6b13248efe65bf743883998050197dd80839843b`。将 `RUST` 指向 seafile-server-rs 主工作树，复用其中的原版隔离环境和本仓库的 Rust 启停适配。所有写入仅在隔离副本中执行。每次交接先停服并导出一致快照，原版与 Rust 禁止同时写入同一份数据。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
for backend in sqlite mysql
do
    PYTHONPATH="$PWD/tests:$RUST" uv run --offline --no-cache python -B - "$backend" <<'PY' || exit 1
import sys
from ci.baseline import replay
import cross_transfer_fixture
print(replay.canonical(cross_transfer_fixture.run(replay, sys.argv[1])))
PY
done
```

SQLite 和 MySQL 分别以本端原版为准。每端先从相同输入还原两份原版独立自比，再用第三份执行候选、重启及原版续写。原版自比和候选结果分列。在隔离库中覆盖跨库成功、错误、只复制与移动、同名处理、目录和多文件、跟踪与不跟踪进度、任务取消及取回。对比响应、持久化、源与目标各自的提交和统计、事件、重启和原版接管。不得把未捕获的取消时序计作通过。

记录测试进程身份、输入和输出摘要、实际执行步数、失败与未验证项。单测不能替代双端原版运行结果。
