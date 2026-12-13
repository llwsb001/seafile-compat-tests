# 阶段 6 · 对照归档根目录末尾斜线与子项路径

## 范围与依赖

针对 Rust #70 独立复审中发现的差异，扩展已合入的 ZIP 任务回放。覆盖非空根目录末尾多个斜线、单斜线、无斜线、纯斜线和名称内部的多斜线。对原始路径、空子目录、文件内容和下载响应头分别断言，保留冻结 v7 输入。

从主工作树旁的 Rust 仓库取得隔离服务运行器、镜像和建表 SQL。C 启动配置固定到 `0f23f0c801e0b17860756efb6444596bffac42e1`，`RUST_ROOT` 为提供该配置的 Rust 检出路径。

原版 C、Python 客户端和安装 SQL 锁定到 `6b13248efe65bf743883998050197dd80839843b`。v7 历史清单使用较早的 `fa46d4c43a9a23ff2f70acf92c14e6cb28955664`。只复用冻结的场景和输入，当前运行结果由锁定版本裁决，保留旧样本。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
uv run --offline --no-cache python -B tests/zip_tasks_fixture.py --rust-root "$RUST_ROOT"
```

同端独立恢复的两份 C 先自比。核验 ZIP 中名称的原始字节、下载的文件名、统计、清理与案例完整性。保留原有 150 步并分别记录新增步数和最新汇总。

SQLite 与 MySQL 分别验证。每端从停写输入还原独立副本，先核实两份原版自比。后续用同一批场景对照 Rust 进程。核实服务和客户端身份、实际进程与数据库归属。写入、恢复和清理只能在隔离副本进行，停服后再交接，不能让两个服务端核心同时写一份数据。

报告保留每端输入、产物、步骤和结果的摘要，不写实际令牌、密码、密钥或校验器。将失败、差异、缺项和未验证范围单列，不能凭本项判定阶段 6 通过。
