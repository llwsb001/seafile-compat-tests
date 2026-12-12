# 阶段 4 · 冻结普通库多文件导入和覆盖的双库回放

## 范围与依赖

为第 21、22 项扩展隔离 C 对照，复用普通库首文件、目录和事件夹具，保留冻结样本。`seafile_post_multi_files` 走原始帧，`seafile_put_file` 同时保留原版字符串及客户端实际解码。Go 增加的约束不作为预期。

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
import file_import_fixture
print(replay.canonical(file_import_fixture.run(replay, sys.argv[1])))
PY
done
```

核对空文件、多个源、替换、重名、重复内容、旧 head 及失败与重试。分别对照原文、可用的 Python 解码、父链和所有对象、临时文件、事件、统计和行，检查重启及原版续写。

记录两端的程序身份、输入及结果摘要、调用数和未验证项。原版自比与候选接管分别记录，未完成的项标为待确认。
