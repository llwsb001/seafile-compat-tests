# SQLite 库生命周期和离线维护

v8 锁定 C 提交 `fa46d4c43a9a23ff2f70acf92c14e6cb28955664`。运行器核对 v2 清单和所用样本的 SHA-256，然后为 C 基线和待测程序分别准备临时副本。生命周期场景在各自的进程、RPC socket 和 HTTP 端口上运行。离线场景只启动维护命令。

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
| `virtual-transfer` | 回放原库与视图、同源嵌套视图及跨原库复制移动，核对文件摘要、权限继承、目录隔离和 base commit。 |
| `healthy-fsck` | 指定存量库，验证默认检查的退出码和库选择。 |
| `healthy-gc` | 指定存量库，验证 `-C` 完整性检查的退出码和库选择。 |

## 增加场景

生命周期场景位于本目录，默认复用 [v6 RPC 字段](../v6/README.md)。顶层设为 `"runner": "http"` 可使用 [v7 HTTP 字段](../v7/README.md)。离线场景位于 `maintenance/`。每组以 `profiles` 声明场景，并配对同名的 `.expected.json`。

- `snapshot` 选择 v2 快照。可选 `archive` 包含相对 v8 目录的 `path` 和 `sha256`。运行器校验并解开归档，再覆盖临时副本中的文件。
- 维护步骤声明 `cli`、`args`、`exit_code` 和 `output`。输出规则从 `stdout` 或 `stderr` 匹配稳定文本。可用一个捕获组保留标识符，配合 `count` 限定次数，或用 `absent: true` 验证某条消息未出现。
- 每个维护步骤记录对象文件的 SHA-256 和 SQLite 表的逻辑行变化。运行器同时比较初始对象清单、各表行数和摘要。已知差异可在步骤中用 `go_exit_code` 或 `go_state` 声明。若两端日志格式不同，`go_output` 可用各自的正则提取相同的语义值。
- 缺失对象可在场景的 `remove` 中列出相对副本的对象路径。命令工作目录 `cwd` 和可选的 `config_dirs`（`central`、`ccnet`、`data`）均以同一副本为根。
- 加密文件场景在 `seafile_get_decrypt_key` 步骤中以 `files` 声明待核对文件，并用 `encryption_version` 选择 OpenSSL 解密方式。`verify_blocks: true` 同时复算并冻结块 ID。
- HTTP 步骤可使用 `virtual_projections` 检查视图。运行器读取虚拟 head、原库 head 和所记录的 base commit，并核对该视图路径的目录对象是否一致。

使用锁定 C 进程生成冻结结果。指定单个场景组和一个新路径，检查两份独立 C 回放结果一致后再提交场景及响应。

```sh
PYTHONPATH="$SEAFILE_SERVER_DIR/python:${PYTHONPATH:-}" uv run --script \
  tests/compare_sqlite_lifecycle.py fixtures/v8 lifecycle "$C_CORE" c \
  --record /tmp/lifecycle.expected.json

uv run --script tests/compare_sqlite_maintenance.py fixtures/v8 healthy-fsck c \
  --c-fsck "$C_FSCK" --record /tmp/healthy-fsck.expected.json
```
