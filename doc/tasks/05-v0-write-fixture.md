# 阶段 5 · 回放按 v0 格式写入文件与目录并交给原版续写

## 范围与依赖

保持冻结样本不变，在隔离副本上用原版造数和独立断言。核对锁定 C 的 `common/fs-mgr.c:343–355,438–479,773–845,1358–1453,1478–1506` 和 `common/commit-mgr.c`。沿用阶段 1 空库引导和现有 CDC 分块器，核实 v0 目录、文件、块的磁盘格式、对象 ID 及缺少 version 的提交。

阶段 1 的空提交引导只用于创建隔离样本，不转换存量数据。先确认同后端原版的实际行为，再判定候选差异。

原版服务、建库 SQL和原版 Python 客户端固定为 `6b13248efe65bf743883998050197dd80839843b`。将 `RUST` 指向 seafile-server-rs 主工作树，用原版隔离环境和本仓库 Rust 启停适配。仅在隔离副本中写入，停服导出后再交接，禁止两个核心同时写同一份数据。报告不得暴露密码、明文密钥、随机密钥、校验器或令牌。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
for backend in sqlite mysql
do
    PYTHONPATH="$PWD/tests:$RUST" uv run --offline --no-cache python -B - "$backend" <<'PY' || exit 1
import sys
from ci.baseline import replay
import v0_write_fixture
r = v0_write_fixture.run(replay, sys.argv[1])
print(sys.argv[1], r["calls"], replay.digest(r))
PY
done
```

SQLite 和 MySQL 各用同一停写快照恢复两份独立原版自比。候选回放须在自比通过后另启第三份。

对照空文件与目录、中文多层路径、多个 CDC 块的普通与加密文件、覆盖与批量写入、重命名和删除。区分目录项模式的小端寻址和落盘字节，核对块序、对象树、分支、统计、事件和历史回读。C 在候选发布后能读取、继续写入和解密，并在重启后复读。

记录每端的原版自比结果、输入、进程身份、产物与报告摘要、失败和未验证项。原版有意不支持的组合按原版错误与副作用验收。构造测试不代替真实进程。
