# SQLite v5 阶段 4 对拍

v5 固定 C 基线提交与 v2 清单的 SHA-256。每个能力单独提交场景与冻结响应。回放前验证 v2 输入摘要，给 C 和待测实例复制独立的 SQLite、配置和对象数据。

`<场景组>.json` 的 `profiles` 以配置名为键。每个配置声明 v2 的 `snapshot` 组名及非空的 `steps`。可通过以下字段补充场景。

- `config_append` 为副本追加配置。
- `management` 或 `share_writes` 向 Go 传入对应的写入开关。
- `symbols` 声明可在请求和 SQL 参数中用 `$名称` 引用的值。
- `seed` 在每份隔离副本的首次启动前执行参数化 SQL。每条语句包括 `sql`、可选的 `params` 和数据库文件名 `database`（默认 `seafile.db`）。同一数据库的语句在一个事务中完成。
- `after_restart` 在待测进程重启后继续回放，`after_c_handoff` 则让 C 接管同一副本。
- 每步包括 `name` 和 `request`。回放器发一次请求，同时比较原始 JSON 和 Python 解码。可用 `python_method` 指定客户端的别名，用 `raw_only` 发送边界请求。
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
