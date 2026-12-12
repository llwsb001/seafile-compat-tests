# 阶段 2 · Rust 只读实例验收环境

## 范围和依赖

在独立 Linux 容器中运行当前 Rust 工作树构建的 `seaf-server`，保留原版客户端、参数、服务名与 `seafile.sock`。根据 [versions.lock](../../versions.lock) 锁定 C 镜像的上游提交。使用 Python 3.12+、uv、Docker、该镜像、Linux Rust 产物及测试准备的停写副本。SQLite 网络关闭。MySQL 仅使用临时 MySQL 容器的隔离网络，经回环连接恢复出的专用数据库。不得发布端口、挂载原目录、改变冻结样本或使用生产数据。

## 验收

- 进程命令、可执行文件摘要、PID 文件、真实 socket 对端、原 Python 绑定与客户端调用必须互相印证。拒绝 C 冒充候选、错误的进程、网络和不可用的副本。报告不含数据库凭据或业务响应明文。
- 停服务再导出对象和 SQLite 文件，核对停写前后的存储和数据库。只回收本轮创建的实例。MySQL 的导出和销毁由启动它的测试负责。
- 在兼容仓库根目录运行 `uv run --offline --no-cache python -B -m unittest discover -s environments/rust -v`。真实 Rust 集成从 Rust 仓库的两个后端分别调用适配器，复用原版客户端验证 41 项现有请求与错误，另行扩展方法覆盖。记录每端实际调用数、版本和未验证项。
