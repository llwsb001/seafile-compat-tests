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

## 回放内容

[同端回放](../../tests/library_keys_fixture.py)与[镜像内探针](../../tests/library_keys_probe.py)固定在 `a78479901b3bb6698e7b75d4e6f949e3450da6ae`。

- 冻结 v5 的请求、预期响应、密文归档和 v2 的 ccnet 副本均校验摘要。SQLite 直接使用隔离副本，MySQL 先执行锁定提交的建库脚本，再导入合成业务行。每端用 18 次原版调用生成、创建和解锁 v2、v3、v4 三个新库，停服后分别还原两份相同输入。
- 每份副本按顺序运行下表四个进程，停服导出后再交接。进程核对镜像、网络、配置、可执行文件路径与摘要、服务名、socket 对端 PID 及客户端摘要。原版 Python 客户端每步发起一次真实调用，检查实际参数、原始响应的紧凑 JSON、字段顺序、返回类型与 Python 解码。
- 冻结样本覆盖 v1 至 v4 的常规校验、v2 PBKDF2、v4 Argon2id、空参数、未加密库、不存在的库、用户大小写、多个用户与库的隔离、错误密码后保留原缓存、重复撤销和重启清空。每份副本读取密文并实际解密 10 次，逐次核对冻结的派生结果与明文摘要。
- 同一版本、库和密码各生成两次，校验回显、长度、小写十六进制、封装可解密性、解封后长度与随机值不重复，v3、v4 另查盐不重复。按 `common/seafile-crypt.c`，v1 的校验值只定义了前 16 字节，检查整串格式与有效前缀，丢弃余下部分。`server/repo-mgr.c:3829–3834` 不接受新建 v1 加密库，v1 的解锁和密文读取使用存量样本。
- 新库在每次解锁后均独立派生并逐字核对密钥和 IV，每份副本共 12 次。v2 至 v4 的第二次生成结果交由 C 实际建库。交接只将必要的封装字段短暂写入隔离副本的私有临时目录，文件权限为 `0600`。密码与明文密钥不进入交接文件。报告中的调用摘要以符号参数计算，动态返回值核实后才取形状摘要，配置只输出摘要。

| 阶段 | 每份调用次数 | 验收内容 |
| --- | ---: | --- |
| `steps` | 87 | 冻结 65 步、生成 10 步、新库解锁 12 步 |
| `after_restart` | 17 | 冻结 5 步，另验证三个新库都要重新解锁 |
| `after_c_handoff` | 15 | 原版接管，用同一份副本刚生成的封装字段建立三个库，检查冷缓存、校验和解锁 |
| `verify` | 12 | 再次启动原版，从磁盘打开接管时新增的三个库并解锁 |

每份副本在前两次停服后核对全部业务行和主键、其余表及模式、MySQL 自增计数与对象文件，须与造数输入完全相同。接管时仅允许三个新库各新增 `Repo`、`RepoInfo`、`RepoHead`、`Branch`、`RepoOwner` 的记录与各自的初始提交。提交数从 32 增至 35，FS 对象和块分别保持 19、6 个。再次重启后数据库和对象都不变化。

## 双端原版自比实测

原版镜像为 `sha256:d0a09ed3854996b258327ad1a6f1a380a4e1a6bc898f4d80f30059637cd06576`，构建选项为 `--prefix=/opt/c --disable-static --disable-fuse`。原版服务 `/opt/c/bin/seaf-server` 的 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，客户端 `/opt/c-src/python/seafile/rpcclient.py` 的 SHA-256 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。

| 后端 | 两份独立原版自比 | 本次输入 SHA-256 | 完整报告 SHA-256（含末尾换行） |
| --- | --- | --- | --- |
| SQLite | 每份 131 步通过，含原版接管及重启 | `94012bb6d0652a01a80a22c0c674204543f797ee91389151e74450fa740110e2` | `a279d5c2c3821c6ba1323e6f903d6086e898eb786569d8548a2ab54a575b4f99` |
| MySQL 8.4.13 | 每份 131 步通过，含原版接管及重启 | `08d43729b93abdedd67cecb7042aa8561036471d81566447dc609621588865f3` | `a32de1c4537db9662e6befea2fd6e742dce389ab85accdcf986256b1d3a1a747` |

两端独立核对后，每份均有 85 次成功和 46 次预期错误，其中 36 次返回 500，10 次返回 503。造数 18 步的摘要均为 `e38733930821bbdb24abc7440b816cfc01b634d8dbe347de5d29667a8b7c7311`，每份 131 步的 `replay.digest(report["cases"])` 均为 `89173f8c4b7932be919c3bb9363a570fe2d2986d23201dae8263dfff1acda45a`。输入和整份报告包含本轮新建库的对象摘要和实例信息，再次运行时会变化。

Python 3.15.2 下 `tests` 的 285 项和 `environments/rust` 的 10 项测试通过。[8 项专项单测](../../tests/test_library_keys_fixture.py)覆盖冻结输入、v1 有效前缀、动态字段顺序和重复值、密文解密核对、原文与解码、动态对象携带错误或解码失败、接管副作用以及原版自比失败时禁止启动候选。

**本页未验收**　SQLite 和 MySQL 的 Rust 候选、C 接管 Rust 生成结果、真实时钟下的缓存到期均由 Rust 仓库独立运行和记录。本页只计原版自比，重启清空不计为自然到期。
