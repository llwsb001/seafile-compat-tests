# SQLite 剩余兼容项回放

本阶段验证服务端任务 29–34。回放从现有 v2 样本复制独立的 SQLite 和对象目录，使用已验证摘要的 Linux 发行包、冻结 C、锁定 Seahub 和桌面客户端。 [本轮验收记录](acceptance.md) · [服务端计划](https://github.com/llwsb001/seafile-server/blob/756be3b50845d6e02770a122b7dfe8dc9951a72c/doc/go-migration-sqlite-remaining-compat.md) · [v10 运行环境](../v10/README.md)

## 核心服务

在原生 Linux Docker 主机准备新结果目录。候选提交需要包含四项服务端功能。

```sh
SQLITE_CI_GO_REVISION="$GO_REVISION" SQLITE_CI_V10=1 SQLITE_CI_GO_LOAD=1 \
  SQLITE_CI_REMAINING=1 bash ci/test-sqlite-release.sh "$OUTPUT_DIRECTORY"
```

涉及核心回放、发行入口和样本的 PR 在 amd64 的安装回放 CI 自动执行本阶段核心场景。GitHub Actions 的 `remaining` 选项用同一服务端 SHA 构建 amd64 和 arm64 归档，复用各自归档运行 v9、v10、本阶段回放和 Go 持续负载。单独的 amd64 作业继续跑 v7 和 v8。冻结 v1 样本按 [v10 说明](../v10/README.md#运行) 注入。

```sh
gh workflow run sqlite-stability.yml -f remaining=true -f go_revision="$GO_REVISION"
```

- `set_base_commit` 对照 9 项私有 RPC。重启保留暂缓合并的队列，恢复基准后，GC 保留仅由该提交引用的块并移除无引用对照块。最后恢复投影并由 C 接管继续写。
- 从新实例启动真实 Seahub，核对默认模板库、嵌套文件、空目录和重启后管理员保留的内容。
- 通过锁定 Seahub 用密码建库并新建加密目录虚拟库。用真实桌面客户端写入、单独同步和重克隆，核对范围、权限拒绝、多块文件和 C 接管后继续写。

核心结果保存在 `remaining.json` 和 `remaining.log`。已锁定的消费者和样本继续用于历史回放。

## Seahub 搜索

在同一 Linux 回放容器里将锁定 Seahub 和修复候选分别挂载为只读目录，另准备同架构已校验并解包的 Go 发行包。候选从其 PR 的完整提交 SHA 单独检出。

```sh
"$RUNTIME/seahub-python" tests/check_sqlite_remaining_search.py \
  --runtime "$RUNTIME" --fixtures fixtures/v7 --go-install "$GO_INSTALL_DIR" \
  --seahub-baseline "$LOCKED_SEAHUB" --seahub-candidate "$CANDIDATE_SEAHUB" \
  --report "$OUTPUT_DIRECTORY/search.json"
```

同一份数据场景覆盖冻结 C 和 Go。锁定 Seahub 复现冷缓存 HTTP 500，修复候选在两种核心上都返回 200。比较两种核心的可见路径，并在各自数据副本上核对排序。冷缓存、热缓存、个人和群组隐藏目录、虚拟库范围、同前缀可见目录、无权限请求和库令牌搜索都单独断言。
