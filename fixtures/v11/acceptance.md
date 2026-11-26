# SQLite 剩余兼容项验收记录

本轮 Go 组合候选为 `67853956c000d072010234aaef7f59a67749a2d9`，核心回放入口为兼容仓库 `cec340334476a228ea613ebaf7a3337240fc71f0`。锁定 C 为 `fa46d4c43a9a23ff2f70acf92c14e6cb28955664`。另检出 Seahub 修复候选 `5111880653a2f749f483dc5cc27d6749991351ab` 做普通搜索对照。 [回放入口](README.md) · [Seahub PR](https://github.com/haiwen/seahub/pull/9782)

## 原生 arm64 定向验收

本地归档 SHA-256 为 `fdfa6ffaa062763dae04fbb92c462949a321370e74137ee232c0245f614859c5`。安装后验证归档清单和运行中的核心、fileserver、controller 路径。

| 任务 | 实测结果 |
| --- | --- |
| 29 虚拟库维护 | 私有 socket 的 9 项请求与锁定 C 一致。重启保留 2 个待合并任务。恢复 base commit 后，GC 保留仅由该提交引用的 1 块，回收无引用的 1 块。恢复投影后由 C 接管继续写。 [服务端 #112](https://github.com/llwsb001/seafile-server/pull/112) |
| 30 默认模板库 | 真实 Seahub 管理入口读到新模板库，嵌套文件摘要和空目录正确。重启保留原 ID、head 和管理员改动，锁定 C 接管后继续写。定向安装回放另覆盖失效指针和 SQLite 发布失败后的回滚与重试。 [服务端 #114](https://github.com/llwsb001/seafile-server/pull/114) |
| 31 密码建库 | 单独提交密码的 Seahub 建库返回 200，桌面客户端可写入多块文件。定向安装回放验证 6 组 v2–v4 参数和 C → Go → C 解锁。 [服务端 #113](https://github.com/llwsb001/seafile-server/pull/113) |
| 32 加密目录虚拟库 | 真实目录请求返回 200，重复请求复用原视图。缺密码、错误密码和越权请求按原契约拒绝。桌面客户端只同步选中目录，回写收敛到原库，重启后重克隆和 C 接管后继续写均通过。 [服务端 #115](https://github.com/llwsb001/seafile-server/pull/115) |
| 33 普通用户搜索 | 在冻结 C 和 Go 上，锁定 Seahub 冷缓存均复现 500。修复候选冷、热缓存均返回 200，越权返回 403，库令牌仍可用。核心分别返回 10 项，过滤后原库有 6 项，虚拟库有 5 项。两种核心的可见路径一致，各副本的排序和空结果均通过。 [Seahub #9782](https://github.com/haiwen/seahub/pull/9782) |

冻结 v1 的 41 项 RPC、加密密钥和明文摘要在本地 arm64 通过。v2–v6 使用同一发行归档通过。v7、v8 及双架构发行回放见 CI。 [历史矩阵与持续负载](https://github.com/llwsb001/seafile-compat-tests/actions/runs/45782467613) · [含本阶段回放的双架构 CI](https://github.com/llwsb001/seafile-compat-tests/actions/runs/45783273016)

## C 持续负载

原生 arm64 用现有完整负载对锁定 C 重跑两次，均在第 1 轮达到 60 秒虚拟库收敛时限。入口返回非零。C/Go 相对性能与发行门槛仍待签收。 [已有 C 基线与发行门槛](https://github.com/llwsb001/seafile-server/blob/756be3b50845d6e02770a122b7dfe8dc9951a72c/doc/go-migration-sqlite-release-acceptance.md#发行门槛)
