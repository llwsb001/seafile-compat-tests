# 阶段 8 · 同机持续负载和接管

## 范围与依赖

按 Rust 迁移计划第 5、6 节对照锁定 C `6b13248efe65bf743883998050197dd80839843b` 与同一 Linux 发行包。SQLite 和 MySQL 8.4 分开运行，先从同一份停写样本还原两份 C 副本，再还原另一份给候选。复用[桌面与通知服务](06-two-client-fixture.md)、[真实 Seahub](06-seahub-live-download.md)、原版客户端及隔离运行器。确认程序、socket、端口、服务、数据库和归档摘要。所有写入都只在独立的临时实例中进行。只对隔离回环启用原版通知服务。

沿用 [v9 工作量](../../fixtures/v9/performance.md)中的 24 MiB 网页上传与下载、64 个 4 KiB 同步小文件、虚拟库写回及双机收敛，记录延迟、吞吐、核心与消费者常驻内存和数据库锁等待。保留原始样本和同机 C 对照。Go 专有的写入队列与性能门槛不作为 Rust 的判据。结果只代表本次的主机、镜像和配置。

## 验收入口

```sh
unset ENABLE_NOTIFICATION_SERVER INNER_NOTIFICATION_SERVER_URL JWT_PRIVATE_KEY
uv run --offline --no-cache python -B -I tests/release_load_fixture.py --server-repo "$SERVER_REPO" --output "$OUT" --report "$REPORT"
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_release_load*.py'
```

`SERVER_REPO` 为 Rust 主工作树，`OUT` 为核心发行包与清单所在目录。允许用 `--backend sqlite` 或 `--backend mysql` 单独验证，`--smoke` 只用于调试。正式测量前先预热，每端各轮至少 180 秒并完成至少两次完整负载，保留三轮结果。记录 CPU、内存和磁盘环境，测量时与其他批量场景错开。

比较客户端树和文件摘要、权限拒绝、库 head、统计和虚拟库两侧文件。每轮停写后确认旧核心退出，以原 C 对最新副本检查并续写，再核对同步结果。不能把性能样本代替业务校验。失败时保留已完成步骤，不将短跑记为正式通过。

## 观测时点

初始探针在原路径首次出现新文件时立即从另一进程查询主分支和虚拟库基准。SQLite 的 C 副本多次在此处超时。锁定 C 的 `server/virtual-repo.c:951–968` 先更新原库目录，再执行 `594–601` 的基准更新，后者未检查写入结果。一次超时的原版日志同时有两条数据库锁冲突。不能确认具体哪一条语句与探针竞争。

调整后，两个后端的所有副本都先用原客户端查原库路径。首次读到目标文件 ID 时记录可见耗时。至少间隔 50 毫秒再读到同一文件 ID 后才在一条只读 SQL 内核对映射。若文件消失则重新确认连续可见。总耗时从虚拟上传前开始，包含额外的观测间隔，以原库 head 与基准一致为止。预热和测量都检查两个时点。保留原来的 90 秒超时、逐文件读回、摘要及接管断言，不修改 C、Rust 或数据库配置。两端均从头复测。

## 结果

待确认。
