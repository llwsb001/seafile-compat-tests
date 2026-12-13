# 阶段 5 · 回放跨越加密边界复制和移动文件

## 范围与依赖

保持冻结样本不变，使用原版造数和两份原版自比建立断言。追踪锁定 C 的 `common/rpc-service.c:3099,3176` 实际调用的多文件入口和 `server/repo-op.c:2163–2700,2943–3150,3253–3421,3485–3680`。覆盖明文到加密库、加密库到明文、两不同加密库之间的复制与移动，保留原版加解密、文件对象重写、目录递归、异步任务、错误和剩余对象语义。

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
import encrypted_transfer_fixture
r = encrypted_transfer_fixture.run(replay, sys.argv[1])
print(sys.argv[1], r["calls"], replay.digest(r))
PY
done
```

SQLite 和 MySQL 各用同一停写快照恢复两份独立原版自比。候选回放须在自比通过后另启第三份。

用原版冻结 v5 数据和原版造数逐个覆盖加密版本、未解锁和用户隔离、同步与后台、空文件、多块和目录、拒绝与取消。检查来源和目标按逻辑库 ID、调用用户取用缓存的先后顺序，逐条核对原始回包和解码、按块重新寻址、明文大小、分支父链、统计、源删除和事件。区分全零块引用、实际零长度块与普通缺块，核对不同存储与同来源的兄弟虚拟库。原版接管并解密实际落盘数据、续写和回读。

记录每端的进程身份、输入与报告摘要、步骤、失败和未验证项。原版自比、Rust 候选和原版接管分别记录，构造测试不计入实测。
