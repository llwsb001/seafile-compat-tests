# 阶段 3 · Seahub 真实登录和授权目录浏览

## 范围与依赖

让锁定的 Seahub `62ab79b210c45c77c32f3fc0d7eeaf68c710f5ab` 在隔离数据库中完成登录，再请求目录 API。实际 RPC 客户端和基准服务来自原版 C `6b13248efe65bf743883998050197dd80839843b`。使用 v2 的授权与撤销快照、v7 的 Python 依赖锁、Python 3.12.12 和独立 Redis。使用兄弟仓库 seafile-server-rs 的原版 Docker 镜像、启动器及 MySQL 8.4 沙箱，Seahub 源码按 Git 对象导出。构建独立镜像，保留原版标签。

每个后端分别启动两个 C 副本。候选就绪后再验证第三个 Rust 副本。每个测试实例在独立网络命名空间运行，使用自己的服务、Seahub 数据和缓存。仅使用 v2 合成用户，不记录密码、登录令牌、私钥或完整 HTTP 头。

## 命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_seahub_replay.py' -v
uv run --offline --no-cache --script environments/rust/build_seahub.py
uv run --offline --no-cache --script tests/seahub_fixture.py
```

核对实际服务进程、socket、数据库和原客户端路径。管理员和普通用户通过真实登录接口取得本实例可用的凭据，核对目录 ID、条目、顺序、权限与拒绝结果。覆盖对普通库和虚拟库的访问、没有授权的访问以及撤销后的访问。精确比较同端的业务输出和副作用。冻结样本、源码检出和原版镜像保持不变。若有原版差异，逐端保留结果并说明未验证项。Web 文件传输和桌面同步在后续阶段验收。
