# 阶段 8 · v10 管理、浏览与普通库导入

## 范围和依赖

按[原有 v10 入口](../../tests/check_sqlite_v10.py)重放管理后台、普通用户浏览、库令牌搜索、私有暂存单文件与批量导入、Web 读回及桌面收敛。仅 SQLite 另测保留写锁期间下载。两端各从同一份锁定 C 初始化的停写快照恢复两份 C 和一个候选副本。两份 C 自比一致后才运行候选。

使用 C 和原 Python 客户端 `6b13248efe65bf743883998050197dd80839843b`、Seahub `62ab79b210c45c77c32f3fc0d7eeaf68c710f5ab`、桌面端 `5826a1330038420204ddde57973f575cff9184ea` 及 MySQL 8.4。复用[双机夹具](06-two-client-fixture.md)的隔离环境与真实客户端。候选使用同轮 Linux 发行归档，校验来源和摘要。仅使用断网容器、本机回环、独立临时数据库及合成身份，不导出凭据。

## 验证命令

从兼容仓库根目录执行。`SERVER_REPO` 为 Rust 主工作树，`CANDIDATE` 为含发行归档与清单的目录。

```sh
unset ENABLE_NOTIFICATION_SERVER INNER_NOTIFICATION_SERVER_URL JWT_PRIVATE_KEY PYTHONPATH
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
uv run --offline --no-cache python -B -I tests/v10_admin_fixture.py --server-repo "$SERVER_REPO" --candidate "$CANDIDATE" --backend sqlite
uv run --offline --no-cache python -B -I tests/v10_admin_fixture.py --server-repo "$SERVER_REPO" --candidate "$CANDIDATE" --backend mysql
```

## 通过条件

- 逐端核实实际服务、端口、私有 socket、数据库、原客户端与消费进程。对照真实 Seahub 管理员列表、搜索、统计、改名、转让、状态切换与普通用户拒绝。核对嵌套分享、目录权限、缺失路径、撤权及两种搜索结果。
- 核对锁定客户端克隆和增量收敛、文件内容、提交父链、数据库统计、重启读回。停服后用锁定原版检查普通库并接管同一份最新数据，核对续写和读回。
- 保留冻结样本。Go 独有暂存拒绝、配额替换、队列与安装状态另判。加密库和持续负载由其他专项验证。记录每端结果和未验证项，本项不单独判定阶段通过。
