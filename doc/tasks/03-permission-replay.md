# 阶段 3 · 带权限的目录浏览、授权与撤销

## 范围

用[冻结的 v2](../../fixtures/v2/README.md)两份快照和原始请求，在标准和云模式下逐端核对 `check_permission`、`check_permission_by_path` 和 `list_dir_with_perm`。锁定上游 C `6b13248efe65bf743883998050197dd80839843b` 是唯一裁决依据。场景覆盖所有者、直接分享、群组祖先、内部公开、虚拟库、授权撤销、目录查找和无权限的请求。

SQLite 从经过摘要校验的临时副本启动。MySQL 在独立的全新实例用锁定安装 SQL 建表，取相同的合成场景和对象，按原表结构重建有效业务关系，再由该端 C 实测。不得修改原始夹具。服务仅在隔离网络运行，固定内部 HTTP 配置，云模式只通过受限的测试参数打开。持久化断言和返回值分开比较，禁止在报告中输出用户密码。

## 命令和通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
```

每端独立恢复快照并运行两份 C，对比请求、原始返回、Python 解码、进程身份、数据库和对象摘要。接入候选后，同一场景在第三份副本比较，保留预期授权和拒绝。其余分享写入、真实 Seahub 登录与目录确认由服务端和后续任务分别验收。
