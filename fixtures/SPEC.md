# Fixtures 规范

## 目标

一份真实、可复算的数据样本，让任何语言的实现都能在离线条件下验证：数据库能读、对象能解、ID 能复算、分块规则一致、加密库能打开。

## 来源

在 C baseline 上人工构造，不来自生产数据。v1 覆盖场景：

| 场景 | 目的 | v1 状态 |
|---|---|---|
| 普通库 + 多层目录 + 空目录 + 空文件 | FS 对象树与目录对象 | 已覆盖 |
| 40MB 大文件触发多块 | block 列表与切块边界 | 已覆盖（version=1 → 固定 8MB） |
| 重命名与移动历史 | commit 链、diff | 已覆盖 |
| 回收站删除 | 删除记录 | 已覆盖 |
| 加密库（passwd `123`，enc_version=2） | 密钥派生与块解密 | 已覆盖 |
| 虚拟库（从 `/docs` 派生） | virtual repo 语义 | 已覆盖 |
| 中文文件名与 8 层超长路径 | 编码与路径长度边界 | 已覆盖 |
| 只读分享 | 权限数据 | 已覆盖 |
| 冲突 commit / second_parent | 合并语义 | **未覆盖**（需真客户端双端并发产生） |

v2 覆盖 SQLite 身份、群组与组织成员关系、库权限和撤销授权。样本结构、生成过程和验收命令见 [v2 样本说明](v2/README.md)。

## 结构

```
fixtures/v1/
  manifest.json          总清单：fixture 版本、生成时间、每个库 repo_id、对象计数、ID 复算结果
  db/seafile.db          主库 dump（RepoInfo / Branch / RepoOwner / VirtualRepo / SharedRepo / Block 等）
  db/ccnet/*.db          ccnet 四库（misc/config、GroupMgr、OrgMgr、PeerMgr）
  storage.tar            seafile-data/storage 原样打包（commits / fs / blocks），约 41MB，不入 git
  repos.json             库列表：repo_id、名称、owner、是否加密、type、head_commit_id
  expected/
    objects.jsonl        每行一个对象：type、repo_id、id、stored_bytes、content_bytes、compressed、sha256
```

`commits.jsonl` 暂未单独导出（commit 明细可从 `storage.tar` 的 commits 对象直接读，字段完整）。

## 不可变

- `fixtures/v1` 生成后只读；校验以 `manifest.json` 的 `verify` 段与 `objects.jsonl` 为准。
- 任何补充数据开 `v2`，并在 `fixtures/CHANGELOG.md` 写变更原因。

## 校验

`make test-data IMPL=c-baseline` 必须零差异。C 对 C 都过不了，说明 fixture 或断言有问题，先修这里。

## 已知事实（实测得出，勿凭记忆改）

1. 对象 id 需拼父目录 2 位前缀：`<2位>/<38位>`。
2. block id = SHA1(内容原文)；version=1 库固定 8MB 切块，CDC 只用于 version=0。
3. fs 对象 id = SHA1(解压后 JSON 文本)，序列化口径 jansson `json_dumps(JSON_SORT_KEYS)`：键排序 + `", "` + `": "` + 不转义中文（spaces 口径 78/78 命中，compact 0/78）。
4. commit id = SHA1(root_id[41] ‖ creator_id[41] ‖ creator_name+'\0' ‖ desc+'\0' ‖ hton64(ctime))，JSON 字段名为 `creator`。
5. v1 的 FS 对象使用 zlib，commit 保存原始 JSON，块保存原始内容。FS 对象 ID 基于解压后的规范化 JSON。
