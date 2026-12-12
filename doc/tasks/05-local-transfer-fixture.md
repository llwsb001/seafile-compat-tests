# 阶段 5 · 回放同库与来源库和虚拟库之间的复制移动

## 范围与依赖

用原版造数和两份独立 C 自比确定断言，保持冻结样本不变。对照锁定 C 的 `common/rpc-service.c:3041–3192`、`server/repo-op.c:2943–3230,3447–3689`，接入 `seafile_copy_file` 和 `seafile_move_file`。处理同库、来源与其虚拟库双向路径，保留 JSON 名单、规范化、校验顺序、重名与覆盖规则、目录树更新、提交发布、异步合并和统计。两个独立库的任务由并行工作衔接。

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
import local_transfer_fixture
print(replay.canonical(local_transfer_fixture.run(replay, sys.argv[1])))
PY
done
```

SQLite 和 MySQL 分别以本端原版为准。每端先从相同输入还原两份原版独立自比，再用第三份执行候选、重启及原版续写。原版自比和候选结果分列。覆盖非空文件、空对象、嵌套目录、跨目录移动、批量、重名、失败及原版接管。核对调用原文、类型、提交、对象内容与归属、统计、事件、重启和已有共享关系，按端列出未验边界。

记录测试进程身份、输入和输出摘要、实际执行步数、失败与未验证项。单测不能替代双端原版运行结果。
