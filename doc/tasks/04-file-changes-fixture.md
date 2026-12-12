# 阶段 4 · 冻结删除、批量删除与改名后的双库回读

## 范围与依赖

为第 26、27、30 项新增隔离 C 对照入口。复用普通库首文件、空文件和目录的真实提交链，对照 v6 `file-writes` 的适用请求。保留原有冻结输入，明确阶段 5 移动类 RPC 的未验影响。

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
import file_changes_fixture
print(replay.canonical(file_changes_fixture.run(replay,sys.argv[1])))
PY
done
```

每端两份 C 自比，支持可选第三份候选。区分成功、幂等、重名、缺失、非法路径、多个文件、跨多个父目录与非空目录，查响应原文、原版解码、提交和 FS 原文及父链、分支与统计、事件、失败残留和 C 接管续写。

记录两端的程序身份、输入及结果摘要、调用数和未验证项。原版自比与候选接管分别记录，未完成的项标为待确认。
