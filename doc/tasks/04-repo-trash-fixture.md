# 阶段 4 · 冻结删库、回收站清理和原版恢复续写

## 范围与依赖

为第 3、137、138、140、141 项准备两个数据库后端共用的隔离回放入口。使用 `fixtures/v8` 的 `repo-trash`、`repo-prune`、`repo-restore`，复用同端 v2 快照、原始响应、客户端解码、分支提交和停服导出校验。保留冻结文件原貌，按原版 SQL 分别准备触发器和行。

原版服务、SQL 与 Python 客户端锁定提交 `6b13248efe65bf743883998050197dd80839843b`。将 `RUST` 指向 Rust 主工作树。由其中的 `ci/baseline` 生成隔离副本，回放入口支持 `run(replay, backend, candidate=None, *, sql_dir=None)`。 SQLite、MySQL 分别对照，两份同端 C 通过后才测试候选。所有写入仅在专用副本执行，交接时先停服并导出，禁止 C 与 Rust 同时写入同一数据。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
for backend in sqlite mysql
do
    PYTHONPATH="$PWD/tests:$RUST" uv run --offline --no-cache python -B - "$backend" <<'PY' || exit 1
import sys
from ci.baseline import replay
import repo_trash_fixture
print(replay.canonical(repo_trash_fixture.run(replay,sys.argv[1])))
PY
done
```

每端两份 C 自比，支持可选第三份候选，重启后由 C 回读和续写。在提交、对象、垃圾标记、令牌、授权表与回收站表核实成功、失败及重试行为。明确未执行的异步与 HTTP 场景。

记录两端的程序身份、输入及结果摘要、调用数和未验证项。原版自比与候选接管分别记录，未完成的项标为待确认。
