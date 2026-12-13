# 阶段 6 · 按锁定原版回放 Web 令牌和配置开关

## 范围与依赖

保持 v2、v4、v7 冻结样本不变。用锁定原版重新裁决 v4 请求，扩展隔离 Rust 启动适配，仅允许枚举的 fileserver 组合，不开放任意配置或环境变量注入。

与 Rust 仓库的阶段 6 任务配套，回放入口位于 Rust 仓库的 `ci/baseline/check_web_access.py`。兼容仓库提供测试、枚举配置和真实进程适配。

原版 C 服务、建库 SQL 和 Python 客户端固定到 `6b13248efe65bf743883998050197dd80839843b`。v4 和 v7 的清单引用较早提交 `fa46d4c43a9a23ff2f70acf92c14e6cb28955664`，只复用冻结场景和样本，保留历史预期。与当前基线有差异时记录实测，不替换业务基线。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
# 以下在 Rust 仓库的配套工作树执行
uv run --offline --no-cache --script ci/baseline/check_web_access.py
```

每端还原两份独立 C 副本，验证真实进程、数据库归属、原版 Python 客户端和返回原文、进程重启、有效期、单次和多次使用、有效操作和参数错误。追加内置 HTTP 的普通访问令牌场景，报告只记录令牌别名和不可逆摘要。

SQLite 与 MySQL 分别从同一后端的同一停写输入还原独立副本。先核对两份 C 进程实测，再单独验证 Rust 候选。核实原版客户端、服务端路径、程序摘要、连接归属、配置及数据库身份。比较业务表和对象清单。全程隔离，不共用写入副本。报告不得包含实际令牌、密钥、口令或校验器。

保留每端输入、实测步骤、程序和报告摘要。失败、跳过和未覆盖项单列，不能据此判定阶段 6 整体通过。
