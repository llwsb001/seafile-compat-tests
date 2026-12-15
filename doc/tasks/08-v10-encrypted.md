# 阶段 8 · 发行包加密库与原版接管

## 范围和依赖

对照 [v10 组合验收](../../fixtures/v10/README.md) 和 [加密流程](../../tests/check_sqlite_v10.py)，保留冻结输入。在 SQLite、MySQL 8.4 分别还原同一后端的停写快照，先跑两份独立原版 C 自比，再跑一份安装后的 Rust 发行包。每份都要重启同版核心，再停服运行锁定 C 的只读 fsck，最后让原版 C 接管同一份最新数据并续写。仅在无外网、无宿主挂载的临时实例使用回环、合成账号和文件。

原版 C、SQL 和 Python 客户端锁定到 `6b13248efe65bf743883998050197dd80839843b`，Seahub 锁定到 `62ab79b210c45c77c32f3fc0d7eeaf68c710f5ab`，桌面客户端锁定到 `5826a1330038420204ddde57973f575cff9184ea`。按[双机同步任务](06-two-client-fixture.md)准备同步消费者镜像。Rust 主工作树 `SERVER_REPO` 提供启动器和安装工具，`CANDIDATE` 是 `5d2237c201934bb576ff06ed1a2b51fa31cb69a3` 的 Linux 发行包目录，归档 SHA-256 为 `279cb259f79179397a533cebe3b4706e1d899e8628018970d05693654b2533ed`。

## 验证命令与通过条件

```sh
unset ENABLE_NOTIFICATION_SERVER INNER_NOTIFICATION_SERVER_URL JWT_PRIVATE_KEY PYTHONPATH
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -I tests/v10_encrypted_fixture.py --server-repo "$SERVER_REPO" --candidate "$CANDIDATE"
```

- 使用真实 Seahub 接受客户端生成的加密格式 2 建库材料，核对新库、重复建库、库主与普通用户权限、拒绝时的分支和对象。
- 用锁定桌面客户端以原口令克隆并写入多块文件。通过 Seahub 改密，检查新口令重新克隆及读取已有和新增文件。按 v10 的原版流程执行，不要求 Go 专有的旧客户端改密后继续写入。
- 迁移口令摘要至 PBKDF2-SHA256，核对原始密文块、文件 ID、父链、旧同步记录撤销和统计。格式 1 的已确认保护例外不在本次操作范围。
- 重启、原版检查和接管后逐项核实实际进程、数据库、提交、文件内容和权限，最终由 C 解锁、续写、读回。比较两份原版与候选结果时保留可核对的动态值关系，报告不得含口令、令牌或原始密钥。分后端列出结果和待确认项，本专项不单独判定阶段通过。
