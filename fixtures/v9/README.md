# SQLite 已安装发行包回放

用候选归档与锁定 C 旧版本在 Linux 同一架构上验证安装后的运行方式。准备锁定的 Seahub、SeafDAV、seafobj、带 WebSocket 支持的桌面 daemon、Redis、系统 Python 和应用依赖。回放只使用临时数据库、对象目录和回环端口。停用同机上占用 6379、8000、8082、8083 的进程后，在隔离环境运行。 [版本锁](../../versions.lock) · [WebDAV 与通知回放](services.md)

```sh
make test-sqlite-release \
  SEAFILE_RELEASE_ARCHIVE="$GO_ARCHIVE" SEAFILE_RELEASE_SHA256="$GO_ARCHIVE_SHA256" \
  SEAFILE_RELEASE_C_DIR="$C_VERSION" SEAFILE_SERVER_DIR="$SEAFILE_SERVER_DIR" \
  SEAHUB_DIR="$SEAHUB_DIR" SEAHUB_PYTHON="$SEAHUB_PYTHON" SEAHUB_DEPS="$SEAHUB_DEPS" \
  SEAFILE_SYNC_CLIENT_BIN="$SEAFILE_SYNC_CLIENT_BIN" \
  SEAFILE_RELEASE_DAV_PYTHON="$DAV_PYTHON" SEAFILE_RELEASE_DAV_PYTHONPATH="$DAV_PYTHONPATH"
```

`C_VERSION` 内含锁定 C 的 `seafile/bin/{seaf-server,seaf-fsck,seafserv-gc}`。让动态库环境可加载 C 和客户端的依赖。外部提供归档摘要，运行器再核对包内清单、文件权限、系统和架构。实际进程从 `/proc/<pid>/exe` 核对加载路径。含空格的版本及实例路径随回放验收。

回放先让 C 写入，再用同一份数据启动 Go，最后用原 C 版本继续写。它通过真实 Seahub、WebDAV 和两个客户端检查普通库，通过 RPC 与对象摘要检查 v8 AES v3 样本、虚拟视图、历史和回收站。它还验证停服快照恢复、队列未排空时拒绝回退、Go 或 C 启动失败后的重试、安装路径下的 fsck 和 GC，以及保留对象的摘要。

## 发行 CI

修改发行回放或构建入口的 PR 使用锁定的服务端候选。也可在 GitHub Actions 手动运行 `SQLite v9 installed release`，输入已推送的完整服务端提交。CI 用该提交构建一次归档，启动锁定的 C 与消费者运行环境，在禁用外部网络的容器内安装并验收。归档、SHA-256、版本记录和验收日志随该次运行保存。v7 与 v8 继续使用原来的工作流。 [v9 工作流](../../.github/workflows/sqlite-release.yml)

```sh
SQLITE_CI_GO_REVISION="$SEAFILE_GO_REVISION" \
  bash ci/test-sqlite-release.sh "$OUTPUT_DIRECTORY"
```

本地脚本在 Docker 主机的原生 Linux 架构构建和回放，受支持的架构为 amd64 与 arm64。网络用于准备锁定版本和构建依赖。验收使用同一个归档的只读挂载，结束后再核对摘要。
