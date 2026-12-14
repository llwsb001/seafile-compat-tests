# 阶段 6 · 用两套桌面客户端实测核心同步与断线重连

## 范围与依赖

复用同仓库已锁定的 seafile-rs-sync 镜像与 v2 输入，参考 v7 中 check_fileserver_sync_client.py 和 check_fileserver_sync_two_clients.py 的客户端生命周期。每份副本独立启动两个真实 seaf-daemon，使用原版 Python 客户端、本机回环与临时测试身份。锁定桌面端 5826a1330038420204ddde57973f575cff9184ea。原版通知服务只在明确开启时接收本场景回环发布，不能依赖 Go 私有接口。

锁定原版 C、原 Python 客户端和安装 SQL 到 `6b13248efe65bf743883998050197dd80839843b`。按主工作树定位外部仓库。保留旧样本与原有断言，仅以当前锁定的 C 端实测结果裁决。

## 验证命令与通过条件

```sh
unset ENABLE_NOTIFICATION_SERVER INNER_NOTIFICATION_SERVER_URL JWT_PRIVATE_KEY
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
uv run --offline --no-cache python -B -I tests/two_client_fixture.py --server-repo "$SERVER_REPO"
uv run --offline --no-cache python -B -I tests/two_client_fixture.py --server-repo "$SERVER_REPO" --candidate "$CANDIDATE"
```

验证两个客户端真实克隆、断开各自写入后重连、增量上传下载、相同路径并发修改与冲突文件、读者撤权后拒绝、C 接管并续写。记录客户端标识归属与临时目录、独立进程和连接、服务端实际收到的请求、最终提交和父链、客户端目录树和文件摘要、存储、各数据库与后台收敛。只在两个客户端的实际结果均吻合时通过。服务进程或订阅探针就绪不能替代真实同步。

SQLite 与 MySQL 分别从同端停写快照还原两份原版副本自比，再对照独立候选副本。核对程序、客户端、实际后端与数据归属。仅在临时隔离副本执行写入、恢复与交接，确认旧核心停服后再启动接管进程。实测只用回环和临时测试身份。

保留输入、产物和结果摘要，不输出凭据或令牌。记录未验证项和全部差异，不能仅据本项判定阶段 6 通过。
