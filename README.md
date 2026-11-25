# seafile-compat-tests

Seafile 服务端重写的兼容性验收仓库。与具体语言实现无关：fixtures 和断言都在这里，C / Go / Rust / Zig 实现只是被测对象。

## 为什么单独建仓

服务端重写的判定标准不是"接口能通"，而是"同一份数据和同一串操作，产出完全一致"。这条标准必须能在多个实现之间复用，所以不能写进任何一门语言的工程里。

## 目录

```
fixtures/            冻结的原始数据（只读，带 manifest.json 与 sha256）
  v1/                版本号即冻结批次
data-compat/         第一层：直接读 fixtures，校验对象 ID / CDC / 解密
sync-compat/         第三层：真实客户端双端同步场景
api-compat/          第四层：seahub HTTP API 兼容
integration/         baseline 冒烟、seadrive、webdav
environments/        各实现的启动方式（c-baseline / go / rust / zig）
results/             每次运行的输出，目录名带实现与时间戳
scripts/             锁定源码版本、生成 fixtures、差分比对
```

## 恢复环境（容器随时回收）

一切自建产物都在用户目录，不依赖 `/usr/local`，也不依赖 apt 已装状态：

```bash
scripts/bootstrap.sh      # 装系统依赖 + 编译 libsearpc/hiredis/libevhtp/ccnet/seafile-server 到 ~/opt/seafile-baseline
source scripts/env.sh     # 装载 PATH / LD_LIBRARY_PATH / PYTHONPATH
```

源码在 `~/seafile-src`，按 `versions.lock` 的 hash 取。apt 包可用 `scripts/cache-debs.sh` 预先缓存到 `~/opt/seafile-debs`，供离线恢复。

## 样本验收

[SQLite v2 身份与权限样本](fixtures/v2/README.md) 提供 `make test-permissions`，用独立实例对拍分组的身份与权限 RPC。[v3 分享写入样本](fixtures/v3/README.md) 提供 `make test-share-writes`，重放写入并验证 C 接管。[v4 令牌样本](fixtures/v4/README.md) 提供 `make test-web-tokens`，验证 Web 令牌的签发和消费。

[SQLite v7 HTTP 样本](fixtures/v7/README.md) 提供 `make test-fileserver`，通过真实服务进程比较 HTTP 响应和 SQLite 记录。

按 [v1 样本说明](fixtures/v1/README.md#取得冻结归档) 放入冻结的 `storage.tar`。归档和主 SQLite 数据库都校验固定的 SHA-256。CI 可以用 `FIXTURES_DIR` 指向准备好的完整样本目录。

```bash
make test-data IMPL=c-baseline   # 用 Python 校验 C 生成的样本
make test-data IMPL=go SEAFILE_SERVER_DIR=../seafile-server
uv run python -m unittest discover -s tests
```

`IMPL=go` 使用包含 `TestReadFixturesV1` 的 Seafile Server 版本。入口核对 SQLite 主库和归档的 SHA-256，再把归档解到临时目录。生产 Go 包从 SQLite 读取实际 head 并验证目录、文件、历史提交和块。

## RPC 对拍

在隔离的实例上分别用 v1 副本启动 C 和 Go 服务。让 Python 能导入基线使用的 `pysearpc`，再传入两个服务的 Unix socket。验收会比较原始 Searpc 响应以及现有 Python 客户端解码后的结果。

```sh
make test-api C_RPC_SOCKET="$C_RPC_SOCKET" GO_RPC_SOCKET="$GO_RPC_SOCKET"
```

库属性对拍覆盖库所有者、所有者判断、仓库状态和历史保留天数，也检查缺失和无效的库 ID。在两个副本中都为普通库设置状态和保留天数，可进一步验证虚拟库继承源库属性。

`make baseline-up` 显示 C 基线构建说明。生成新样本时，用 `FIXTURE_OUT` 指向新的工作目录。

## 纪律

1. 先有 C baseline，再谈任何实现的问题。
2. `fixtures/` 只读。补充数据时创建新样本版本，并在 `fixtures/CHANGELOG.md` 记录原因。
3. 每个实现用独立的数据副本，避免写入互相污染。
4. 断言不写在被测实现里。

## 当前状态

- C baseline 已跑通：sqlite3 + c_fileserver，`117 passed / 0 failed`（`results/baseline-report.md`）。
- 版本与 fork 见 `versions.lock`：只有 `llwsb001/seafile-server` 是 fork，其余直接用上游 hash。
- v1 已冻结。生产 Go 读路径和服务协议分阶段接入验收。
