# SQLite v6 建库、虚拟库与目录分享基线

v6 使用清单锁定的 C 版本和 v2 种子数据。每个场景从两个独立副本开始。需要目录的场景先由 C 在两个副本上建立源库，再启动各自的待测实现。

| 场景 | 检查内容 |
| --- | --- |
| `ordinary` | 空库、库记录、主分支、所有者、RepoInfo、重启读取和 C 接管后写入。 |
| `virtual` | 路径规范化后的复用、嵌套虚拟库、源库与虚拟库映射、源库目录对象引用、重启读取和 C 接管。 |
| `directory-shares` | 个人与群组共用虚拟库、权限优先级、邻接目录隔离、改权、重启后撤销和 C 接管。 |

生成的库 ID、提交 ID 用符号表示。运行器校验 ID 关联、重算提交和目录对象 ID，并沿源库目录树验证虚拟库复用的根目录。生成时间以回放期间的 Unix 秒验证。冻结输出记录 RPC 原始响应、Python 客户端响应及选定的 SQLite 行。

```sh
make test-repo-create FIXTURES_DIR=fixtures/v6 SCENARIO_SET=all \
  SEAFILE_SERVER_DIR=/path/to/seafile-server \
  SEAFILE_BASELINE_BIN=/path/to/c/seaf-server SEAFILE_TARGET_IMPL=c
```

用 Go 对拍时设 `SEAFILE_TARGET_IMPL=go`，并在 `SEAFILE_TARGET_BIN` 中传入待测二进制。逐个实现时可将 `SCENARIO_SET` 设为表中的场景名。并发创建与注入写入故障由各实现 PR 继续验证。
