# 阶段 4 · 验证资料库编辑及所有者转移后的权限与接管

## 范围与依赖

为第 6、9 项新增双库 C 对照入口，复用回收站、分享和首文件的真实造数。参考 v6 `shared-library-move` 和 `tests/check_sqlite_rpc_surface.py` 的适用请求，分别核对原版真实响应、Python 解码、分享和虚拟库的清理、名称与描述提交。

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
import library_metadata_fixture
print(replay.canonical(library_metadata_fixture.run(replay, sys.argv[1])))
PY
done
```

比较正常、重复、缺失、大小写和错误参数。查库名和描述、作者继承、提交原文和父链、摘要、统计、事件及所有者相关表。核对转移前后权限、关联虚拟库的清理、重启和 C 接管后继续写入。

记录两端的程序身份、输入及结果摘要、调用数和未验证项。原版自比与候选接管分别记录，未完成的项标为待确认。
