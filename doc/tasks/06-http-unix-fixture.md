# 阶段 6 · 补充内置 HTTP 的 Unix socket 启动配置

## 范围与依赖

为 HTTP 协议协商的独立审查补充固定的 `http-unix` 启动组合，地址为 `unix:/tmp/seaf/http.sock`，保留原始 `seafile.sock`、禁用外部文件服务、不开启其他场景。仅使用隔离容器内部的固定路径。

从主工作树旁的 Rust 仓库取得隔离服务运行器、镜像和建表 SQL。对应的端到端测试入口为 Rust 仓库 `uv run --offline --no-cache --script ci/baseline/check_http_protocol.py`，实测在配套任务中记录。

原版 C、Python 客户端和安装 SQL 锁定到 `6b13248efe65bf743883998050197dd80839843b`。v7 历史清单使用较早的 `fa46d4c43a9a23ff2f70acf92c14e6cb28955664`。只复用冻结的场景和输入，当前运行结果由锁定版本裁决，保留旧样本。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
```

只允许枚举配置，不接受任意套接字路径。验证配置内容、环境、错误参数、与其他场景互斥，复测已有启动适配器。SQLite 和 MySQL 各两份 C 自比及 Rust 对照由配套实现执行，记录 Unix 监听归属、TCP 未监听及真实响应。

SQLite 与 MySQL 分别验证。每端从停写输入还原独立副本，先核实两份原版自比。后续用同一批场景对照 Rust 进程。核实服务和客户端身份、实际进程与数据库归属。写入、恢复和清理只能在隔离副本进行，停服后再交接，不能让两个服务端核心同时写一份数据。

报告保留每端输入、产物、步骤和结果的摘要，不写实际令牌、密码、密钥或校验器。将失败、差异、缺项和未验证范围单列，不能凭本项判定阶段 6 通过。
