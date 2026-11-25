# SQLite v5 阶段 4 对拍

v5 固定 C 基线提交与 v2 清单的 SHA-256。每个能力单独提交场景与冻结响应。回放前验证 v2 输入摘要，给 C 和待测实例复制独立的 SQLite、配置和对象数据。

`<场景组>.json` 的 `profiles` 以配置名为键。每个配置声明 v2 的 `snapshot` 组名及非空的 `steps`。可通过以下字段补充场景。

- `config_append` 为副本追加配置。
- `management` 或 `share_writes` 向 Go 传入对应的写入开关。
- `symbols` 声明可在请求和 SQL 参数中用 `$名称` 引用的值。
- `seed` 在每份隔离副本的首次启动前执行参数化 SQL。每条语句包括 `sql`、可选的 `params` 和数据库文件名 `database`（默认 `seafile.db`）。同一数据库的语句在一个事务中完成。
- `after_restart` 在待测进程重启后继续回放，`after_c_handoff` 则让 C 接管同一副本。
- 每步包括 `name` 和 `request`。回放器发一次请求，同时比较原始 JSON 和 Python 解码。可用 `python_method` 指定客户端的别名，用 `raw_only` 发送边界请求。
- 已记录的 C 与 Go 行为差异用步骤字段 `go_expected` 声明。它可以替换该步的完整 `raw`、`python` 或 `sqlite` 记录，其余记录继续与 C 比较。原始冻结响应、C 对 C 和 C 接管照常校验。
- `inspect` 按名称运行 SQLite 只读查询。查询声明 `sql`、可选 `params` 和数据库文件名 `database`，默认使用 `seafile.db`。SQL 中指定需要比较的行顺序。
- `time_fields` 与 `microsecond_fields` 分别声明回放过程中生成的 Unix 秒和微秒字段。回放器验证时间范围后用占位符记录。字符串结果可用 `capture` 记录成符号，后续通过 `$名称` 引用。
- 使用合成账号和数据。选择查询返回列时剔除密钥、口令和凭据原文。用于形状检查的敏感响应字段记录长度。

在 Linux 上准备锁定的 C 二进制和基线 `pysearpc`。运行 C 对 C 或 C 对 Go，场景组用文件名选择。

```sh
make test-stage4 FIXTURES_DIR=fixtures/v5 SCENARIO_SET=baseline \
  SEAFILE_SERVER_DIR="$SEAFILE_SERVER_DIR" SEAFILE_BASELINE_BIN="$SEAFILE_BASELINE_BIN" \
  SEAFILE_TARGET_IMPL="$SEAFILE_TARGET_IMPL" SEAFILE_TARGET_BIN="$SEAFILE_TARGET_BIN"
```

生成某组冻结响应时使用独立的新路径。核对 C 对 C 结果后更新对应的 `<场景组>.expected.json`。

```sh
PYTHONPATH="$SEAFILE_SERVER_DIR/python${PYTHONPATH:+:$PYTHONPATH}" \
  uv run --script tests/compare_stage4.py fixtures/v5 baseline "$SEAFILE_BASELINE_BIN" c \
  --record /tmp/stage4-baseline.expected.json
```

### 持久同步令牌

`SCENARIO_SET=sync-tokens` 检查旧设备令牌、新签发、列表、重启、按设备撤销和 C 接管。C 基线另跑两步，记录 SQLite 单条及按账号撤销的错误返回，以及失败后保留的令牌和设备行。Go 事务修复和 fileserver 缓存失效由服务端进程测试验证。

`SCENARIO_SET=accounts` 检查本地账号的存量密码格式升级、状态、角色、分页、改名引用、删除和 C 接管。生成的账号 `ctime` 用 `microsecond_fields` 验证 Unix 微秒。冻结响应只有密码字段长度和格式信息。

## 加密库

`encryption` 场景从经过 SHA-256 校验的 `encryption-data.tar.gz` 复制 SQLite 和对象。归档含 C 运行时写入的六个合成加密库，覆盖加密格式 1–4、旧版 magic、PBKDF2 和 Argon2id。格式 1 的初始提交按旧格式构造，再由 C 加载和写入文件。

回放检查原始 RPC 响应与 Python 解码，用 OpenSSL 对 `decrypt` 步骤指定的密文块解密，并校验明文 SHA-256。冻结响应只保留密钥和 IV 的长度及 SHA-256。

```sh
make test-stage4 FIXTURES_DIR=fixtures/v5 SCENARIO_SET=encryption \
  SEAFILE_SERVER_DIR="$SEAFILE_SERVER_DIR" SEAFILE_BASELINE_BIN="$SEAFILE_BASELINE_BIN" \
  SEAFILE_TARGET_IMPL="$SEAFILE_TARGET_IMPL" SEAFILE_TARGET_BIN="$SEAFILE_TARGET_BIN"
```

原始 [v1 冻结归档](../v1/README.md#取得冻结归档) 到位后，可独立比对 C 和 Go 返回的密钥、IV 与解密摘要。v1 冻结样本的加密库使用加密格式 2。

```sh
PYTHONPATH="$SEAFILE_SERVER_DIR/python${PYTHONPATH:+:$PYTHONPATH}" \
  uv run --script tests/compare_encryption_v1.py fixtures/v1 \
  "$SEAFILE_BASELINE_BIN" "$SEAFILE_TARGET_BIN"
```

在新的输出目录重新生成合成数据时使用锁定的 C 二进制。生成结果用于创建新样本，已冻结归档继续用其原始 SHA-256 验证。

```sh
PYTHONPATH="$SEAFILE_SERVER_DIR/python${PYTHONPATH:+:$PYTHONPATH}" \
  uv run --script tests/gen_encryption_snapshot.py "$SEAFILE_BASELINE_BIN" fixtures/v2 /tmp/stage4-encryption
```

## 组织与成员

`organizations` 使用 v2 中共用同一成员的两个组织，验证组织名、URL 前缀、成员角色、分页、群组关系、重启和 C 接管。SQLite 检查覆盖 `orgmgr.db`、`groupmgr.db` 和 `usermgr.db`。

冻结的 C 结果记录了三类差异。组织群组列表在 C 的组织库找不到群组表。删除组织时 C 会删除其他组织仍引用的全局账号和群组。群组关联写入或组织删除中途失败时，C 可能留下已提交的部分状态。对应步骤用 `go_expected` 校验 Go 的列表、隔离和跨库回滚。解除组织群组关联使用 Go 的 Unix Searpc 测试单独验收。

```sh
make test-stage4 FIXTURES_DIR=fixtures/v5 SCENARIO_SET=organizations \
  SEAFILE_SERVER_DIR="$SEAFILE_SERVER_DIR" SEAFILE_BASELINE_BIN="$SEAFILE_BASELINE_BIN" \
  SEAFILE_TARGET_IMPL="$SEAFILE_TARGET_IMPL" SEAFILE_TARGET_BIN="$SEAFILE_TARGET_BIN"
```
