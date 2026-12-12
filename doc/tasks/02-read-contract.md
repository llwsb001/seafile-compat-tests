# 阶段 2 · 只读 Searpc 协议对拍

## 范围

以 [versions.lock](../../versions.lock) 中 `6b13248efe65bf743883998050197dd80839843b` 的 C 服务和原 Python 客户端为准。覆盖 [Rust 迁移清单](https://github.com/llwsb001/seafile-server-rs/blob/2fe3ef7/doc/c-interfaces.md) 阶段 2 的 44 个注册方法。保持原有夹具和对拍脚本不变。候选服务只需实现原版协议，测试不要求服务端使用某种语言。

| 分组 | 方法数 | 在 C 注册表中的序号 |
| --- | ---: | --- |
| `core` | 14 | 2、5、7、12、15、34、40、42、51、52、88、121、133、135 |
| `paths` | 13 | 31、35、37、38、39、41、43、44、49、53、56、57、123 |
| `lists` | 12 | 1、4、8、13、14、17、54、55、99、100、136、139 |
| `history` | 5 | 19、45、46、50、89 |

## 依赖与复测

使用 uv、Python、Docker、锁定的 C 与原版客户端镜像、SQLite v1 归档，以及本机 MySQL 8.4 镜像。按 [Rust 仓库的基线说明](https://github.com/llwsb001/seafile-server-rs/blob/2fe3ef7/doc/tasks/00-replay.md) 准备隔离副本。单元测试在本仓库根目录运行。第二条命令只在已启动指定服务的 Linux 测试环境内运行，输入为本次副本的进程号、三库清单、拥有者和分组。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p test_read_rpc_matrix.py -v
uv run --offline --no-project python tests/read_rpc_matrix.py < input.json
```

## 通过条件

- 每个后端分别从同一停写快照启动两个独立 C 副本。通过真实 Unix socket 复用一条连接，核实进程号、服务名与客户端。每个方法至少有一次调用，按入口加入错误、缺失、分页和边界用例。避免原版不能安全处理的参数，不修改业务数据。
- 按请求逐项对照原始响应、JSON 和原版 Python 客户端的解码结果。对 Python 声明与 C 注册不一致的入口单独记录实际调用。报告不包含响应原文、个人信息或加密材料。
- 只在完整校验后输出摘要。覆盖分组选择、失败行为和连接复用。记录两端的验证结果、依赖版本及未测项。C 自比通过后，Rust 仍须在本端独立副本上逐项对拍。
