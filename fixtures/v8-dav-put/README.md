# SQLite SeafDAV 文件内容覆盖

此回放用锁定 SeafDAV 的 `seaserv` 调用参数验证 SQLite `seafile_put_file`。场景先创建空文件，然后覆盖同名文件的内容。比较锁定 C 与 Go 的文件对象 ID、重复内容时的分支、重启后的读出和 C 接管后的 HTTP 下载摘要。多块样本显式配置 1 MiB 分块。

运行 C/C 需要锁定的 C 构建及 `pysearpc`。C/Go 另需要包含 PUT RPC 的 Go 核心和 Go fileserver。此目录复用 v8 运行器，单独选择样本目录即可。

```sh
make test-sqlite-lifecycle FIXTURES_DIR=fixtures/v8-dav-put SCENARIO_SET=dav-put \
  SEAFILE_TARGET_IMPL=c SEAFILE_BASELINE_BIN="$C_CORE"

make test-sqlite-lifecycle FIXTURES_DIR=fixtures/v8-dav-put SCENARIO_SET=dav-put \
  SEAFILE_TARGET_IMPL=go SEAFILE_BASELINE_BIN="$C_CORE" \
  SEAFILE_TARGET_CORE_BIN="$GO_CORE" SEAFILE_TARGET_FILESERVER_BIN="$GO_FILESERVER"
```

锁定 SeafDAV 先检查写权限，再在 PUT 结束时把 `null` 作为最后的 head 参数。两端均验证只读账号的权限查询，Go 另验证写入请求被拒绝且 head 保持不变。过期 head 场景记录 C 的合并行为，并验证 Go 拒绝覆盖当前 head。 [锁定 SeafDAV 的调用点](https://github.com/haiwen/seafdav/blob/1d29df54f8479de960500b1518fafae91c647c4b/wsgidav/seafile_dav_provider.py#L216-L255)
