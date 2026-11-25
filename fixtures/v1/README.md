# fixtures/v1

C baseline（seafile-server 6b13248，SQLite 模式）实跑出来的样本库，用于给 Go/Rust/Zig 重写做等价性验收。**生成即冻结**，改动一律开 v2。

## 目录

```
fixtures/v1/
  manifest.json          生成时间、3 个业务库的 repo_id、对象计数、ID 复算结果
  repos.json             库里所有 repo（含系统模板库，owner=System 的忽略）
  db/seafile.db          主库：RepoInfo / Branch / RepoOwner / VirtualRepo / SharedRepo ...
  db/ccnet/*.db          ccnet 四个库：config / groupmgr / orgmgr / usermgr
  expected/objects.jsonl 每个对象的 type/repo_id/id/字节数/是否压缩/sha256
  storage.tar            seafile-data/storage 原样打包（约 41MB，不进 git，见下）
```

## 取得冻结归档

原始生成环境的默认归档路径是 `~/seafile-fixtures/v1/storage.tar`。在持有该归档的机器上，从兼容仓库根目录执行：

```bash
cp ~/seafile-fixtures/v1/storage.tar fixtures/v1/storage.tar
make verify-fixtures
```

在其他机器或 CI 上，先从原始生成环境或其备份复制同一文件，再放入 `fixtures/v1`。若样本已在独立目录备齐，使用 `make verify-fixtures FIXTURES_DIR=/path/to/fixtures/v1`。校验会核对归档和 `db/seafile.db` 的 SHA-256。

生成新样本时用 `FIXTURE_OUT` 指向新的工作目录，保留原始 v1 归档。

## 造了什么

| 库 | repo_id | 内容 |
|---|---|---|
| plain-repo | `855e1df7-13f3-40ec-ad99-5b839d2616dc` | 多层目录、空目录、空文件、中文文件名 `中文报告 2026.txt`、8 层×40 字符超长路径、40MB 大文件、rename+move 历史、回收站删除记录、只读分享给 `reader2@local` |
| enc-repo | `a8640f84-9dd8-4ae2-a686-62b6a9e02613` | 加密库，passwd `123`，enc_version=2，路径 `/secret/secret.txt` |
| docs（virtual） | `79e1637e-360f-4281-9f8a-2561dd9c2d3a` | 由 plain-repo 的 `/docs` 派生，origin head 见 `VirtualRepo` 表 |
| My Library Template | `fbed3ae7-...` | 系统库模板，**验收时忽略** |

用户：`fixture@local`（普通）、`reader2@local`（只读分享）、`admin@local`（staff），口令统一 `123456`。

## 实测确认的四条算法（写代码照这个来）

1. **对象路径 = `<40 位 id 前 2 位>/<后 38 位>`**。取 id 时必须把父目录那 2 位拼回去，只读文件名只有 38 位。
2. **block id = SHA1(内容原文)**；version=1 的库按 **固定 8MB** 切块（本 fixture 40MB 文件 = 5×8MB + …，共 8 个块里 5 个是 8388608 字节）。CDC/Rabin 只在 version=0 的库启用，新库默认 version=1。
3. **fs 对象 id = SHA1(解压后的 JSON 文本)**，序列化口径是 jansson `json_dumps(JSON_SORT_KEYS)`：键排序、分隔符 `", "` 与 `": "`、不转义中文。78 个 fs 对象用该口径 78/78 命中；换成紧凑分隔符 `",":` 则 0/78。**不要重新构造 JSON 再哈希，要哈希落盘字节解压后的内容。**
4. **commit id = SHA1( root_id[41] ‖ creator_id[41] ‖ (creator_name+'\0' 若存在) ‖ desc+'\0' ‖ hton64(ctime) )**，前两段固定喂 41 字节（40 位 hex + `\0`），JSON 里字段名是 `creator` 不是 `creator_id`。27/27 命中。

v1 的 FS 对象以 zlib 压缩存储。Commit 是原始 JSON，块保存原始内容，加密库的块内容为密文。压缩标记记录在 [对象清单](expected/objects.jsonl) 中。

## 验收用法

```bash
# 1. 解包
mkdir -p /tmp/fs && tar -xf fixtures/v1/storage.tar -C /tmp/fs

# 2. 用你的实现遍历 /tmp/fs/storage，对每个对象复算 id，与 expected/objects.jsonl 对齐
#    再读 db/seafile.db，把 repo -> head commit -> root fs 走一遍，解出完整目录树
```

判定：objects.jsonl 全绿 + 目录树与 plain-repo 的真实文件名/大小一致 + 加密库能用 `123` 解出 `secret.txt`。

## 环境依赖（容器会被回收，注意）

- `sqlite3` CLI：apt 层，容器重置后会消失，重装即可（`apt-get update && apt-get install -y sqlite3`）。
- `JWT_PRIVATE_KEY` 环境变量：seaf-server 启动硬性要求，缺了只报 `Failed to read JWT_PRIVATE_KEY` 然后静默退出。
- `seaserv` 导入前需要 `SEAFILE_DATA_DIR` / `SEAFILE_CENTRAL_CONF_DIR`。
- 重跑前会 `pkill -f 'seaf-server -F '`，否则旧进程写日志导致目录删不掉。
