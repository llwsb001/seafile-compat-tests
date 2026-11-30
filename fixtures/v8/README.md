# SQLite 库生命周期和离线维护

v8 锁定 C 提交 `fa46d4c43a9a23ff2f70acf92c14e6cb28955664`。运行器核对 v2 清单和所用样本的 SHA-256，然后为 C 基线和待测程序分别准备临时副本。生命周期场景在各自的进程、RPC socket 和 HTTP 端口上运行。离线场景只启动维护命令。

加密 fsck 修复样本从 `encrypted-transfer.tar.gz` 派生。冻结 C 在 v3/v4 两库启用 PBKDF2 口令摘要，并各建一个含空文件的目录。修复场景在独立副本上移除目录和文件对象，或修改密文块，比较空条目、密文块回收、修复提交的加密字段以及 C 接管后的读出。

## 回放

在 Linux 中使用锁定的 C 构建。生命周期入口还需要 `SEAFILE_SERVER_DIR/python` 和可导入的 `pysearpc`。离线维护入口只需要 Python 标准库和二进制。

```sh
make test-sqlite-lifecycle FIXTURES_DIR=fixtures/v8 SCENARIO_SET=all \
  SEAFILE_TARGET_IMPL=c SEAFILE_BASELINE_BIN="$C_CORE"

make test-sqlite-maintenance FIXTURES_DIR=fixtures/v8 SCENARIO_SET=all \
  SEAFILE_TARGET_IMPL=c SEAFILE_BASELINE_FSCK_BIN="$C_FSCK" SEAFILE_BASELINE_GC_BIN="$C_GC"
```

C/Go 改用 `SEAFILE_TARGET_IMPL=go`，生命周期追加 `SEAFILE_TARGET_CORE_BIN`，HTTP 场景也传 `SEAFILE_TARGET_FILESERVER_BIN`。离线维护为所选场景传 `SEAFILE_TARGET_FSCK_BIN`、`SEAFILE_TARGET_GC_BIN` 中用到的二进制。可用 `SCENARIO_SET=healthy-fsck` 或 `SCENARIO_SET=healthy-gc` 单独回放一项。

| 场景组 | 覆盖 |
| --- | --- |
| `lifecycle` | C 读取存量库，待测端通过 Python RPC 写入并重启，随后 C 接管同一份数据继续发布。 |
| `lifecycle-http` | 为存量库签发同步令牌，在待测端重启和 C 接管后通过 HTTP 读取同一 head。 |
| `copy` | 通过 Python RPC 验证同库及跨库复制、重名保留、目标配额、只读源库、后台进度和 C 接管。 |
| `copy-cancel` | 取消包含大量块引用的后台复制，重启后核对两端 head 及目标文件。 |
| `copy-permissions` | 验证源库不可读和目标库只读时 Go 私有 RPC 拒绝发布。锁定 C 的私有 RPC 允许调用，Seahub 在调用前检查权限。 |
| `encrypted-transfer` | 通过 Python RPC 回放 AES v3/v4 的锁定、解锁和跨库复制移动，核对目标块 ID、明文 SHA-256 及 C 接管。 |
| `encrypted-write-fault` | 在临时副本阻断目标块写入，核对复制和移动失败后的两端 head。 |
| `encrypted-cancel` | 取消在途的加密库移动，重启及 C 接管后核对两端 head 和源文件。 |
| `virtual-transfer` | 回放原库与视图、同源嵌套视图及跨原库复制移动，核对文件摘要、权限继承、目录隔离和 base commit。跨原库移动在 C 与 Go 都检查两个视图的发布结果和 C 接管后的读取，另外检查 Go 队列收敛后两个原库的结果。 |
| `healthy-fsck` | 指定存量库，验证默认检查的退出码和库选择。 |
| `fsck-check` | 对拍正常、损坏的普通库、旧格式库和虚拟库，验证检查选项和源数据不变。 |
| `fsck-export` | 对拍导出目录和文件摘要，覆盖空文件、多块文件、Unicode 名称、损坏对象和真实加密库。 |
| `fsck-repair` | 在独立停服副本修复目录或文件，验证对象写入失败、SQLite 提交失败、重试和新进程读取，最后由 C core 接管。 |
| `healthy-gc` | 指定存量库，验证 `-C` 完整性检查的退出码和库选择。 |

修复使用独立入口。运行器比较主分支是否发布、提交父引用、文件树和 SHA-256，校验同一副本上 Go core 重启和 C core 接管。用 `SEAFILE_TARGET_IMPL=c` 可独立回放 C/C。

```sh
make test-sqlite-fsck-repair FIXTURES_DIR=fixtures/v8 SEAFILE_TARGET_IMPL=go \
  SEAFILE_BASELINE_BIN="$C_CORE" SEAFILE_BASELINE_FSCK_BIN="$C_FSCK" \
  SEAFILE_TARGET_CORE_BIN="$GO_CORE" SEAFILE_TARGET_FSCK_BIN="$GO_FSCK"
```

## 集成回归

`make test-sqlite-lifecycle-ci` 在 Linux amd64 容器中构建锁定 C 和 Go 候选，分别回放 v8 的生命周期、离线维护和修复用例，并运行 Go controller 启停与虚拟库恢复队列接管。用 `SQLITE_CI_GO_REVISION` 传入已推送的完整服务端提交可复验另一候选。

虚拟库恢复对拍两端的当前文件树统计。队列接管测试另外核对 Go 在核心重启和文件服务接管后持久化的 `RepoSize`、`RepoFileCount` 与主分支。

锁定 C 在跨原库移动后把两个视图的合并交给后台工作线程。两线程可能在 SQLite 的 `UPDATE Branch` 发生死锁。本地 C/C 复现时，两个视图已发布，目标原库已更新，源原库仍保留文件，源视图的 base commit 仍是旧原库 head。等待源文件消失会超时。回放继续核对两端已发布的视图、目标文件 SHA-256、视图统计和 C 重启或接管后的读取。Go 仍须证明两个原库收敛、两个 base commit 对应正确目录以及队列清空。 [默认分支首次失败](https://github.com/llwsb001/seafile-compat-tests/actions/runs/45741814503/attempts/1)

真实 Seahub 与双客户端回放沿用 [v7 的启动参数](../v7/README.md)。同时提供 `SEAFILE_TARGET_FSCK_BIN` 和 `SEAFILE_TARGET_GC_BIN` 时，回放增加历史查看、恢复文件、重启后恢复整库、恢复后增量同步和停服维护。C 接管同一份数据后，通过浏览器和两个客户端继续读写。

## 增加场景

`make test-fileserver-controller FIXTURES_DIR=fixtures/v7` 复用现有 SQLite 存量数据。分别给 `SEAFILE_CONTROLLER_BIN` 指定编译好的 C controller 与 Go controller，并设置 `SEAFILE_BASELINE_BIN`、`SEAFILE_TARGET_CORE_BIN`、`SEAFILE_TARGET_FILESERVER_BIN`。验证前后台启停、`-t`、`SEAFILE_PIDFILE`、私有 Unix socket、HTTP 就绪、日志轮转、故障恢复及 C 接管。

设置 `SEAFILE_CONTROLLER_DAV=1` 回放实际 SeafDAV。让 `PYTHONPATH` 包含 `versions.lock` 中的 SeafDAV、seafobj、Seahub 与 libsearpc 的 Python 路径，以及其 Python 运行依赖。该场景设置 `seafdav.conf`，在独立 loopback 端口断言 HTTP 认证响应，验证 Gunicorn 重新启动且核心和 fileserver PID 未变化。

生命周期场景位于本目录，默认复用 [v6 RPC 字段](../v6/README.md)。顶层设为 `"runner": "http"` 可使用 [v7 HTTP 字段](../v7/README.md)。离线场景位于 `maintenance/`。每组以 `profiles` 声明场景，并配对同名的 `.expected.json`。

- `snapshot` 选择 v2 快照。可选 `archive` 包含相对 v8 目录的 `path` 和 `sha256`。运行器校验并解开归档，再覆盖临时副本中的文件。
- 维护步骤声明 `cli`、`args`、`exit_code` 和 `output`。输出规则从 `stdout` 或 `stderr` 匹配稳定文本。可用一个捕获组保留标识符，配合 `count` 限定次数，或用 `absent: true` 验证某条消息未出现。
- 每个维护步骤记录对象文件的 SHA-256 和 SQLite 表的逻辑行变化。运行器同时比较初始对象清单、各表行数和摘要。已知差异可在步骤中用 `go_exit_code` 或 `go_state` 声明。若两端日志格式不同，`go_output` 可用各自的正则提取相同的语义值。`go_assert_output` 使用相同的正则规则单独校验 Go 输出，例如候选块的具体 ID。
- 缺失对象可在场景的 `remove` 中列出相对副本的对象路径。命令工作目录 `cwd` 和可选的 `config_dirs`（`central`、`ccnet`、`data`）均以同一副本为根。
- 加密文件场景在 `seafile_get_decrypt_key` 步骤中以 `files` 声明待核对文件，并用 `encryption_version` 选择 OpenSSL 解密方式。`verify_blocks: true` 同时复算并冻结块 ID。
- HTTP 步骤可使用 `virtual_projections` 检查视图。运行器读取虚拟 head、原库 head 和所记录的 base commit，并核对该视图路径的目录对象是否一致。
- `steps` 和 `after_restart` 的 HTTP 运行器步骤可设 `go_only: true`。C 冻结结果仅保存步骤名，Go 执行时必须符合显式的 `go_expected`。
- 导出步骤用 `export_output` 指向 `-E` 的目标路径。运行器记录该路径中目录、文件大小与 SHA-256，并检查目标路径外的文件树没有变化。

使用锁定 C 进程生成冻结结果。指定单个场景组和一个新路径，检查两份独立 C 回放结果一致后再提交场景及响应。

```sh
PYTHONPATH="$SEAFILE_SERVER_DIR/python:${PYTHONPATH:-}" uv run --script \
  tests/compare_sqlite_lifecycle.py fixtures/v8 lifecycle "$C_CORE" c \
  --record /tmp/lifecycle.expected.json

uv run --script tests/compare_sqlite_maintenance.py fixtures/v8 healthy-fsck c \
  --c-fsck "$C_FSCK" --record /tmp/healthy-fsck.expected.json
```
