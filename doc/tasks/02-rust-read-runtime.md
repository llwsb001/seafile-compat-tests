# 阶段 2 · Rust 只读实例验收环境

## 范围和依赖

在独立 Linux 容器中运行当前 Rust 工作树构建的 `seaf-server`，保留原版客户端、参数、服务名与 `seafile.sock`。根据 [versions.lock](../../versions.lock) 锁定 C 镜像的上游提交。使用 Python 3.12+、uv、Docker、该镜像、Linux Rust 产物及测试准备的停写副本。SQLite 网络关闭。MySQL 仅使用临时 MySQL 容器的隔离网络，经回环连接恢复出的专用数据库。不得发布端口、挂载原目录、改变冻结样本或使用生产数据。

## 验收

- 进程命令、可执行文件摘要、PID 文件、真实 socket 对端、原 Python 绑定与客户端调用必须互相印证。拒绝 C 冒充候选、错误的进程、网络和不可用的副本。报告不含数据库凭据或业务响应明文。
- 停服务再导出对象和 SQLite 文件，核对停写前后的存储和数据库。只回收本轮创建的实例。MySQL 的导出和销毁由启动它的测试负责。
- 在兼容仓库根目录运行 `uv run --offline --no-cache python -B -m unittest discover -s environments/rust -v`。真实 Rust 集成从 Rust 仓库的两个后端分别调用适配器，复用原版客户端验证 41 项现有请求与错误，另行扩展方法覆盖。记录每端实际调用数、版本和未验证项。

## 使用与验证记录

[ReadServer](../../environments/rust/read_server.py) 接受停写副本根目录、可执行的 Linux `seaf-server` 和原版客户端镜像 ID。SQLite 需要 `seafile-data/seafile.db`。MySQL 另传 `mysql_id` 和 `mysql_env`，分别来自此次隔离容器和临时配置。两端都从 `seafile-data/storage` 复制对象。上下文内通过 `run(script, payload)` 提交可信探针，先调用 `stop_and_export` 导出到空目录再离开上下文。

[客户端核验](../../environments/rust/read_identity.py)读取 PID，检查 `/proc/<pid>/exe` 的目标与 SHA-256，再核对原客户端路径、服务名、库计数及连接的 `SO_PEERCRED`。把原版 C 二进制复制成候选的实际负例在 SQLite 专用副本上被拒绝，容器已回收。4 项单测通过。

Rust 仓库提交 [16ec2c5](https://github.com/llwsb001/seafile-server-rs/commit/16ec2c5fa1b0ef63cb2f73a3a03132bb1f302425) 使用本适配器的 `b80072812d88a9f057baa571d4076e69f6e78454` 和[扩展请求](https://github.com/llwsb001/seafile-compat-tests/commit/3bd6997a62e5fe6306957f50548e1a250b56f19f)。在 Rust 工作树运行 `uv run --offline --no-cache --script ci/baseline/check_rust_rpc.py`。本轮 Linux arm64 候选 SHA-256 为 `89d714e6cc08fa5bd9ef1e643e7f766dfa13a23a9aab59c3de9e458d2904628e`，锁定 C 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`。

| 核对项 | SQLite | MySQL 8.4.13 |
| --- | --- | --- |
| 每端实例 | 2 个 C、1 个 Rust | 2 个 C、1 个 Rust，各用独立数据库 |
| 原有请求与扩展请求 | 41/41、67/67 | 41/41、67/67 |
| 两组协议调用合计 | 216 | 216 |
| 两类进程响应摘要 SHA-256 | `e9cd2bb396e48e58ae4b7ddf5f534006c4e6fbf0485ef38f15cac45ab581d5e8` | `9841b1ea1de6eea7b0c347109fde548ee349f1d3e8452d40b0d527d2b006cd34` |

每组各复用一条连接，另有一次启动库计数。Rust 读取前后数据库与存储摘要一致。该次覆盖首批 14 项业务方法。其它分组、HTTP、写入及故障交接需分别验证。
