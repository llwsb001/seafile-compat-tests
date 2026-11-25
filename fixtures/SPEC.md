# Fixtures 规范

## 目标

一份真实、可读、可复算的数据样本，让任何语言的实现都能在离线条件下验证：数据库能读、对象能解、ID 能复算、分块规则一致、加密库能打开。

## 来源

在 C baseline 上人工构造，不来自生产数据。覆盖场景：

| 场景 | 目的 |
|---|---|
| 普通库 + 多层目录 + 空目录 | FS 对象树与目录对象 |
| 大文件（> 100MB，触发多块 CDC） | 分块边界与 block 列表 |
| 重命名与移动历史 | commit 链、diff |
| 两端并发修改后合并 | 冲突 commit、second_parent |
| 加密库 | 密钥派生与块解密 |
| 共享文件夹（virtual repo） | virtual repo 语义 |
| 回收站 | 删除后可恢复 |
| 中文与超长路径 | 编码与路径长度边界 |
| 只读分享 | 权限数据 |

## 结构

```
fixtures/v1/
  manifest.json          总清单：fixture 版本、生成环境、每个库的对象计数与 sha256
  db/                    数据库 dump（seafile 库 + ccnet 库）
  storage/               seafile-data/storage 的 tar（commits / fs / blocks）
  repos.json             库列表：repo_id、名称、是否加密、是否 virtual
  expected/
    objects.jsonl        每行一个对象：类型、repo_id、id、字节数、sha256
    commits.jsonl        commit_id、root_id、parent_id、ctime、creator
```

## 不可变

- `fixtures/v1` 生成后只读。校验用 `manifest.json` 里的 sha256。
- 任何补充数据开 `v2`，并在 `fixtures/CHANGELOG.md` 写变更原因。

## 校验

`make test-data IMPL=c-baseline` 必须零差异。C 对 C 都过不了，说明 fixture 或断言有问题，先修这里。
