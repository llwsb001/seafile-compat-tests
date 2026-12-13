# 阶段 5 · 回放写入加密库文件并验证原版续写

## 范围与依赖

保持冻结样本不变，使用原版造数和两份原版自比建立断言。核对锁定 C 的 `server/repo-op.c:631–751,1089–1208,4355–4477`、`common/fs-mgr.c:552–774`、`common/seafile-crypt.c` 和 `server/passwd-mgr.c`。接通单文件新增、批量导入与覆盖写的缓存取用、分块、文件对象、提交及事件。沿用既有提交发布及 GC 代次检查。只改库格式 v1 的写入，本任务的加密版本与库格式分别记录。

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
import encrypted_files_fixture
r = encrypted_files_fixture.run(replay, sys.argv[1])
print(sys.argv[1], r["calls"], replay.digest(r))
PY
done
```

SQLite 和 MySQL 各用同一停写快照恢复两份独立原版自比。候选回放须在自比通过后另启第三份。

按原版可用的加密版本和校验方式覆盖未解锁、错误用户、取消、重启、解锁后写入和再写入。包括空文件、填充临界长度、多块、重名与失败副作用。用同一份原版输入比对块字节、ID、分块顺序、文件明文长度、目录、提交、统计和事件。停掉候选，交原版读取、核对明文并继续写入，再次启动验证。

记录每端的进程身份、输入与报告摘要、步骤、失败和未验证项。原版自比、Rust 候选和原版接管分别记录，构造测试不计入实测。
