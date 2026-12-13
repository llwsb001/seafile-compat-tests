# 阶段 5 · 回放跨 v0 和 v1 复制与移动

## 范围与依赖

保持冻结样本不变，在隔离副本上用原版造数和独立断言。核对锁定 C 的 `common/rpc-service.c:3099,3176`、`server/repo-op.c:2163–2440,2532–2779,2943–3150,3253–3446,3485–3680` 及 `common/fs-mgr.c:1358–1506`。同库和同存储处理、跨格式复制及移动分别验收，逻辑文件的内容和物理对象的版本分别核对。

依赖同轮 v0 写入任务提供的原版造数和对象断言。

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
import v0_transfer_fixture
r = v0_transfer_fixture.run(replay, sys.argv[1])
print(sys.argv[1], r["calls"], replay.digest(r))
PY
done
```

SQLite 和 MySQL 各用同一停写快照恢复两份独立原版自比。候选回放须在自比通过后另启第三份。

在各端通过原版写入 v0 和 v1 的独立样本，验证 v0 到 v1、v1 到 v0、v0 到 v0。覆盖目录树、中文、空文件、跨块、同库移动、同步与后台、取消、重名、配额、解密和原版交接。观察文件对象版本、块重用与重写、目录项、统计及源删除时序。

记录每端的原版自比结果、输入、进程身份、产物与报告摘要、失败和未验证项。原版有意不支持的组合按原版错误与副作用验收。构造测试不代替真实进程。
