# 阶段 6 · 构建并对照真实 SeafDAV 双库读写

## 范围与依赖

按版本锁取用 SeafDAV `1d29df54f8479de960500b1518fafae91c647c4b`、seafobj `65b5bd58b3ba95eb3e11aec8b76b5b3c22fe83f4`、Seahub `62ab79b210c45c77c32f3fc0d7eeaf68c710f5ab` 与依赖。沿用 v7/v9 旧流程的消费者操作，以内置核心和原 Python 包重新对照，保持冻结夹具不变。

从主工作树旁的 Rust 仓库取得隔离服务运行器、镜像和建表 SQL。补齐本任务的双 C 自比命令和实测记录后再提交验收。

原版 C、Python 客户端和安装 SQL 锁定到 `6b13248efe65bf743883998050197dd80839843b`。v7 历史清单使用较早的 `fa46d4c43a9a23ff2f70acf92c14e6cb28955664`。只复用冻结的场景和输入，当前运行结果由锁定版本裁决，保留旧样本。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
```

完整记录镜像构建、隔离服务和两份原版自比命令。核验真实进程与数据目录归属，回环请求验证列目录、创建、覆盖、读回、只读拒绝、重启和原版续写。验证库分支、对象、统计和权限，使用临时测试账号，输出仅含必要的非敏感信息。

SQLite 与 MySQL 分别验证。每端从停写输入还原独立副本，先核实两份原版自比。后续用同一批场景对照 Rust 进程。核实服务和客户端身份、实际进程与数据库归属。写入、恢复和清理只能在隔离副本进行，停服后再交接，不能让两个服务端核心同时写一份数据。

报告保留每端输入、产物、步骤和结果的摘要，不写实际令牌、密码、密钥或校验器。将失败、差异、缺项和未验证范围单列，不能凭本项判定阶段 6 通过。

## 实测记录

以下命令在兼容仓库执行。`SERVER_REPO` 指向 Rust 主工作树。先按其基线说明准备 C 镜像，若尚无匹配的 Seahub 镜像，先运行 `uv run --offline --no-cache --script environments/rust/build_seahub.py`。

```sh
DAV_SRC=$(mktemp -d)
bash ci/checkout-pinned-source.sh https://github.com/haiwen/seafdav.git 1d29df54f8479de960500b1518fafae91c647c4b "$DAV_SRC/seafdav"
bash ci/checkout-pinned-source.sh https://github.com/haiwen/seafobj.git 65b5bd58b3ba95eb3e11aec8b76b5b3c22fe83f4 "$DAV_SRC/seafobj"
uv run --offline --no-cache --script environments/rust/build_seafdav.py --source-root "$DAV_SRC"
uv run --offline --no-cache python -B -I tests/seafdav_fixture.py --server-repo "$SERVER_REPO"
uv run --offline --no-cache python -B -I tests/seahub_live_download_fixture.py --server-repo "$SERVER_REPO"
uv run --offline --no-cache python -B -I tests/conflict_nickname_fixture.py --server-repo "$SERVER_REPO"
```

本机使用已有的 Seahub 基础镜像 `sha256:f7696fde5b2c4e520570a7d096bde011912de9ec2ed8a886646784827fcd4d2b`。SeafDAV 镜像为 `sha256:584eaf11608060d1138b6e377b5481cd0505304e892aa5a373b3ff57921785a6`，系统 Python 3.10.12，DAV 依赖锁 SHA-256 为 `b1ffc0bb5db5b593a23c51ece6a29ce59d0142f017ef52b38c34303cc0aa81a9`。C 程序 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，原版客户端文件 SHA-256 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。

两端均从停写快照恢复两份原版副本，自比通过。16 次核心启动使用不同容器。MySQL 造数与两份回放的实例标识互异。含动态标识的自比报告 SHA-256 为 `208e51f79478bba33d4fd2837c5ae24b5f51287ecc85ae1c703ca4a570b5aeb7`。两组单测分别通过 530、16 项。作为回归，两端的原版 Seahub 下载与撤销每份各 26 步，昵称冲突各 22 步。

| 后端 | v2 granted 停写输入 SHA-256 | 每份 27 步 SHA-256 |
| --- | --- | --- |
| SQLite | `5eda96246e2a7d3dd193b8883ab551864f30083e28baa66cc242c11351a55748` | `9e3c0cc679d4f46f9962d231ccbd9642e74a6d36a902ba9e45d8b71f77605632` |
| MySQL | `5fae014ffc8e0ee0d7625c8cc561be282cdd16ceea2e5af6967d3ea3807f577d` | `9e3c0cc679d4f46f9962d231ccbd9642e74a6d36a902ba9e45d8b71f77605632` |

每份依次运行 7、8、8、4 次请求。核对 8 次 PROPFIND（207）、13 次 GET（200）、首次 PUT（201）、两次覆盖（204）及三次只读用户 PUT（403）。完整列出 7 个普通库与 2 个共享子目录。在个人库中新建 `报表.txt`，原客户端先创建空文件再写入内容，核对两次提交及后续覆盖的父链。拒绝只读写入后再次读回。各阶段内容分别为 18、22、24、24 字节。

| 停服时点 | commits | fs | blocks |
| --- | --- | --- | --- |
| 创建后 | 18 | 10 | 1 |
| 重启后覆盖 | 19 | 12 | 2 |
| 交接原版后覆盖 | 20 | 14 | 3 |
| 原版再启动只读 | 20 | 14 | 3 |

逐阶段从输入和时间窗口重建对象及分支，检查停服后的业务行、模式、自增计数、容量和文件数。最后两次停服的数据库和存储摘要一致。各轮启动都核对 Gunicorn 工作进程的 RPC 对端、核心 8082 和 DAV 8080 的实际监听者。回放限于普通库、本地对象存储和临时测试身份。历史发行树的控制器启停、通知联动、双桌面客户端和升级安装仍需独立验收。
