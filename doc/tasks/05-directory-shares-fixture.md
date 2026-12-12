# 阶段 5 · 冻结用户与群组目录分享的双库对照

## 范围与依赖

为第 63–65、72–74 项创建独立双库回放，保留 v6 `directory-shares` 样本。复用原版造数、用户与组数据、隔离副本和原客户端适配，覆盖实际创建及复用虚拟库、权限修改和撤销。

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
import directory_shares_fixture
print(replay.canonical(directory_shares_fixture.run(replay, sys.argv[1])))
PY
done
```

同端两份 C 自比后允许第三份候选，验证原始响应、解码、各类拒绝、重复授权、用户与组交叉、查询与实际权限、嵌套、失败副作用、数据库行、元数据和对象，先停服导出再重启与交还 C 续写。单列未验证项。

记录两端的程序身份、输入及结果摘要、调用数和未验证项。原版自比与候选接管分别记录，未完成的项标为待确认。
