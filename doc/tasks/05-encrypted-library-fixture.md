# 阶段 5 · 回放加密建库、改密及密码哈希升级

## 范围与依赖

保持冻结样本不变，使用原版造数和两份原版自比建立断言。核对锁定 C 的 `server/repo-mgr.c:3813–4090` 和 `common/rpc-service.c:1002–1307,3286–3345`。接入带密码的 `seafile_create_repo`、`seafile_create_enc_repo`、`seafile_change_repo_passwd`、`seafile_upgrade_repo_pwd_hash_algorithm`，复用并行任务的加密库密钥与进程缓存。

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
import encrypted_library_fixture
print(replay.canonical(encrypted_library_fixture.run(replay, sys.argv[1])))
PY
done
```

SQLite 和 MySQL 分别在本端用相同输入还原两份独立原版自比，候选参与时须在原版自比通过后另启第三份进行对照。覆盖原版支持的版本、默认值、显式参数、密码哈希方式、拒绝路径与失败副作用。核对实际提交内容和父链、分支、库属性、所有者、统计、事件、相关令牌和缓存，验证原版接管后旧数据可读并能继续写入。独立随机字段须验证格式及原版可用性。

记录可复核的进程身份、输入与报告摘要、实际步骤、错误和未验证项。按端分列原版自比、Rust 候选及原版接管。构造测试与未执行场景均不作为双端实测通过。
