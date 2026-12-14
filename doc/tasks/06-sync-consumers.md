# 阶段 6 · 构建锁定的同步客户端并实测原版通知服务

## 范围与依赖

复用 C、Seahub 及其原版客户端镜像，锁定桌面端 haiwen/seafile@5826a1330038420204ddde57973f575cff9184ea 与原版 C 同提交的 notification-server。新增真实 WebSocket 订阅、发布、重连与原版交接夹具。仅由显式启用的临时配置向本地回环推送。 桌面端沿用 ci/sqlite-release-runtime.lock 的 SQLITE_RELEASE_CLIENT 完整提交。通知服务源码须来自已核验的 /opt/c-src/notification-server 或锁定提交的独立导出，核对 go.mod、go.sum、工具链及构建产物。

锁定原版 C、原 Python 客户端和安装 SQL 到 `6b13248efe65bf743883998050197dd80839843b`。按主工作树定位外部仓库。保留旧样本与原有断言，仅以当前锁定的 C 端实测结果裁决。

## 验证命令与通过条件

```sh
unset ENABLE_NOTIFICATION_SERVER INNER_NOTIFICATION_SERVER_URL JWT_PRIVATE_KEY
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
uv run --offline --no-cache --script environments/rust/build_sync_consumers.py
uv run --offline --no-cache python -B -I tests/live_notifications_fixture.py --server-repo "$SERVER_REPO"
```

在下方命令中以 SERVER_REPO 指向 Rust 主工作树。构建完成后验证进程归属、客户端 WebSocket 编译选项及产物摘要。两端独立执行真实通知服务，核对发布与接收的库和提交、关闭或重连、再次订阅与原版续写。SQLite 核心保持 SQLite，给只支持 MySQL 的伴随通知进程单独配置隔离的临时 MySQL ccnet，记录为依赖，不能判作纯 SQLite。桌面双机同步另验。 按实际服务的绑定地址和端口验证订阅与推送，断开期间与关闭通知时都应检查观测窗口。禁止暴露宿主机端口和打印签名、私钥或实际令牌。

SQLite 与 MySQL 分别从同端停写快照还原两份原版副本自比，再对照独立候选副本。核对程序、客户端、实际后端与数据归属。仅在临时隔离副本执行写入、恢复与交接，确认旧核心停服后再启动接管进程。实测只用回环和临时测试身份。

保留输入、产物和结果摘要，不输出凭据或令牌。记录未验证项和全部差异，不能仅据本项判定阶段 6 通过。
