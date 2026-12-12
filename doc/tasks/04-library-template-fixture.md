# 阶段 4 · 对照默认资料库模板的创建与重启

## 范围与依赖

[回放入口](../../tests/library_template_fixture.py)使用 `tests`、`fixtures/v2` 及 [Rust 启动适配器](../../environments/rust/read_server.py)。将 `RUST` 指向 [Rust 仓库提交 f14d2f1](https://github.com/llwsb001/seafile-server-rs/tree/f14d2f1ddbec19fd8e58e75dd3ce7d75e3e444c6/ci/baseline) 或包含该提交的工作树。这个版本的 `CServer` 支持布尔参数 `create_tables` 和固定摘要校验的 `template_tar`。

原版服务、SQL 与 Python 客户端锁定提交 `6b13248efe65bf743883998050197dd80839843b`。SQLite 从 v2 `granted` 的五个数据库复制，MySQL 8.4 用该提交的安装脚本建表，再导入相同的合成业务行。可用 `sql_dir` 指定已导出的 MySQL 脚本目录，默认从 Rust 主工作树的原版检出按提交读取。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
for backend in sqlite mysql
do
    PYTHONPATH="$PWD/tests:$RUST" uv run --offline --no-cache python -B - "$backend" <<'PY' || exit 1
import sys
from ci.baseline import replay
import library_template_fixture
print(replay.canonical(library_template_fixture.run(replay, sys.argv[1])))
PY
done
```

`run(replay, backend, candidate=None, *, sql_dir=None)` 先从同一端的停服快照启动两份 C。六组自比均通过后，才在第三份副本上调用 `candidate(root, db, *, create_tables=False, template_tar=None)`。每组每份副本有四个独立服务进程。先停服并导出，再向后一个进程提供该份数据。MySQL 每份副本使用独立实例，组间还原快照。所有写入只在隔离副本执行。

| 场景 | 启动 | 重启 | C 接管 | C 重启 | 预期行为 |
| --- | ---: | ---: | ---: | ---: | --- |
| `valid` | 6 | 6 | 9 | 7 | 原默认库有效，即使存在模板也不导入 |
| `missing` | 18 | 12 | 15 | 13 | 无默认映射，新建并递归导入一次 |
| `dangling` | 6 | 6 | 9 | 7 | 删除悬空映射并指向新库，没有模板目录 |
| `reject-mapping` | 18 | 18 | 15 | 13 | 首次拒写映射，仍导入全部内容。解除拒写后另建库并保留前一个库 |
| `create-tables` | 6 | 6 | 9 | 7 | 缺表且允许建表，创建 `SystemInfo` 并设默认库 |
| `no-table` | 6 | 6 | 10 | 8 | 缺表且禁止建表，查询映射为空，每次启动各新增一库 |
| 每份合计 | 60 | 54 | 67 | 55 | 共 236 次调用 |

有候选时前两阶段的 114 次调用由候选处理。后两阶段的 122 次调用由 C 处理，含每组一次 `seafile_post_empty_file`。原版先回读，再向根目录写入 `handoff.txt`，核对事件、父链、统计并重启查文件。缺表且禁止建表时，C 仍接续前一个进程创建的库，另行验证启动时产生的新库。所有已成功发布的默认映射在重启时都必须复用，失败留下的库、对象和主键都要保留。

## 取证与原版行为

- [模板归档](../../tests/library_template_data.py)使用固定 USTAR 字节。每个带模板的实例在启动前都接收同一归档。[容器探针](../../tests/library_template_probe.py)按未排序的目录迭代顺序读取九个路径的原始字节及内容摘要。先确认两个非法 UTF-8 名称和非法目录下的文件确实存在，再验证未生成对应事件或对象。macOS 无法接收这些非法文件名，直接导出曾报 `operation not permitted`。探针在最后一次读取模板清单后只将合成输入目录移到容器的 `/tmp/verified-template`，停服导出的业务数据不含该输入。
- 新库名称为 `My Library Template`，描述为 `Template for creating 'My Library' for users`。所有者行和原始提交使用 `System`，RPC 和 `RepoInfo.last_modifier` 返回 `system`。初始提交无父、全零根、无更新事件。实际遍历得到三目录、三文件，包括空目录和空文件。目录名 `Cafe\u0301` 及文件名 `re\u0301sume\u0301.txt` 保留分解形式。有效路径各产生一份提交和一条 `repo-update`，导入后共 33 字节、两个块。
- [对象模型](../../tests/library_template_objects.py)仅借用窗口内的时间，独立复算每步目录、提交、文件与块，逐字检查原始内容及全部父链。核对未触及的 v2 存储，校验所有业务表、主键、模式和 MySQL 自增值。[RPC 对照](../../tests/library_template_rpc.py)核对实际程序、socket 对端、原始请求、响应字节和 Python 解码，检查每条事件的内容与时间并确认队列排空。动态 UUID、关联 ID 和秒值经过检查后才作归一化。
- 在有表的初始状态保留一条无关的 `SystemInfo` 记录。拒写组使用仅存在于第一阶段的临时触发器，停服后撤销并复核其余数据。允许建表组只在独立 MySQL 沙箱内临时给两库授予 `CREATE`，每阶段退出时撤销并核对原权限。对照原版启动代码的 DDL，MySQL 自动建表时的主键为 `BIGINT`，安装脚本中的主键为 `INT`。

## 双端 C 自比结果

运行版提交 `618a60645a841b066649f48db4ca6a1ace4d7c71`。原版镜像 SHA-256 为 `d0a09ed3854996b258327ad1a6f1a380a4e1a6bc898f4d80f30059637cd06576`。服务 `/opt/c/bin/seaf-server` 的 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，客户端 `/opt/c-src/python/seafile/rpcclient.py` 的 SHA-256 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。v2 存储初始摘要为 `a8fbc57ee12bf52b0526826407b6f335e3adf3f88916c2074553f9bbefa0ca37`，模板归档 SHA-256 为 `77732be1e43722085246abeded4cea804be8db86a59e958507c3d2f4e7cdf594`。

输入和步骤摘要按下列方式取自每端报告。完整输出取该端单行 JSON 含尾换行的 SHA-256，包含动态容器身份和本次生成的库 ID。

```python
profiles = report["profiles"]
inputs = replay.digest({name: p["instances"][0]["input_sha256"] for name, p in profiles.items()})
cases = replay.digest({name: p["cases"] for name, p in profiles.items()})
```

| 后端 | 两份 C 自比 | 输入摘要 | 步骤摘要 | 完整输出摘要 |
| --- | --- | --- | --- | --- |
| SQLite | 各 236 次通过 | `1dea8ed5c8a66c9786ef770d52046faca16b4332ef38b7b3fd4f6bd4da9d2145` | `02e2460b59b42f84e2402309471ca6f629c1f2b94a89b2b0c11c537c9e7adc3a` | `78bccc9a5021b4dcb0dffb808b7938af3dbed9eaef9981c3f1ec28f9010a7308` |
| MySQL 8.4.13 | 各 236 次通过 | `3ebe7f070268e7bc9a39b9259139510d073deaba963505a60485a47a5b1f92d0` | `02e2460b59b42f84e2402309471ca6f629c1f2b94a89b2b0c11c537c9e7adc3a` | `dc7a0bd51b840ab582dfc47336392da263ffc831a822b215dedb68aeb6dd301f` |

加入无关记录的保留检查前后各执行一轮双端自比，步骤摘要一致。另在 SQLite 真实副本中将原版服务作为候选传入，程序身份核对按预期拒绝。Python 3.15.2 下，`tests` 的 203 项单测和 `environments/rust` 的 9 项单测均通过。[专项负对照](../../tests/test_library_template_fixture.py)覆盖名称被规范化、模板遍历顺序变化、事件不符、提交散列未变但父链或元数据出错、块损坏、统计超时和权限回收。

**待确认**　本记录只计入 C 自比。真实 Rust 运行与切回 C 的结果由 Rust 仓库单独记录。未验证并发修改模板输入、损坏的已有默认库、超大多块模板文件及符号链接。
