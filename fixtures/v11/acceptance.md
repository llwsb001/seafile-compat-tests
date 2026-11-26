# SQLite 剩余兼容项验收记录

本轮 Go 组合候选为 `67853956c000d072010234aaef7f59a67749a2d9`，核心回放入口为兼容仓库 `cec340334476a228ea613ebaf7a3337240fc71f0`。锁定 C 为 `fa46d4c43a9a23ff2f70acf92c14e6cb28955664`。另从独立维护的 Seahub fork 检出修复候选 `5111880653a2f749f483dc5cc27d6749991351ab` 做普通搜索对照。 [回放入口](README.md) · [Seahub fork PR #1](https://github.com/llwsb001/seahub/pull/1)

## 原生 arm64 定向验收

本地归档 SHA-256 为 `fdfa6ffaa062763dae04fbb92c462949a321370e74137ee232c0245f614859c5`。安装后验证归档清单和运行中的核心、fileserver、controller 路径。

| 任务 | 实测结果 |
| --- | --- |
| 29 虚拟库维护 | 私有 socket 的 9 项请求与锁定 C 一致。重启保留 2 个待合并任务。恢复 base commit 后，GC 保留仅由该提交引用的 1 块，回收无引用的 1 块。恢复投影后由 C 接管继续写。 [服务端 #112](https://github.com/llwsb001/seafile-server/pull/112) |
| 30 默认模板库 | 真实 Seahub 管理入口读到新模板库，嵌套文件摘要和空目录正确。重启保留原 ID、head 和管理员改动，锁定 C 接管后继续写。定向安装回放另覆盖失效指针和 SQLite 发布失败后的回滚与重试。 [服务端 #114](https://github.com/llwsb001/seafile-server/pull/114) |
| 31 密码建库 | 单独提交密码的 Seahub 建库返回 200，桌面客户端可写入多块文件。定向安装回放验证 6 组 v2–v4 参数和 C → Go → C 解锁。 [服务端 #113](https://github.com/llwsb001/seafile-server/pull/113) |
| 32 加密目录虚拟库 | 真实目录请求返回 200，重复请求复用原视图。缺密码、错误密码和越权请求按原契约拒绝。桌面客户端只同步选中目录，回写收敛到原库，重启后重克隆和 C 接管后继续写均通过。 [服务端 #115](https://github.com/llwsb001/seafile-server/pull/115) |
| 33 普通用户搜索 | 在冻结 C 和 Go 上，锁定 Seahub 冷缓存均复现 500。修复候选冷、热缓存均返回 200，越权返回 403，库令牌仍可用。核心分别返回 10 项，过滤后原库有 6 项，虚拟库有 5 项。两种核心的可见路径一致，各副本的排序和空结果均通过。 [Seahub fork #1](https://github.com/llwsb001/seahub/pull/1) |

冻结 v1 的 41 项 RPC、加密密钥和明文摘要在本地 arm64 通过。v2–v6 使用同一发行归档通过。v7、v8 在原生 amd64 通过，amd64 和 arm64 的 v9 同数据回退及 v10 的 28 项规范化观察也都通过。 [历史矩阵与持续负载](https://github.com/llwsb001/seafile-compat-tests/actions/runs/45782467613) · [含本阶段回放的双架构 CI](https://github.com/llwsb001/seafile-compat-tests/actions/runs/45783273016)

新增回放在 amd64 和 arm64 的规范化结果一致。原生 amd64 的三轮 Go 负载分别运行 180.51、180.52、181.67 秒，归档 SHA-256 为 `4e6424962b3b50b9634e4b39b8408dedddbaf2050f4f2c7414b20e5a52d96f60`。原生 arm64 分别运行 181.42、182.45、183.51 秒，归档摘要与本地一致。两种架构均用各自的同一归档通过 v9、v10、本阶段回放和负载后的重启回读。 [归档和原始报告](https://github.com/llwsb001/seafile-compat-tests/actions/runs/45783273016)

## C 持续负载

原生 arm64 用现有完整负载对锁定 C 重跑两次，均在第 1 轮达到 60 秒虚拟库收敛时限，入口返回非零。使用相同 C 二进制和负载的诊断轮也超时。此时两端读出同一文件对象，原库目录与虚拟库一致，base commit 仍指向旧投影。C 日志记录 `UPDATE VirtualRepo` 遇到 `database is locked`。C/Go 相对性能与发行门槛仍待签收。 [已有 C 基线与发行门槛](https://github.com/llwsb001/seafile-server/blob/756be3b50845d6e02770a122b7dfe8dc9951a72c/doc/go-migration-sqlite-release-acceptance.md#发行门槛)

将首次观测和轮询都延迟 250 毫秒的诊断回放在第 2 轮复现同一锁错误。用独立读事务可确定复现旧版 RPC 在更新失败后返回成功。C 修复候选把临时锁等待和冲突重试纳入实际写入路径。四项定向回归通过，包括后台更新失败后恢复、并发维护设置被保留和持续阻塞时的 RPC 错误。修复版通过 v7 的 42 步虚拟库写入回归，以及原库目录改名后保留原虚拟库 ID、内容和投影的对拍。用修复版 C 重跑本阶段 Go 组合回放也已通过。 [C 修复 #116](https://github.com/llwsb001/seafile-server/pull/116)

另外构建 C 修复候选 `49910b30523759c53e06a82f5c01b04058d04287`，二进制 SHA-256 为 `f3629f23d1cc3b83cfde35ac20b970ab9f2daefa837248cd2f04b916837dcf36`。原生 arm64 运行原样完整负载，三轮分别为 184.74、182.70、180.70 秒，完成 48、47、46 个循环且无失败。报告 SHA-256 为 `189684436f97ea9d7fb62a607f69185b16015ba07fc4fd57e1c457543ac4d53e`。冻结基线继续用于历史对拍，正式相对性能仍需对最终选定的 C 与 Go 产物在同一环境运行。
