# 阶段 5 · 验证虚拟库创建、路径复用与基准提交

## 范围与依赖

为 `create_virtual_repo` 和 `set_base_commit` 增加独立双库回放。取 v6 `virtual` 的实际请求并补充设置基准提交、失败及重启。保留冻结样本，使用 C 创建具有嵌套目录和文件的普通库作为来源。

原版服务、SQL 与 Python 客户端锁定提交 `6b13248efe65bf743883998050197dd80839843b`。将 `RUST` 指向 Rust 主工作树。由其中的 `ci/baseline` 生成隔离副本，回放入口支持 `run(replay, backend, candidate=None, *, sql_dir=None)`。SQLite、MySQL 分别对照，两份同端 C 通过后才测试候选。所有写入仅在专用副本执行，交接时先停服并导出，禁止 C 与 Rust 同时写入同一数据。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
for backend in sqlite mysql
do
    PYTHONPATH="$PWD/tests:$RUST" uv run --offline --no-cache python -B - "$backend" <<'PY' || exit 1
import sys
from ci.baseline import replay
import virtual_create_fixture
print(replay.canonical(virtual_create_fixture.run(replay, sys.argv[1])))
PY
done
```

在同端两份 C 自比后允许第三份候选。分别核验参数、原始响应、原客户端解码、提交与来源 FS、嵌套路径、所有者、重复创建、统计、事件、基准提交更新和失败副作用。先停服导出，再重启和交还 C 继续修改，记录真实进程、行、对象和未验边界。

记录两端的程序身份、输入及结果摘要、调用数和未验证项。原版自比与候选接管分别记录，未完成的项标为待确认。
