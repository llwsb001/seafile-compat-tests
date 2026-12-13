# 阶段 5 · 回放加密库的密钥生成、密码校验与进程缓存

## 范围与依赖

保持冻结样本不变，使用原版造数和两份原版自比建立断言。核对锁定 C 的 `common/seafile-crypt.c`、`common/password-hash.c`、`server/passwd-mgr.c`、`common/rpc-service.c:699–735,2457–2558`。接入 `generate_magic_and_random_key`、`seafile_check_passwd`、`seafile_set_passwd`、`seafile_unset_passwd`、`seafile_is_passwd_set` 和 `seafile_get_decrypt_key`。与加密建库及改密共用版本、校验和封装逻辑。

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
import library_keys_fixture
print(replay.canonical(library_keys_fixture.run(replay, sys.argv[1])))
PY
done
```

SQLite 和 MySQL 分别在本端用相同输入还原两份独立原版自比，候选参与时须在原版自比通过后另启第三份进行对照。用冻结加密样本和 C 造数覆盖原版支持的 v1 至 v4、错误输入、未加密库、不同用户和库之间的隔离、设置与取消、过期边界、重启、原版接管。随机字段须验证长度、格式和原版可用性。分别核对调用原文、类型、缓存状态及持久化副作用。

记录可复核的进程身份、输入与报告摘要、实际步骤、错误和未验证项。按端分列原版自比、Rust 候选及原版接管。构造测试与未执行场景均不作为双端实测通过。
