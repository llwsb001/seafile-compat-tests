# SQLite 负载探针对照

使用性能回放的锁定输入和独立 Linux 实例。对照脚本使用真实 Seahub 对普通库和虚拟库各发起 8 次写入。每轮使用新快照副本，记录计划和实际时点。 [性能回放](performance.md)

```sh
uv run --python "$SEAHUB_PYTHON" --script tests/check_sqlite_release_probes.py \
  --mode c --fixtures fixtures/v7 --baseline "$C_CORE" \
  --client "$SEAFILE_SYNC_CLIENT_BIN" --notification "$NOTIFICATION_BIN" \
  --seahub "$SEAHUB_DIR" --seahub-python "$SEAHUB_PYTHON" --output "$C_PROBE_OUTPUT"

uv run --python "$SEAHUB_PYTHON" --script tests/check_sqlite_release_probes.py \
  --mode go --fixtures fixtures/v7 --client "$SEAFILE_SYNC_CLIENT_BIN" \
  --notification "$NOTIFICATION_BIN" --seahub "$SEAHUB_DIR" --seahub-python "$SEAHUB_PYTHON" \
  --go-install "$GO_INSTALL_DIR" --archive "$GO_ARCHIVE" \
  --archive-sha256 "$GO_ARCHIVE_SHA256" --output "$GO_PROBE_OUTPUT"
```

- C 的 A 组保留周期采样及在线 SQL，B 组关闭周期采样，C 组再把测试发起的 SQLite 查询移到停写后。三组沿用同一写入计划和计划内的轮询 RPC。
- Go 保留 RSS、被动锁采样和业务断言，交替开启和关闭采样线程的队列查询。两组的在线 head 和统计观察均省略队列查询，收敛和停服检查均验证队列。每组执行三次。两种模式均在回滚日志和 WAL 副本用另一个进程校准 `F_GETLK`。
- 脚本保存每轮写入、SQLite 与 RPC 观察、服务日志、停服后的 head 和统计、虚拟库投影、文件树及完整性检查结果。任一轮的数据断言失败时，保留所有尝试并返回非零。

## 首次原生 arm64 结果

C 的首次 A/B/C 对照各通过 3 次。增加停服后文件树检查复跑 C 时，A 组 2/3，B、C 各 3/3。A 的失败轮次收到 8 次普通库写入确认，停服时仍只统计到 7 个文件，统计 head 落后。该轮未记录 SQLite 锁错误。短负载各组未重现历史持续负载的 C 锁冲突，现有证据无法归因。

Go 在在线断言省略队列查询后重跑，开启和关闭周期队列采样的两组各通过 3 次。两种日志模式都只在独立写事务持锁时报告忙。Go 持续负载关闭周期队列查询，继续在收敛和排空时核对队列。C/Go 相对性能继续使用完整基线和现有签收条件。
