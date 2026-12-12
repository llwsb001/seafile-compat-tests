# 阶段 2 · 只读 Searpc 错误边界

## 范围与依赖

补充常规只读矩阵未固定的空参数、无错误码的降级、异常虚拟库映射，以及统计、回收站、默认库和孤立库查询故障。保留原有脚本与冻结样本。在 Rust 仓库 `ci/baseline/replay.py` 提供的隔离环境里，按后端分别从同一停写快照恢复两份 C 副本及可选的候选副本。仅在这些新副本上临时改表名或修改映射，并在每次故障后恢复。

依赖原版 C `6b13248efe65bf743883998050197dd80839843b` 镜像及其 Python 客户端、v1 冻结归档和 MySQL 8.4 隔离实例。入口为 `tests/read_boundary_fixture.py` 的 `run(api, backend, candidate=None)`。候选工厂接收副本根目录和本副本的数据库实例。

## 验证与通过条件

在兼容工作树运行单元测试。在 Rust 工作树把 `COMPAT` 设为本工作树路径，逐端运行 C 自比。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py' -v
```

```sh
PYTHONPATH="$COMPAT/tests:$PWD" uv run --offline --no-cache python -B - <<'PY'
from ci.baseline import replay
from read_boundary_fixture import run
for backend in ("sqlite", "mysql"):
    print(replay.canonical(run(replay, backend)), flush=True)
PY
```

先对照同端两份 C 的原始响应、真实解码和数据库与对象清单。再用同样的请求验证独立候选副本，核对进程、客户端、故障后续请求、恢复后回读和持久化结果。未注册方法或残留故障均算失败。两端分别记录，未跑项标待确认，报告不输出数据库凭据。
