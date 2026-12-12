# 阶段 4 · 对照默认资料库模板的创建与重启

## 范围与依赖

从同一锁定 C 与数据库的隔离起点启动两份 C 和一份候选，对照 SystemInfo 默认库不存在、已存在、悬空引用以及嵌套 library-template 的启动行为。模板数据只在副本放置，保留冻结样本。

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
import library_template_fixture
print(replay.canonical(library_template_fixture.run(replay, sys.argv[1])))
PY
done
```

核对模板库名、说明、所有者、原文件和空目录、提交原文、统计、主键和默认库映射。核对原版接管后无重复库且可继续读写。

记录两端的程序身份、输入及结果摘要、调用数和未验证项。原版自比与候选接管分别记录，未完成的项标为待确认。
