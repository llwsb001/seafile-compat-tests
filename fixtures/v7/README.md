# SQLite v7 HTTP 对拍

v7 使用清单锁定的 C 提交与 v2 种子摘要。回放把数据库和对象复制到两个独立目录，给每次启动分配不同的本地 HTTP 端口与 Unix socket。C 基线启动自身 HTTP。Go 待测端先启动 Go 核心，再通过同一 socket 启动独立的 Go fileserver。两端均以 `GET /protocol-version` 返回版本 2 为 HTTP 就绪条件。

`baseline` 场景协商协议版本，为合成用户签发同步令牌，通过 HTTP 读取库 head 与提交对象，并在重启及 C 接管后用同一令牌重读。输出核对 SQLite 的令牌与分支记录、HTTP 状态、选定响应头、JSON 和提交对象 SHA-256。冻结响应以符号表示令牌和捕获的对象 ID。

`virtual-file-rpc` 通过现有 Searpc 接口回放嵌套共享目录的空文件、建目录、递归建目录、改名、移动和删除，并检查普通源库写入如何同步到虚拟视图。两个案例共 46 步，覆盖从父视图继承的写权限、同源视图、相邻路径、虚拟库映射及 C 接管后继续写入。创建和删除后的大小、文件数与当前 head 归属由 Go 侧按确定值验收，C 的大小更新在线程池中调度，同一变更后的采样时点会得到旧统计。

`auth` 场景覆盖同步请求的账号和库绑定、个人与群组权限优先级、虚拟库继承、公开与云模式、原库只读状态。通过核心 RPC 实时改动分享和撤销设备，再验证独立 fileserver 的下一次请求、重启以及 C 接管。设备撤销同时核对 SQLite 中的令牌及设备记录。单令牌和按账号撤销的已知 C SQLite 差异见 v5。 [v5 令牌样本](../v5/sync-tokens.json)

Web 令牌场景验证用途、过期及重启。八个客户端同时请求单次下载令牌，预期一份成功的文件响应和七次拒绝。加密场景检查账号独立的解锁状态、取消解锁后的下一次请求和重启后的密钥状态，成功响应核对合成文件的明文摘要。 [v5 加密样本](../v5/encryption.json)

`download` 先用 C RPC 在副本中创建普通文件、虚拟库和加密库，再回放 `/files`、`/blks` 和 `/repos/<repo>/files/<path>`。共 57 步，覆盖 GET、HEAD、条件请求、UTF-8 文件名、空文件、跨两个 8 MiB 分块的 Range、锁定及解锁后的加密文件。回放器在 `127.0.0.1:8000` 模拟 Seahub 的 `check-access`，核对内部 JWT、库、路径、操作、令牌或 Cookie。运行该组或 `all` 时，此端口须空闲。

下载场景冻结八步响应头差异。Go 的链接令牌 Range 返回 `attachment`，304 省略 `Content-Length`。块响应使用统一编码的附件名、`application/octet-stream` 和 `nosniff`。路径接口的纯文本错误带 UTF-8 字符集和 `nosniff`。这些步骤的状态及内容摘要按相同预期校验。

`zip` 场景通过现有 Python Searpc 请求签发 ZIP 令牌、轮询进度并取消，再通过真实 HTTP 下载 `/zip/<token>` 或请求 `/f/<token>/`。共 88 步，覆盖目录、多选重名、空目录、UTF-8 和 Windows GBK 文件名、加密库、大小限制、取消、短期令牌、无权限及过期分享链接。逐项校验归档路径和文件摘要，并核对 HTTP 长度等于实际 ZIP 长度。`/f` 使用相同的本地 Seahub 模拟服务核对内网 JWT 和 Cookie。

Linux 测试容器的 C ZIP 可用原始 UTF-8 字节记录名称。回放在 ZIP 未设置 UTF-8 标志时按场景指定的编码读取。分享链接的 304 仍按 Go 省略 `Content-Length` 的已有预期验证。 [锁定 Seahub 的 ZIP 准备](https://github.com/haiwen/seahub/blob/62ab79b210c45c77c32f3fc0d7eeaf68c710f5ab/seahub/api2/endpoints/zip_task.py) · [进度及取消调用](https://github.com/haiwen/seahub/blob/62ab79b210c45c77c32f3fc0d7eeaf68c710f5ab/frontend/src/components/dialog/zip-download-dialog.js)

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

## 文件对象接管

`make test-fileserver-objects` 在临时目录生成普通库和加密库，使用锁定的 C 基线加载 Go 写出的提交链和目录。C 通过 HTTP 返回两个文件块、普通文件和空文件，回放校验块 ID 并用 OpenSSL 解密合成数据里的加密块。Go 对象测试也会分别复算文件和目录的 ID。

在运行锁定 C 二进制的 Linux 环境准备 OpenSSL，并将 `SEAFILE_TARGET_OBJECT_TEST_BIN` 设为绝对路径。用包含 `TestSQLiteWriteFileObjects` 的服务端代码构建样本生成器。

```sh
go -C "$SEAFILE_SERVER_DIR/fileserver" test -c -o "$SEAFILE_TARGET_OBJECT_TEST_BIN" .
make test-fileserver-objects FIXTURES_DIR=fixtures/v7 \
  SEAFILE_SERVER_DIR="$SEAFILE_SERVER_DIR" SEAFILE_BASELINE_BIN="$SEAFILE_BASELINE_BIN" \
  SEAFILE_TARGET_OBJECT_TEST_BIN="$SEAFILE_TARGET_OBJECT_TEST_BIN"
```

## 场景格式

每个 `<场景组>.json` 定义 `profiles`，各 profile 选择 v2 `snapshot` 并提供 `steps`。可选的 `c_setup`、`after_restart`、`after_c_handoff` 分别在 C 准备阶段、待测实现重启后、同数据的 C 接管阶段运行。所有阶段共用当前副本和捕获的符号。可通过 `management` 和 `share_writes` 为 Go 核心打开对应 RPC。

`seed` 可按 v5 格式补充合成 SQLite 记录。`archive` 可为两份快照导入已有归档，其中 `path` 相对于 `fixtures/`，解包前校验 `sha256`。`config` 按配置节和键覆盖应用设置，运行器设置每次启动使用的 HTTP 地址、端口及 fileserver 模式。

`go_inspect` 可为 Go 增加需独立核对的 SQLite 观察。用 `await_sqlite` 等待查询结果并在 `go_expected.sqlite` 声明准确预期。

每个步骤有唯一名称，包含一组 `rpc` 参数或一个 `http` 请求。HTTP 需写明 `method`、`path`，可给出 `query` 和 `headers`。请求体可用 `json`、UTF-8 文本 `body` 或二进制 `body_base64` 表示。`response_headers` 选取响应头。`response: "json"` 比较 JSON 结构，默认 `bytes` 流式计算响应长度和 SHA-256。路径中的 `{符号}` 作为 URL 片段编码，其他字段使用整值 `$符号`。

`wait_seconds` 指定请求前等待的时间。`concurrency` 指定从独立连接同时发出同一 HTTP 请求的次数，多个结果排序后比较。

`response: "status"` 比较状态和指定的响应头。`pack-fs` 逐帧校验 40 字节 ID、4 字节大端长度和载荷摘要。`sort_json_by` 对返回顺序未固定的 JSON 列表按指定字段排序。profile 的 `notification` 开启通知配置，`notification-jwt` 校验签名、账号、库 ID 和 72 小时有效期。

`inputs` 在各数据副本生成由 UTF-8 文本及重复次数组成的合成文件，并把文件路径存为同名符号，可用于 `c_setup` 的 RPC 参数。`seahub` 声明内部鉴权请求和对应响应，未匹配的有效内部请求返回 403。`response_http_dates` 将选定响应头中的有效 UTC 时间校验后替换为固定标记。

`capture` 可给 RPC 的 `ret` 或单个 HTTP JSON 响应字段取别名。用 `capture_key` 指定 HTTP 字段，用 `capture_pattern` 校验捕获值。`inspect` 使用 v5 的只读 SQLite 查询格式。已有 C 差异可用 `go_expected` 覆盖该步的完整 `http`、`rpc` 或 `sqlite` 观察项。C 冻结响应仍须独立通过。 [v5 样本格式](../v5/README.md)

`rpc` 参数中的 `{"json": ...}` 在替换符号后编码为 Searpc 字符串。`zip_progress` 通过 Python 客户端读取进度，`readiness: "ready"` 可轮询至就绪或失败。`response: "zip"` 验证 ZIP 目录和文件内容，可用 `zip_encoding` 指定无 UTF-8 标志的文件名编码。

## 桌面同步读取

`SCENARIO_SET=sync-read` 对拍批量与单库 head、完整与增量 FS 对象、对象帧、缺失对象、加密块、`block-map`、可访问库和通知 JWT。加密文件来自锁定的 v5 合成归档。

真实客户端验收使用 `versions.lock` 锁定的 `seaf-daemon`。在可绑定本地 `8082` 的隔离 Linux 环境准备客户端和服务二进制。回放从零克隆加密库，用 C 写入一个新的文件，再用同一客户端的数据目录和 Go fileserver 完成增量下载。两次都校验检出文件的明文 SHA-256。 [客户端版本](../../versions.lock)

```sh
make test-fileserver-sync-client FIXTURES_DIR=fixtures/v7 \
  SEAFILE_SERVER_DIR="$SEAFILE_SERVER_DIR" SEAFILE_BASELINE_BIN="$SEAFILE_BASELINE_BIN" \
  SEAFILE_TARGET_CORE_BIN="$SEAFILE_TARGET_CORE_BIN" \
  SEAFILE_TARGET_FILESERVER_BIN="$SEAFILE_TARGET_FILESERVER_BIN" \
  SEAFILE_SYNC_CLIENT_BIN="$SEAFILE_SYNC_CLIENT_BIN"
```

## 桌面同步写入

`SCENARIO_SET=sync-write` 从同一个空库 head 开始重放两个分支。上传包来自锁定 C 二进制在独立 v2 副本中写入的合成文件。回放核对中断后暂存的对象、缺块和缺父提交响应、重启后的重试、首次快进，以及第二个分支的合并提交和两个父引用。同名冲突用 UTC 比对副本名称，核对两个文件的对象 ID。最后启动 C 接管，读取文件及其数据块。

`make test-fileserver-sync-two-clients` 使用同一组真实客户端验收参数。两个独立客户端从同一空库克隆，离线各写一个文件，然后连回 Go。两端须检出相同的两份文件。C 接管 Go 的 SQLite 和对象目录后，再通过 C HTTP 下载并校验内容 SHA-256。

## HTTP 写入通知

`make test-fileserver-notification` 启动 Go 核心、Go fileserver 和两个真实的 notification-server。回放用经过 JWT 认证的 WebSocket 订阅库，再通过 multipart 上传和同步 HTTP 发布分支。它核对进程内 `pop_event`、转发到真实 `/events` 的 JWT、HTTP 响应和 WebSocket 推送。同步合并先推第二父提交，再推合并后的 head。

首次建库、对象落盘失败和 SQLite 回滚各自应无事件。用另一进程的不同签名密钥验证 `/events` 返回 400，文件写入仍成功，进程内队列收到新 head，fileserver 日志记录失败。运行器从 v2 复制 SQLite 群组库，并通过 `NOTIFICATION_SERVER_SQLITE_GROUP_DB` 传给通知进程。用 `uv` 安装脚本内锁定的 WebSocket 客户端依赖。

```sh
go -C "$SEAFILE_SERVER_DIR/notification-server" build -o "$SEAFILE_NOTIFICATION_SERVER_BIN" .
make test-fileserver-notification FIXTURES_DIR=fixtures/v7 \
  SEAFILE_SERVER_DIR="$SEAFILE_SERVER_DIR" SEAFILE_TARGET_CORE_BIN="$SEAFILE_TARGET_CORE_BIN" \
  SEAFILE_TARGET_FILESERVER_BIN="$SEAFILE_TARGET_FILESERVER_BIN" \
  SEAFILE_NOTIFICATION_SERVER_BIN="$SEAFILE_NOTIFICATION_SERVER_BIN"
```

## 真实 Seahub 与双客户端切换

`make test-fileserver-seahub-clients` 创建临时 SQLite 实例和两套客户端目录。真实 Seahub 先连接锁定 C 核心并上传文件，随后连接 Go 核心及独立 fileserver。锁定客户端从 Seahub 获取各自的设备令牌和克隆信息，验证 WebSocket、双向增量、同名冲突、断线重连，以及通过 Seahub 撤销和重新签发一个设备的同步令牌。

回放重启 Go，检查主分支和统计，再让 C 接管同一份 SQLite 与对象目录。C 验证此前所有文件、继续接收 Web 和桌面写入，并更新 `RepoSize` 和 `RepoFileCount`。每阶段输出一次约 12 MiB 传输的耗时、吞吐和 HTTP 进程 RSS。 [客户端与 Seahub 版本](../../versions.lock) · [回放记录](../../results/sqlite-v7-seahub-clients.md)

在隔离的 Linux 环境运行。脚本使用回环端口 `6379`、`8000`、`8082`、`8083`，需要 Redis、时区数据、支持 WebSocket 的锁定 `seaf-daemon`、锁定 C 及 Go 核心、Go fileserver 和支持 SQLite 群组库的 Go notification-server。让 `PYTHONPATH` 包含锁定的 `pysearpc`，动态库搜索路径包含 C 和客户端依赖。Seahub 使用 Python 3.12.12 和本目录的依赖锁定文件，安装 LDAP、SASL、MySQL 客户端及 Cairo 对应的系统库。

```sh
uv pip sync --python "$SEAHUB_PYTHON" --target "$SEAHUB_DEPS" fixtures/v7/seahub-requirements.lock

make test-fileserver-seahub-clients FIXTURES_DIR=fixtures/v7 \
  SEAHUB_DIR="$SEAHUB_DIR" SEAHUB_PYTHON="$SEAHUB_PYTHON" SEAHUB_DEPS="$SEAHUB_DEPS" \
  SEAFILE_SERVER_DIR="$SEAFILE_SERVER_DIR" SEAFILE_BASELINE_BIN="$SEAFILE_BASELINE_BIN" \
  SEAFILE_TARGET_CORE_BIN="$SEAFILE_TARGET_CORE_BIN" SEAFILE_TARGET_FILESERVER_BIN="$SEAFILE_TARGET_FILESERVER_BIN" \
  SEAFILE_NOTIFICATION_SERVER_BIN="$SEAFILE_NOTIFICATION_SERVER_BIN" SEAFILE_SYNC_CLIENT_BIN="$SEAFILE_SYNC_CLIENT_BIN"
```

回放默认运行 Seahub 的 Django SQLite 迁移。`SEAHUB_SQLITE_TEMPLATE` 可指定已迁移的测试数据库，脚本将它备份到临时目录后使用。

## 路由与调用方

下表按 C 和当前 Go 的实际注册入口归类。方法列给出对应调用方的主要请求方向。每项的状态码及响应由后续场景逐步冻结。 [C 同步入口](https://github.com/llwsb001/seafile-server/blob/fa46d4c43a9a23ff2f70acf92c14e6cb28955664/server/http-server.c#L3084) · [C 文件下载](https://github.com/llwsb001/seafile-server/blob/fa46d4c43a9a23ff2f70acf92c14e6cb28955664/server/access-file.c#L2405) · [C 文件上传](https://github.com/llwsb001/seafile-server/blob/fa46d4c43a9a23ff2f70acf92c14e6cb28955664/server/upload-file.c#L3024) · [Go 路由](https://github.com/llwsb001/seafile-server/blob/47c0a8c/fileserver/fileserver.go#L350)

| 入口 | 方法 | 调用方与当前覆盖 |
| --- | --- | --- |
| `/protocol-version`、`/repo/<repo>/commit/HEAD`、`/repo/<repo>/commit/<oid>` | GET，提交入口也支持 PUT | 桌面客户端协议协商与提交同步。v7 基线覆盖 GET。 |
| `/repo/<repo>/permission-check/`、`/repo/<repo>/quota-check/` | GET | 桌面客户端的读写权限和上传前配额检查。v7 鉴权覆盖权限检查。 |
| `/repo/<repo>/block/<oid>`、`/repo/<repo>/fs-id-list/`、`/repo/head-commits-multi` | GET 或 PUT 块，GET 对象 ID 列表，POST 批量 head | 桌面客户端获取与传送文件对象。 |
| `/repo/<repo>/check-fs`、`check-blocks`、`pack-fs`、`recv-fs` | POST | 桌面客户端判断对象是否存在并传送 FS 对象。 |
| `/repo/<repo>/jwt-token`、`/repo/<repo>/block-map/<oid>`、`/accessible-repos` | GET | 桌面客户端请求通知凭证，SeaDrive 查询块和可访问的库。 |
| `/files/<token>/<name>`、`/blks/<token>/<oid>`、`/repos/<repo>/files/<path>` | GET | Seahub 与浏览器的下载、预览和文件访问。v7 鉴权覆盖下载令牌及解密。 |
| `/zip/<token>`、`/f/<token>` | GET | 浏览器的 ZIP 与文件分享链接下载。 |
| `/upload-api/<token>`、`/upload-aj/<token>`、`/update-api/<token>`、`/update-aj/<token>` | POST | Seahub、浏览器和 API 客户端的上传与更新。 |
| `/upload-blks-api/<token>`、`/upload-raw-blks-api/<token>` | POST | 客户端的分块上传。 |
| `/update-blks-api/<token>`、`/upload_progress`、`/idx_progress` | POST 更新块，GET 查询进度 | C 注册的块更新和进度入口，当前 Go 待接入。 |

`virtual-write` 通过目录计数 RPC 比对 C 与 Go 的实际文件树，再用 `go_inspect` 检查 Go 持久化的大小、文件数与当前 head。锁定 C 的后台统计可能在 SQLite 提交碰到写锁后保留旧缓存，目录计数从对象树直接读取。
