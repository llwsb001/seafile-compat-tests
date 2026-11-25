# SQLite v3 普通库分享写入

`manifest.json` 锁定 C 版本和 v2 清单的 SHA-256。回放器使用 v2 的只读校验与准备入口，为每次执行生成独立的数据库及对象目录副本。`expected.json` 记录每步的原始 JSON、Python 解码、分享行增删和有效权限。

| 场景集 | 覆盖 |
| --- | --- |
| `personal` | 地址大小写、重复请求、改权撤销、写入失败及重试 |
| `group` | 重复创建、群组祖先继承、改权撤销及权限回退 |
| `public` | 标准及云模式下的内部公开，覆盖替换、SQL NULL 和撤销 |
| `all` | 上述全部场景 |

## 运行

在 Linux 上准备锁定的 C 二进制及动态库，让 `PYTHONPATH` 包含基线 `pysearpc`。从兼容仓库根目录执行。

```sh
make test-share-writes FIXTURES_DIR=fixtures/v3 SCENARIO_SET=all \
  SEAFILE_SERVER_DIR="$SEAFILE_SERVER_DIR" SEAFILE_BASELINE_BIN="$SEAFILE_BASELINE_BIN" \
  SEAFILE_TARGET_IMPL=c
```

C 对 Go 时指定 `SEAFILE_TARGET_IMPL=go` 和 `SEAFILE_TARGET_BIN`。回放器按需传入 `--enable-share-writes`，检查 Go 的启动条件、写入范围和并发。待测服务重启后重新读权限，再由 C 接管同一副本并继续改权、撤销。三张分享表逐步核对，普通库写入前后核对库、分支、虚拟库、所有者及对象内容摘要。

需要更新冻结响应时，用新输出路径记录一次 C 对 C 结果，再核对差异。

```sh
PYTHONPATH="$SEAFILE_SERVER_DIR/python${PYTHONPATH:+:$PYTHONPATH}" \
  uv run --script tests/compare_share_writes.py fixtures/v3 all "$SEAFILE_BASELINE_BIN" c \
  --record /tmp/seafile-share-writes-expected.json
```
