# 阶段 4 · 验证资料库编辑及所有者转移后的权限与接管

## 范围与依赖

为第 6、9 项新增双库 C 对照入口，复用回收站、分享和首文件的真实造数。参考 v6 `shared-library-move` 和 `tests/check_sqlite_rpc_surface.py` 的适用请求，分别核对原版真实响应、Python 解码、分享和虚拟库的清理、名称与描述提交。

原版服务、SQL 与 Python 客户端锁定提交 `6b13248efe65bf743883998050197dd80839843b`。将 `RUST` 指向 Rust 主工作树。由其中的 `ci/baseline` 生成隔离副本，回放入口支持 `run(replay, backend, candidate=None, *, sql_dir=None)`。SQLite、MySQL 分别对照，两份同端 C 通过后才测试候选。所有写入仅在专用副本执行，交接时先停服并导出，禁止 C 与 Rust 同时写入同一数据。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
for backend in sqlite mysql
do
    PYTHONPATH="$PWD/tests:$RUST" uv run --offline --no-cache python -B - "$backend" <<'PY' || exit 1
import sys
from ci.baseline import replay
import library_metadata_fixture
print(replay.canonical(library_metadata_fixture.run(replay, sys.argv[1])))
PY
done
```

## 隔离与取证

[回放入口](../../tests/library_metadata_fixture.py)依赖 `tests`、`fixtures/v2`、`fixtures/v6` 和 `fixtures/v8`。使用 Rust [ci/baseline](https://github.com/llwsb001/seafile-server-rs/tree/d85c1ca7a4775d5a9ede1b63f0bffa0c93a2ebcd/ci/baseline) 中的镜像和隔离工具。SQLite 复制 v2 `granted` 的五个业务库。MySQL 8.4 用锁定的 `scripts/sql/mysql` 建表后导入合成行。可传 `sql_dir` 指定导出目录，默认从 Rust 主工作树的原版检出按提交读取。候选用 [ReadServer](../../environments/rust/read_server.py) 包装成 `candidate(root, db, *, config_append="")`。

原版在独立副本执行 v8 `library-and-virtual-view` 前五步，建立目录、文件、个人分享和虚拟子库，保留群组、内部公开、同步令牌、设备及历史设置。另从有个人和群组分享的库移除所有者行，用于验证首次写入所有者时的保留规则。原版停服后导出一次。每份回放都还原该端同一份快照，验证容器和 MySQL 实例独立、服务路径及摘要、原客户端路径及摘要、配置、网络和 socket 实际对端。

| 阶段 | 调用 | 设置所有者 | 编辑库 | 成功编辑的事件 |
| --- | ---: | ---: | ---: | ---: |
| `steps` | 100 | 14 | 14 | 9 |
| `after_restart` | 12 | 0 | 0 | 0 |
| `after_c_handoff` | 31 | 1 | 1 | 1 |
| `verify` | 12 | 0 | 0 | 0 |
| 每份合计 | 155 | 15 | 15 | 10 |

原版造数的五次调用另列在 `setup`。有候选时，第三份副本前两阶段由候选负责，合计 112 次调用，含 28 次写请求。后两阶段都由原版 C 负责，先验证权限、库和提交，再转回原所有者，续写名称，最后重启确认。两份 C 自比未通过时不会启动第三份副本。

[业务行与对象校验](../../tests/library_metadata_rows.py)按每次写入推导所有者、授权、分支、摘要、统计和关联表应有的行及主键。SQLite 逐次在只读事务取样，MySQL 在请求批次结束后取一致快照，核对失败组和碰撞组的最终行。两端均逐次检查原始请求、响应字节和 Python 解码。每阶段停服后复核 18 张表、其他表与模式、MySQL 自增计数，以及完整存储目录。用实测调用窗口内的秒值和预期父提交计算新提交 ID，按原版 JSON 字段顺序生成原始字节，用逐路径 SHA-256 验证所有对象。仅在这些检查通过后，用占位符比较动态库 ID、关联对象 ID 和秒值。

## 双端 C 自比结果

夹具实现 `040b76a2b7a8bd60d966e71f0cfa19ee2509694d`。原版镜像 `seafile-rs-c:6b13248` 按 `--prefix=/opt/c --disable-static --disable-fuse` 构建，镜像 SHA-256 为 `d0a09ed3854996b258327ad1a6f1a380a4e1a6bc898f4d80f30059637cd06576`。原版服务 `/opt/c/bin/seaf-server` 的 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，客户端 `/opt/c-src/python/seafile/rpcclient.py` 的 SHA-256 为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。

v2 存储初始摘要为 `a8fbc57ee12bf52b0526826407b6f335e3adf3f88916c2074553f9bbefa0ca37`。v6 载荷共 69 字节，SHA-256 为 `2548e81f4aea3e5004b03c58538a1149edf18fb3933d462449555e94a8675f6c`。造数后共有 19 个提交、11 个 FS 对象和 1 块。首次停服后有 27 个提交，接管续写后有 28 个。两次重启都保留原样，所有 FS 对象及块的路径和内容保持不变。

输入取 `instances[0].input_sha256`，本轮完整输出取上述命令每端单行 JSON 含尾换行的 SHA-256。两者包含动态造数和实例信息。可重复比较的步骤摘要为 `replay.digest(report["cases"])`。

| 后端 | 两份原版自比 | 输入摘要 | 步骤摘要 | 完整输出摘要 |
| --- | --- | --- | --- | --- |
| SQLite | 各 155 次通过 | `cc5cafb7b19ac0b93d41c9d57288cbe98cc5cf40e0a81c2fb67a2c72b40895f0` | `9993abfdb9d7770710c69048f1843811a3818e5585185c28cb825ba0fb6cbee5` | `e3f908341f6a44f0be05419a5519bc0243df5227d05ac4b0b2e10a4bd2d30860` |
| MySQL 8.4.13 | 各 155 次通过 | `5f68b05a0c07721c6efff636e26125e56aa6b4e9791190a164a28f00a637e8c3` | `4bb2e4c306196b0e6fedb2a63ceeb39f40bc7cf8214c8a3e278a631ad28940a4` | `cd71d59262b49c6e4158bd670e86fc2a63e08f589f4e1e8528b130d4d60fb457` |

实现阶段和加入完整性校验后各跑了一轮两份原版对照。两端第二轮均重做造数，步骤摘要各自与首轮一致。

- v6 冻结的 `set-target-owner` 按 Python 声明先传邮箱，原版返回 503 和 `Invalid repo id`。按服务实际顺序先传库 ID 后传邮箱时，缺库也可新增所有者行。原所有者不存在时保留已有分享。原所有者先转为 ASCII 小写再同入参比较，同值不改主键，传混合大小写可触发替换及撤权。对混合大小写保存的所有者用小写列库，SQLite 原始返回空值、客户端得到空列表，MySQL 返回目标库。
- 转移普通库后，个人、群组和内部公开授权被清理。关联虚拟库的活动行删除，登记 `GarbageRepos`，保留文件计数和对象。直接转移虚拟库则解除映射，保留其分支与活动行，回读为普通库。转移及参数错误均没有自动更新事件。
- 同时改名和描述、只改一项、同值及空字符串均成功。显式传入的混合大小写作者原样写入提交，回读和 `RepoInfo.last_modifier` 为小写，下一次省略作者也沿用小写值。编辑更新分支，`RepoSize.head_id` 仍指向造数提交。每次成功编辑都产生一条 `seaf_server.event` 的 `repo-update`，核对内容、提交 ID 和时间后验证队列已空。
- 普通同值编辑等待跨秒。[碰撞探针](../../tests/library_metadata_probe.py)在另一库用同一作者、同一根目录连续编辑两次。两次同秒调用均返回 0，各自发布相同提交 ID 的事件，库名、描述和父链仍为第一次的内容。探针遇到跨秒即判定未验证碰撞并中止回放。
- 首阶段用限定值的临时触发器拒绝两种写入。`RepoOwner` 插入被拒时返回 -1，无额外错误码，原主键和分享不变。`RepoInfo` 更新被拒时返回 0，分支和提交已发布，库详情显示新值，按所有者列库显示新 head 和旧摘要，下一次编辑可刷新。首轮停服后移除触发器，再次核对模式和数据。

Python 3.15.2 下 `tests` 184 项和 `environments/rust` 8 项单测通过，含 [10 项专项测试](../../tests/test_library_metadata_fixture.py)。负对照涵盖拒写范围、同秒及跨秒、事件内容与时间、主键与摘要异常、提交 ID 未变化的父链及元数据错误，以及缺步时拒绝启动候选。

**待确认**　本记录仅覆盖两端 C 自比。真实 Rust 候选的重启、切回 C 和续写由 Rust 仓库单独记录。未验证加密库、云模式、并发改名竞争、外部通知、物理 GC 或 HTTP 传输。
