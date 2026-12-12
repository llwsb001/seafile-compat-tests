# 阶段 4 · 首次写入真实文件和 C 接管

## 范围与依赖

在隔离副本上用锁定原版 C `6b13248efe65bf743883998050197dd80839843b` 建立普通未加密 v1 库和初始目录。停止服务，从同一快照分别还原为两份原版和一份可选的 Rust 候选。通过第 20 项 `seafile_post_file` 写入本轮生成的小文件，验证立即可读，停服重启并交给原版 C 回读、续写和再次重启。使用原安装 SQL、原 Python 客户端和原版内置 HTTP 配置。冻结样本保持只读。

依赖 [Rust 回放入口](https://github.com/llwsb001/seafile-server-rs/tree/d70496fe45de26e75cf278e4f672d3272fc45c6d/ci/baseline)、本机 C 镜像、Docker 和 MySQL 8.4。只允许在测试容器临时目录内构造输入文件。写入服务不得同时操作同一份数据。测试不依赖 Go。

## 验收命令与通过条件

先在本工作树执行单测。设置 `COMPAT` 为当前兼容工作树的绝对路径，再于 Rust 主工作树运行双库原版自比。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
PYTHONPATH="$COMPAT/tests:$PWD" uv run --offline --no-cache python -B - <<'PY'
from ci.baseline import replay
import first_file_fixture
for backend in ("sqlite", "mysql"):
    print(replay.canonical(first_file_fixture.run(replay, backend)))
PY
```

- 每端先以两份 C 核对请求和响应。若提供独立的候选工厂，再验证第三份副本。核实实际二进制、socket 对端、客户端、数据库、启动配置和初始快照。
- 成功写入和失败请求均通过同一次原版客户端调用核对原始响应与解码。验证目标目录项、文件大小与内容，检查失败后原分支和可见目录。停服和重启分阶段记录。
- 逐字复算提交、FS 和块 ID。检查原始提交描述、父链、路径、块顺序和文件摘要。随机库 ID、创建时间、依赖时间的对象必须验证引用和计算关系。检查即时发布的分支和摘要，另等到统计收敛。验证接管与续写确实基于候选产出的对象。
- 分端列出结果、版本和未验证项。C 自比只证明测试基线，Rust 业务交接由对应候选再次验证。并发冲突、故障注入、加密和虚拟库另验。
