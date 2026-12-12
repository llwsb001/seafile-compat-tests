# 阶段 5 · 回放来源库和虚拟库之间的双向写入

## 范围与依赖

从原版运行结果建立独立断言，保留冻结输入。依据锁定 C 的 `server/virtual-repo.c:613–638,819–1160` 和 `server/repo-op.c`，在原 RPC 的写入点调度虚拟库合并。保留逻辑库与存储库的区别、排队与去重、无改动、单侧改动、两侧改动、兄弟和嵌套库的传播顺序。路径消失时的改名和清理由同轮独立任务补齐。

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
import virtual_merge_fixture
print(replay.canonical(virtual_merge_fixture.run(replay, sys.argv[1])))
PY
done
```

双端各两份原版自比、另加候选一份。用原版构造已知来源与虚拟库，分别从两侧写，核对共享与非共享路径、对象实际落点、合并提交、基准、事件、统计、重启及 C 接管后的续写。含双方改动、同名冲突与多视图，分别记录已覆盖的操作与剩余边界。

原版自比、候选对照和 C 接管分别记录，包含程序和输入身份、步骤结果、等待后台任务的条件和未验证项。
