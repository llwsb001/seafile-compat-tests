# SQLite v7 真实 Seahub 与双客户端回退记录

2026-11-26 在 Linux ARM64 Docker 中运行 `make test-fileserver-seahub-clients`，使用全新迁移的 Seahub SQLite，固定客户端、通知进程和服务端二进制。核心与独立 fileserver 使用同一份 SQLite 和对象目录，客户端和 Seahub 在切换期间保留各自的数据目录。 [复现命令](../fixtures/v7/README.md#真实-seahub-与双客户端切换)

| 组件 | 提交或版本 |
| --- | --- |
| C 基线 | `fa46d4c43a9a23ff2f70acf92c14e6cb28955664` |
| Go 核心和 fileserver | 本地组合 `cd4ace5bc1fb20a06f591d152ba751da15d35c0e` |
| Go notification-server | `e83f6a9ec925ee5319f99943c61eaa324a7ed585` |
| Seahub | `62ab79b210c45c77c32f3fc0d7eeaf68c710f5ab` |
| 桌面 daemon | `5826a1330038420204ddde57973f575cff9184ea`，构建启用 WebSocket |
| Python、Django | `3.12.12`、`5.2.19` |

- C 由真实 Seahub 完成登录、上传和下载。Go 读取同一 C head 和内容，也能通过 Seahub 上传。
- 两个客户端使用独立的 Seahub 设备令牌克隆并接入 WebSocket。两端双向增量收敛。同名离线修改在两端保留原文件和冲突副本，内容逐字节一致。一个客户端离线时另一个继续上传，重新连接后补齐文件。
- Seahub 撤销一个设备，旧同步令牌在 Go 和后续 C 接管中都返回 403。另一个客户端保持访问。被撤销的客户端用 `download-info` 取得新令牌，调用 `seafile_set_repo_token` 后恢复上传。
- Go 重启保持主分支。C 接管同一 head 后通过 Seahub 读取此前所有文件、继续上传，两个客户端积累的历史也能继续同步。最终统计与最新 head 对齐，记录 10 个文件和 37,748,979 字节。

## 单次本地传输

每阶段上传与下载一份约 12 MiB 的合成文件。吞吐计入 HTTP 对象传输，令牌获取在计时前完成。RSS 取处理 HTTP 的 PID。C 的核心与 HTTP 在同一个 PID，Go 采样独立 fileserver。

| 阶段 | 上传 MiB/s | 下载 MiB/s | 下载耗时 ms | HTTP 进程 RSS MiB |
| --- | ---: | ---: | ---: | ---: |
| C 初始 | 343.26 | 2,985.86 | 4.0 | 21.7 |
| Go | 223.20 | 5,267.37 | 2.3 | 34.4 |
| C 接管 | 276.70 | 3,057.16 | 3.9 | 21.4 |

双客户端克隆耗时 0.63 秒，双向增量分别耗时 2.00 与 2.85 秒，断线后的写入和补齐耗时 4.19 秒。另一轮双向增量耗时 30.11 与 2.94 秒，客户端轮询和调度影响本地观测。
