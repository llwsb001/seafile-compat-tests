# SQLite 发行包的 WebDAV 与通知回放

使用和 Linux 容器架构一致的已解包候选、锁定 C 核心、Seahub、SeafDAV、seafobj 和桌面客户端。候选含 `seafile/bin/seafile-sqlite`，以系统 Python 执行。桌面客户端需包含 WebSocket 支持。外层回放需要 Python 的 `websocket-client==1.8.0`，Seahub 与 SeafDAV 各使用自己的 Python 依赖目录。 [版本锁](../../versions.lock) · [v7 Seahub 依赖](../v7/seahub-requirements.lock)

```sh
uv run --python "$SEAHUB_PYTHON" --script tests/check_sqlite_release_services.py \
  --fixtures fixtures/v2 --go-release "$GO_VERSION" --c-core "$C_CORE" \
  --seahub "$SEAHUB_DIR" --seahub-python "$SEAHUB_PYTHON" --seahub-db "$SEAHUB_DB" \
  --client "$SEAFILE_SYNC_CLIENT_BIN" --dav-python "$DAV_PYTHON" \
  --seahub-pythonpath "$SEAHUB_PYTHONPATH" --dav-pythonpath "$DAV_PYTHONPATH"
```

回放复制候选和 v2 样本，启动实际 Go controller、Gunicorn/SeafDAV、Seahub、通知进程和两个客户端。它验证普通账号列库、Unicode 路径的创建、覆盖与下载、只读账号写入拒绝，以及通知与 DAV 各自重启。重启前后，两条 WebSocket 都收到期望的库 ID 和提交，两个客户端都下载相同内容。最后用安装入口停 Go、启锁定 C，C 核对 Go 写入的字节并继续写入。
