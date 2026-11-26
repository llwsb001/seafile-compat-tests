# SQLite v10 组合验收

用同一份校验过的发行归档执行 v9 安装回放、v10 功能回放和 Go 三轮持续负载。v7、v8 从同一个服务端提交构建。v2–v6 复用发行包核心。v1 需要另备原始冻结归档。C、Seahub、桌面 daemon 和 SeafDAV 继续使用已有版本锁。 [本轮验收记录](acceptance.md) · [RPC 与调用方基线](rpc-contracts.md) · [v9 安装回放](../v9/README.md) · [v1 冻结归档](../v1/README.md#取得冻结归档)

## 运行

在原生 Linux Docker 主机准备一个新的结果目录。候选必须是已推送的完整服务端提交。

```sh
SQLITE_CI_GO_REVISION="$GO_REVISION" SQLITE_CI_V10=1 SQLITE_CI_GO_LOAD=1 \
  bash ci/test-sqlite-release.sh "$OUTPUT_DIRECTORY"
```

涉及 v10 用例、样本或发行入口的 PR 由安装回放 CI 在 amd64 上用锁定的 v10 候选运行 v2–v6、v9 和 v10。手动运行 `SQLite Go sustained load` 并打开 `v10` 后，原生 amd64 和 arm64 各自构建一次归档并运行持续负载。额外的 amd64 作业从同一提交重放 v7 和 v8。

```sh
gh workflow run sqlite-stability.yml -f v10=true -f go_revision="$GO_REVISION"
```

如已准备冻结 v1 样本，可把其目录只读挂载到相同 Linux 回放容器。从兼容仓库根目录传入已校验并解包的同架构发行包。

```sh
SQLITE_V1_FIXTURES="$V1_FIXTURES" \
  bash ci/test-sqlite-early.sh "$GO_INSTALL_DIR" /opt/sqlite-release-runtime
```

## 验收内容

- C 重复跑两份同源副本，Go 在第三份副本执行同一操作。真实 Seahub 覆盖后台列表、搜索、改名、转让、状态、嵌套共享浏览和库令牌搜索。普通用户搜索保留冷缓存下的锁定行为。
- 使用与锁定 Seahub 一致的权限私有暂存位置导入单个和多个真实文件。校验网页读回、两个锁定客户端同步、统计、短暂 SQLite 持锁和拒绝后 head 不变。Go 还校验已超过配额的库可以缩小文件，以及新增用量的请求保持原 head。
- 从真实 Seahub 提交客户端加密材料建库，用旧口令写入多块文件，改密后通过新口令重克隆。Go 还验证已克隆客户端继续写入时保留改密结果。摘要迁移保留已有密文块并撤销旧同步令牌。重启后再读，最后用锁定 C 解锁相同数据并继续写入。
- 用安装包检查状态和队列。锁定 C 接管前对样本库运行只读 fsck，并从私有 socket 和 Web 检查 head、文件和权限。任务 19 的维护调用仍按契约矩阵的条件记录。

结果目录保存两个仓库对应提交、归档校验值、实际启动进程及原始回放结果。`v10.json` 仅记录规范化结果和合成文件摘要。`go-load.json` 保留各轮样本、时长、失败信息和重启结果。冻结 C 的相对性能签收仍沿用原计划。
