# SQLite v4 Web 文件访问令牌

v4 引用 v2 快照和它的 SHA-256 清单。回放器为每个实例准备独立副本，用现有 Python 客户端发出一次请求并比较同一响应的原始 JSON 和解码结果。每套服务自行签发令牌，冻结数据和报告通过别名引用令牌。

| 场景 | 验收 |
| --- | --- |
| `lifecycle` | 格式与唯一性、有效操作、参数错误、单次与多次消费、重启 |
| `leading-zero-ttl` | 使用前导零配置，过期前后分别查询 |
| `env-enabled` | 配置关闭时，由环境变量启用 Go fileserver 模式 |

## 运行

在 Linux 上准备锁定的 C 二进制及动态库，并把该版的 `pysearpc` 加入 `PYTHONPATH`。C 源码提交见 `manifest.json`。

```sh
make test-web-tokens FIXTURES_DIR=fixtures/v4 SEAFILE_TARGET_IMPL=c \
  SEAFILE_SERVER_DIR="$SEAFILE_SERVER_DIR" SEAFILE_BASELINE_BIN="$SEAFILE_BASELINE_BIN"
```

C 对 Go 时传入 `SEAFILE_TARGET_IMPL=go` 和 `SEAFILE_TARGET_BIN`。此模式也检查默认关闭时的两个 RPC、开启时的 `0700` socket 以及八个连接同时消费同一个一次性令牌。在 Linux 以 root 运行时，回放器另用 UID 65534 核验普通账号无法连接。

用锁定的 C 二进制向新文件重新记录冻结响应，核对差异后再更新 `expected.json`。

```sh
PYTHONPATH="$SEAFILE_SERVER_DIR/python${PYTHONPATH:+:$PYTHONPATH}" \
  uv run --script tests/compare_web_tokens.py fixtures/v4 "$SEAFILE_BASELINE_BIN" c \
  --record /tmp/seafile-web-tokens-expected.json
```
