# Linux SQLite 发行性能与持续运行验收

在同一台原生 Linux 主机上，用两套独立 SQLite 副本比较锁定 C 与已安装的 Go 发行候选。每次启动真实 Seahub、Redis、通知进程和两个锁定桌面 daemon。Go 通过候选安装树的 `seafile-sqlite` 启动，并比对 `/proc/<pid>/exe` 指向的实际文件。两组使用同一个通知进程版本，保留 [v7 的运行依赖和版本锁](../v7/README.md#真实-seahub-与双客户端切换)。

测试使用回环端口 `6379`、`8000`、`8082` 和 `8083`。运行时由 `PYTHONPATH` 提供锁定版 `pysearpc`、服务端 Python 和 Seahub 依赖，由动态库搜索路径提供 C 和客户端依赖。`--seahub-db` 可传同一个已完成迁移的 SQLite 模板。测量前保存 CPU 配额和亲和性、内存限制、磁盘和文件系统信息，固定后台负载和 Python 依赖。测试进程须对本机 `/proc` 和独立临时测试目录有相应权限。

## 基线与冻结门槛

先只运行 C。每组进行一次预热，然后执行 3 轮。每轮持续至少 180 秒并完成至少两次完整负载。保留 JSON 原始报告及 SHA-256。根据 C 数据决定 Go 的允许偏差，在测量 Go 之前评审并冻结 `limits.json`。小规模调试可用 `--smoke`，其报告不能作为冻结基线。

```sh
uv run --python "$SEAHUB_PYTHON" --script tests/check_sqlite_release_load.py \
  --mode baseline --fixtures fixtures/v7 --baseline "$C_CORE" \
  --client "$SEAFILE_SYNC_CLIENT_BIN" --notification "$NOTIFICATION_BIN" \
  --seahub "$SEAHUB_DIR" --seahub-python "$SEAHUB_PYTHON" --report "$C_REPORT"
sha256sum "$C_REPORT"
```

`limits.json` 的字段 `c_report_sha256` 引用已评审的 C 报告。`metrics` 使用下表全部指标名作为键，并按表填入门槛字段和数字。比率的分母来自对应 C 分位数，绝对上限使用所列单位。只有阈值和同一参考数据一起归档，后续才能复验同一门槛。

| 指标键 | 门槛字段 | 核对内容 |
| --- | --- | --- |
| `web_upload_ms`、`web_download_ms` | `max_p95_ratio` | 通过真实 Seahub 签发链接后，24 MiB HTTP 传输的延迟，分别比较上传和下载。 |
| `web_upload_mib_per_s`、`web_download_mib_per_s` | `min_p50_ratio` | 对应传输的 MiB/s。 |
| `sync_batch_ms` | `max_p95_ratio` | 两个桌面客户端同时创建共 64 个 4 KiB 文件，计时至两端内容收敛。 |
| `sync_batch_mib_per_s` | `min_p50_ratio` | 每批实际新增内容 MiB 除以两端收敛秒数。 |
| `virtual_convergence_ms` | `max_p95_ratio` | 从写入虚拟库到内容、原库、`VirtualRepo.base_commit` 汇合，且 Go 对应队列排空。 |
| `runtime_rss_mib` | `max_p95_ratio`、`max` | C 单进程或 Go controller、核心和 HTTP 服务同时采样的 RSS 之和。`max` 是采样峰值 MiB。另记录各进程 `VmHWM`。 |
| `sqlite_lock_ms` | `max` | 探针等待写锁释放的 p95 毫秒值。每 500 ms 用 Linux `F_GETLK` 检查 SQLite 主文件及 WAL 共享内存的写锁，探针不加锁。 |
| `sqlite_busy_rate` | `max` | 探针 250 ms 内仍观察到 SQLite 写锁的比例。 |
| `go_queue_depth` | `max` | 每 50 ms 读取 `GoFileWriteQueue` 记录数并计算采样峰值。C 使用虚拟库投影收敛验收。 |

## 交替运行 C 与 Go

Go 使用发行步骤已安装的版本目录，例如 `/srv/seafile/seafile-server-go-<version>`。基准将已校验的 `seafile/bin` 复制到临时版本目录，临时 PID、socket 和日志由新启动的服务写入。提供构建时发布的归档 SHA-256，脚本核对归档、安装目录的构建记录、文件摘要及运行路径。普通报告须对应实际安装所用归档。

```sh
uv run --python "$SEAHUB_PYTHON" --script tests/check_sqlite_release_load.py \
  --mode compare --fixtures fixtures/v7 --baseline "$C_CORE" \
  --client "$SEAFILE_SYNC_CLIENT_BIN" --notification "$NOTIFICATION_BIN" \
  --seahub "$SEAHUB_DIR" --seahub-python "$SEAHUB_PYTHON" \
  --go-install "$GO_INSTALL_DIR" --archive "$GO_ARCHIVE" --archive-sha256 "$GO_ARCHIVE_SHA256" \
  --c-report "$C_REPORT" --limits "$LIMITS_JSON" --report "$COMPARISON_REPORT"
```

每轮交替采用 C → Go 或 Go → C 顺序，使用独立数据副本。报告记录原始延迟、吞吐、RSS、锁探针时序、队列深度和各项 p50、p95、最大值。Go 同时对照冻结 C 报告和本次 C 样本，两组门槛均须通过。任一门槛失败，程序保存报告后返回非零。

每轮核对真实 Web 下载的 SHA-256、删除路径、两个客户端的完整同步树、更新后的 head 和统计。验证无权限账户和无效同步令牌被拒绝。虚拟文件写入核对原库路径、视图和下载摘要，Go 停服前检查队列排空。所有服务退出后检查 SQLite 完整性。脚本报告观测到的候选归档 SHA-256，候选变化后应对新的候选重新运行对照。

## Go 独立持续负载

使用 `--mode go-only` 从校验后的 Go 归档启动服务，通知进程也来自同一归档。运行器预热后执行三轮，每轮至少 180 秒且至少有两次完整负载。每轮排空队列并停止服务，验证 SQLite 完整性和安装版 fsck，再从同一数据启动并验证已有文件和新增量同步。省略周期性的 SQLite 队列读取，记录虚拟库收敛和排空检查点的队列样本及观测峰值。

```sh
uv run --python "$SEAHUB_PYTHON" --script tests/check_sqlite_release_load.py \
  --mode go-only --fixtures fixtures/v7 --client "$SEAFILE_SYNC_CLIENT_BIN" \
  --seahub "$SEAHUB_DIR" --seahub-python "$SEAHUB_PYTHON" \
  --go-install "$GO_INSTALL_DIR" --archive "$GO_ARCHIVE" --archive-sha256 "$GO_ARCHIVE_SHA256" \
  --report "$GO_REPORT"
```

在 amd64 原生 Linux 上用锁定依赖复跑时，设置 `SQLITE_CI_GO_LOAD=1` 执行 `bash ci/test-sqlite-release.sh "$OUTPUT_DIRECTORY"`。该命令构建一次归档，随后复用同一归档执行 Go 负载和 v9 安装回放。Go 独立结果保留在 `go-load.json` 和 `go-load.log`。三轮报告按现有发行门槛单独记录。
