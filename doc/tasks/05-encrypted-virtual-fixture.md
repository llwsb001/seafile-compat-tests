# 阶段 5 · 回放创建加密虚拟库与共享子目录

## 范围与依赖

保持冻结样本不变，使用原版造数和两份原版自比建立断言。核对锁定 C 的 `server/virtual-repo.c:66–123,188–313` 及目录分享调用路径。校验来源库状态、版本与密码，按原版顺序处理重复和嵌套路径，创建以虚拟库 ID 派生的校验信息，沿用原存储和封装数据。保留明文库传密码的原版结果。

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
import encrypted_virtual_fixture
r = encrypted_virtual_fixture.run(replay, sys.argv[1])
print(sys.argv[1], r["calls"], replay.digest(r))
PY
done
```

SQLite 和 MySQL 各用同一停写快照恢复两份独立原版自比。候选回放须在自比通过后另启第三份。

用原版生成的加密库与冻结样本验证旧版本拒绝、缺口令、错误口令、正确口令、目录不存在、重复创建、嵌套、目录分享、权限和重启。核对来源分支、VirtualRepo 映射、base_commit、可见范围、根 ID、库属性及进程缓存隔离。原版接管后须能解锁、读取既有内容、续写并回读。

记录每端的进程身份、输入与报告摘要、步骤、失败和未验证项。原版自比、Rust 候选和原版接管分别记录，构造测试不计入实测。
