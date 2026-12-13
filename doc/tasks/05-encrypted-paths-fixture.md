# 阶段 5 · 回放在加密库修改目录并恢复历史

## 范围与依赖

保持冻结样本不变，使用原版造数和两份原版自比建立断言。核对锁定 C 的 `common/rpc-service.c:2886–3028,3253,3788–3821,4562` 和 `server/repo-op.c:1771–1990,3723–4230,4944–5280,6228`。按原版处理加密库中新建目录与空文件、逐层建目录、重命名、删除与批量删除、文件、目录和整库历史恢复。

原版服务、建库 SQL 和原版 Python 客户端固定为 `6b13248efe65bf743883998050197dd80839843b`。将 `RUST` 指向 seafile-server-rs 主工作树，用原版隔离环境和本仓库 Rust 启停适配。仅在隔离副本中写入，停服导出后再交接，禁止两个核心同时写同一份数据。报告不得暴露密码、明文密钥、随机密钥、校验器或令牌。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
for backend in sqlite mysql
do
    PYTHONPATH="$PWD/tests:$RUST" uv run --offline --no-cache python -B - "$backend" <<'PY' || exit 1
import sys
from ci.baseline import replay
import encrypted_paths_fixture
r = encrypted_paths_fixture.run(replay, sys.argv[1])
print(sys.argv[1], r["calls"], replay.digest(r))
PY
done
```

SQLite 和 MySQL 各用同一停写快照恢复两份独立原版自比。候选回放须在自比通过后另启第三份。

使用冻结样本和原版造数，分别在未解锁、已解锁、改密及重启后回放。核对目录和块复用、文件明文长度、失败副作用、重命名冲突、提交父链、加密元数据、统计和事件。包括虚拟库或其来源的改动，原版接管后能解锁并读取恢复的数据、继续修改。

记录每端的进程身份、输入与报告摘要、步骤、失败和未验证项。原版自比、Rust 候选和原版接管分别记录，构造测试不计入实测。
