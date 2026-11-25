# SQLite v2 身份与权限样本

样本由 [锁定的 C seaf-server](https://github.com/llwsb001/seafile-server/tree/fa46d4c43a9a23ff2f70acf92c14e6cb28955664) 通过 RPC 生成。所有账号均为 `example.test` 合成账号。冻结响应遮蔽密码字段的值，运行时比较完整响应，日志只列出差异字段路径。

| 场景集 | 数据与配置 | 覆盖 |
| --- | --- | --- |
| `identity` | `granted`、标准 | 用户、群组层级、成员分页、组织成员隔离及参数边界 |
| `permissions` | `granted`、标准 | 所有者、个人和群组分享的优先级、内部公开、虚拟库和路径参数 |
| `cloud` | `granted`、云模式 | 内部公开回退关闭，所有者及直接分享继续生效 |
| `revoked` | `revoked`、标准 | 移除群组成员、取消个人分享后的授权结果 |

`manifest.json` 指定场景、配置、快照、C 版本和输入的 SHA-256。两个快照共用一份小型 `storage.tar.gz`。

## 对拍

在 Linux 上准备基线的 `seaf-server`、`pysearpc` 和 `uv`。在兼容仓库根目录运行。设置 `SEAFILE_BASELINE_SRC` 与 `SEAFILE_BASELINE_PREFIX` 为 C 源码与安装目录，让 `PYTHONPATH` 包含基线 `pysearpc`。

```sh
scenario=permissions
work=$(mktemp -d /tmp/sf-v2.XXXXXX)
export PYTHONPATH="$SEAFILE_BASELINE_SRC/python${PYTHONPATH:+:$PYTHONPATH}"
export JWT_PRIVATE_KEY=fixture-only-key

for role in baseline target; do
  uv run --script tests/compare_permissions.py fixtures/v2 "$scenario" prepare "$work/$role"
done
```

在独立终端分别启动两份数据。确保两个进程使用各自的 `-c`、`-d` 和 socket 目录。C 对 C 时两份都使用基线二进制，C 对 Go 时将待测实例的二进制替换成对应阶段的 Go 版本。

```sh
role=baseline  # 第二个实例使用 target
"$SEAFILE_BASELINE_PREFIX/bin/seaf-server" -f -F "$work/$role" \
  -c "$work/$role/ccnet" -d "$work/$role/data" -p "$work/$role/data"
```

```sh
make test-permissions FIXTURES_DIR=fixtures/v2 SCENARIO_SET="$scenario" \
  SEAFILE_SERVER_DIR="$SEAFILE_BASELINE_SRC" \
  BASELINE_RPC_SOCKET="$work/baseline/data/seafile.sock" \
  TARGET_RPC_SOCKET="$work/target/data/seafile.sock"
```

四组分别运行。成功时报告场景数和零差异，缺失输入、摘要错误、空场景集或响应差异时返回非零。

## 重新生成

使用锁定的 C 源码和对应安装目录，选择新的输出目录。重新生成会分配新库 ID 和时间戳，需重新执行 C 对 C 并核对场景语义。

```sh
make fixtures-permissions FIXTURES_DIR=fixtures-out/new-permissions \
  SEAFILE_BASELINE_SRC="$SEAFILE_BASELINE_SRC" SEAFILE_BASELINE_PREFIX="$SEAFILE_BASELINE_PREFIX"
```
