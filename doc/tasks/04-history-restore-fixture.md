# 阶段 4 · 验证库、文件及目录历史恢复的双库行为

## 范围与依赖

冻结第 18、47、48 项的历史请求与副作用。用同一基线 C 造出有内容和空目录的多个历史版本，按实际 C 请求顺序及错误映射回放。覆盖旧根与当前根、文件和目录路径、冲突及缺失，分别验证重启、原版接管和继续写入。 复用 v8 `repo-revert` 的 `owner-rollback` 和 `file-restore` 的 `ordinary`、`recreate_parents`、`readonly`、`no_grant`。虚拟库在阶段 5 联合验证。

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
import history_restore_fixture
print(replay.canonical(history_restore_fixture.run(replay, sys.argv[1])))
PY
done
```

核对每次历史恢复新增或保留的所有对象、完整父链、重名选择、事件、容量、文件数、旧数据可读性和权限。独立验证响应原文和原版 Python 可用的解码结果。

记录两端的程序身份、输入及结果摘要、调用数和未验证项。原版自比与候选接管分别记录，未完成的项标为待确认。
