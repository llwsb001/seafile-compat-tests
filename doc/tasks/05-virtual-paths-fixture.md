# 阶段 5 · 回放共享目录改名、移动与删除

## 范围与依赖

从原版运行结果建立独立断言，保留冻结输入。依据锁定 C 的 `server/virtual-repo.c:645–812,880–906`，在异步合并与清理时区分缺失、改名和读取失败。按来源提交与父提交的差异处理共享目录本身、祖先改名、目录消失、路径和基准更新、虚拟库改名提交与原有分享关系。依赖同轮双向合并的调用点。

原版服务、SQL 与 Python 客户端锁定提交 `6b13248efe65bf743883998050197dd80839843b`。将 `RUST` 指向 seafile-server-rs 的主工作树。候选启停沿用 environments/rust 下的适配。所有写入仅在隔离副本上进行，交接前先停服。SQLite 和 MySQL 分别与同端原版比较。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
for backend in sqlite mysql
do
    PYTHONPATH="$PWD/tests:$RUST" uv run --offline --no-cache python -B - "$backend" <<'PY' || exit 1
import sys
from ci.baseline import replay
import virtual_paths_fixture
print(replay.canonical(virtual_paths_fixture.run(replay, sys.argv[1])))
PY
done
```

双端各两份原版自比、另加候选一份。核实直接改名、上级目录改名、删除与无关路径，比较来源和视图的实际路径、名称、基准、权限、分享、提交原文、业务行、统计和事件。停服后重启，再交还原版 C 续写和回读。

原版自比、候选对照和 C 接管分别记录，包含程序和输入身份、步骤结果、等待后台任务的条件和未验证项。
