# SQLite v7 HTTP 对拍

v7 使用清单锁定的 C 提交与 v2 种子摘要。回放把数据库和对象复制到两个独立目录，给每次启动分配不同的本地 HTTP 端口与 Unix socket。C 基线启动自身 HTTP。Go 待测端先启动 Go 核心，再通过同一 socket 启动独立的 Go fileserver。两端均以 `GET /protocol-version` 返回版本 2 为 HTTP 就绪条件。

`baseline` 场景协商协议版本，为合成用户签发同步令牌，通过 HTTP 读取库 head 与提交对象，并在重启及 C 接管后用同一令牌重读。输出核对 SQLite 的令牌与分支记录、HTTP 状态、选定响应头、JSON 和提交对象 SHA-256。冻结响应以符号表示令牌和捕获的对象 ID。

## 运行

### CI 容器回放

有 Docker 的环境可在兼容仓库根目录执行 `make test-fileserver-ci`，用锁定 Go 候选对拍当前目录的所有 v7 场景。GitHub Actions 还单独检出锁定的 v7 场景提交，在该副本上跑全量 C/C 与 C/Go。当前提交自带的场景另跑 C/C，便于在各功能 PR 合并期间继续校验基线。

```sh
SQLITE_CI_COMPAT_DIR="$SCENARIO_CHECKOUT" SQLITE_CI_GO_REVISION="$CANDIDATE_COMMIT" \
  SQLITE_CI_GO_SUITE=all make test-fileserver-ci
```

默认服务端和场景候选、C 源码及 C 库的完整 Git 提交记录在 `ci/sqlite-fileserver.lock`。PR 和 main 推送使用本次检出的样本运行 C/C、C/Go。复现定时任务时，在单独的 worktree 检出 `SQLITE_DEFAULT_COMPAT_REVISION` 并设为 `SQLITE_CI_COMPAT_DIR`。手动运行 Actions 可覆盖两个候选提交和 Go 场景组。

Dockerfile 固定 Linux amd64 使用的 Ubuntu 软件包快照和 Ubuntu、Go、uv 镜像摘要。Go 编译按候选自带的模块锁校验依赖。构建需要访问镜像、依赖和服务端公开源码。回放阶段只使用容器内的 loopback 和 Unix socket。 [Ubuntu 软件包快照](https://ubuntu.com/server/docs/how-to/software/snapshot-service/)

### 已构建的二进制

在 Linux 准备清单锁定的 C 二进制、动态库、`pysearpc` 和 `uv`，从兼容仓库执行。让 `PYTHONPATH` 包含锁定的 `pysearpc`。

```sh
make test-fileserver FIXTURES_DIR=fixtures/v7 SCENARIO_SET=all \
  SEAFILE_SERVER_DIR="$SEAFILE_SERVER_DIR" SEAFILE_BASELINE_BIN="$SEAFILE_BASELINE_BIN" \
  SEAFILE_TARGET_IMPL=c

make test-fileserver FIXTURES_DIR=fixtures/v7 SCENARIO_SET=all \
  SEAFILE_SERVER_DIR="$SEAFILE_SERVER_DIR" SEAFILE_BASELINE_BIN="$SEAFILE_BASELINE_BIN" \
  SEAFILE_TARGET_IMPL=go SEAFILE_TARGET_CORE_BIN="$SEAFILE_TARGET_CORE_BIN" \
  SEAFILE_TARGET_FILESERVER_BIN="$SEAFILE_TARGET_FILESERVER_BIN"
```

需要冻结新场景时，用两个 C 实例记录到新文件，再检查结果。启动失败、样本摘要错误、空场景和响应不一致均返回非零状态。

```sh
PYTHONPATH="$SEAFILE_SERVER_DIR/python${PYTHONPATH:+:$PYTHONPATH}" \
  uv run --script tests/compare_fileserver.py fixtures/v7 baseline "$SEAFILE_BASELINE_BIN" c \
  --record /tmp/seafile-v7-baseline.expected.json
```

## 场景格式

每个 `<场景组>.json` 定义 `profiles`，各 profile 选择 v2 `snapshot` 并提供 `steps`。可选的 `c_setup`、`after_restart`、`after_c_handoff` 分别在 C 准备阶段、待测实现重启后、同数据的 C 接管阶段运行。所有阶段共用当前副本和捕获的符号。可通过 `management` 和 `share_writes` 为 Go 核心打开对应 RPC。

`seed` 可按 v5 格式补充合成 SQLite 记录。`config` 按配置节和键覆盖应用设置，运行器设置每次启动使用的 HTTP 地址、端口及 fileserver 模式。

每个步骤有唯一名称，包含一组 `rpc` 参数或一个 `http` 请求。HTTP 需写明 `method`、`path`，可给出 `query`、`headers`、`json` 或 UTF-8 文本 `body`，还可用 `response_headers` 选取响应头。`response: "json"` 比较 JSON 结构，默认 `bytes` 流式计算响应长度和 SHA-256。路径中的 `{符号}` 作为 URL 片段编码，其他字段使用整值 `$符号`。

`capture` 可给 RPC 的 `ret` 或 HTTP JSON 字段取别名。用 `capture_key` 指定 HTTP 字段，用 `capture_pattern` 校验捕获值。`inspect` 使用 v5 的只读 SQLite 查询格式。已有 C 差异可用 `go_expected` 覆盖该步的完整 `http`、`rpc` 或 `sqlite` 观察项。C 冻结响应仍须独立通过。 [v5 样本格式](../v5/README.md)

## 路由与调用方

下表按 C 和当前 Go 的实际注册入口归类。方法列给出对应调用方的主要请求方向。每项的状态码及响应由后续场景逐步冻结。 [C 同步入口](https://github.com/llwsb001/seafile-server/blob/fa46d4c43a9a23ff2f70acf92c14e6cb28955664/server/http-server.c#L3084) · [C 文件下载](https://github.com/llwsb001/seafile-server/blob/fa46d4c43a9a23ff2f70acf92c14e6cb28955664/server/access-file.c#L2405) · [C 文件上传](https://github.com/llwsb001/seafile-server/blob/fa46d4c43a9a23ff2f70acf92c14e6cb28955664/server/upload-file.c#L3024) · [Go 路由](https://github.com/llwsb001/seafile-server/blob/47c0a8c/fileserver/fileserver.go#L350)

| 入口 | 方法 | 调用方与当前覆盖 |
| --- | --- | --- |
| `/protocol-version`、`/repo/<repo>/commit/HEAD`、`/repo/<repo>/commit/<oid>` | GET，提交入口也支持 PUT | 桌面客户端协议协商与提交同步。v7 基线覆盖 GET。 |
| `/repo/<repo>/permission-check/`、`/repo/<repo>/quota-check/` | GET | 桌面客户端的读写权限和上传前配额检查。 |
| `/repo/<repo>/block/<oid>`、`/repo/<repo>/fs-id-list/`、`/repo/head-commits-multi` | GET 或 PUT 块，GET 对象 ID 列表，POST 批量 head | 桌面客户端获取与传送文件对象。 |
| `/repo/<repo>/check-fs`、`check-blocks`、`pack-fs`、`recv-fs` | POST | 桌面客户端判断对象是否存在并传送 FS 对象。 |
| `/repo/<repo>/jwt-token`、`/repo/<repo>/block-map/<oid>`、`/accessible-repos` | GET | 桌面客户端请求通知凭证，SeaDrive 查询块和可访问的库。 |
| `/files/<token>/<name>`、`/blks/<token>/<oid>`、`/repos/<repo>/files/<path>` | GET | Seahub 与浏览器的下载、预览和文件访问。 |
| `/zip/<token>`、`/f/<token>` | GET | 浏览器的 ZIP 与文件分享链接下载。 |
| `/upload-api/<token>`、`/upload-aj/<token>`、`/update-api/<token>`、`/update-aj/<token>` | POST | Seahub、浏览器和 API 客户端的上传与更新。 |
| `/upload-blks-api/<token>`、`/upload-raw-blks-api/<token>` | POST | 客户端的分块上传。 |
| `/update-blks-api/<token>`、`/upload_progress`、`/idx_progress` | POST 更新块，GET 查询进度 | C 注册的块更新和进度入口，当前 Go 待接入。 |
