# Baseline 报告：C 服务端 + sqlite3 + C fileserver

## 结果

```
117 passed, 3 warnings in 234.19s
```

命令：

```bash
PYTHONPATH=$PWD:$PYTHONPATH LD_LIBRARY_PATH=/usr/local/lib:$LD_LIBRARY_PATH \
  python3 ci/run_sqlite_tests.py
```

## 环境

- Ubuntu 22.04，4 核 / 7G，无 docker，全部源码编译到 `/usr/local`
- seafile-server `6b132486` + fork 分支 `baseline/sqlite`（363b0d71）
- libsearpc 3.1.0、ccnet-server 6.0.1、libevhtp（haiwen fork，关 SSL）、hiredis 1.6.0
- python3.10 跑 pytest，`pysearpc` 来自 libsearpc 安装

## 三个必须记下的坑

1. **ccnet 的 `my_bool`**：ccnet-db.c 用了 MySQL 8 已删除的 `my_bool`。sqlite 基线用隐藏 `mysqlclient.pc` 的办法绕开，代价是二进制不含 MySQL 支持。
2. **libevhtp 与 OpenSSL 3**：`evhtp_ssl_sess_t` 是不完整类型，编不过；只能 `-DEVHTP_DISABLE_SSL=ON`，因此基线只有 HTTP。
3. **serverctl 的 sqlite 配置是半成品**：`add_seafile_sqlite_db_conf()` 只写了空 `[database]`，C 端读不到 `type` 就启动失败。补 `type = sqlite` 后一切正常（已在 fork 里修）。

## 覆盖范围与边界

- 覆盖：库操作、文件增删改、目录列表、上传（含大文件）、GC、群组、分享权限、回收站、用户管理、密码与加密库。
- 未覆盖：Go fileserver（需 MySQL）、HTTPS、Seahub Web 层、真实客户端同步（属第 3 层测试）。
- 上游 CI 的 `main()` 只有 mysql 分支，sqlite 路径在 2026-11 的上游代码里处于"能跑但要补配置"的状态。

## 环境可重建（已验证）

容器随时回收，`/usr/local` 和 apt 状态都会丢。因此所有自建产物装在 `~/opt/seafile-baseline`：

- `scripts/bootstrap.sh` 从 `~/seafile-src` 里的 pinned 源码（缺了就按 hash 拉）重新编译 5 个组件，产出 prefix。
- `scripts/env.sh` 只把 `prefix/bin`、`prefix/lib`、`prefix/lib/python3.12/site-packages` 加进环境。

验证方式：换一个全新空 prefix（`/tmp/bs-test/prefix`），只用 `PATH=prefix/bin:/opt/go/bin:/usr/bin:/bin` 和 `LD_LIBRARY_PATH=prefix/lib` 重跑，结果仍是 **117 passed**。说明 C 部分对 `/usr/local` 没有任何隐藏依赖。

仍然需要 root 的只有 apt 系统库（glib、valac、libevent 等）；`scripts/cache-debs.sh` 可把它们缓存到 `~/opt/seafile-debs` 供离线恢复。
