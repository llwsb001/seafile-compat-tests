# 阶段 3 · 配额回放

## 范围与依赖

按 [v5 配额清单](../../fixtures/v5/quota.json) 的顺序在 [v2 授权快照](03-permission-replay.md) 上回放全部三组场景。校验清单、数据库和对象归档摘要，原件只读。以锁定提交 `6b13248efe65bf743883998050197dd80839843b` 的原版 C、安装 SQL 和 Python 客户端为准，SQLite、MySQL 分别生成预期。

覆盖注册表第 96、97、115–118 项的用户用量、分享用量、设置和读取配额、用量列表及配额检查。检查普通库与虚拟库归属、重复分享、缺失记录、默认值和显式值的优先级、单位、整数边界和错误参数。通过配置 RPC 改写数据库默认值。只允许追加清单中两段固定配置，保留已有白名单。

三组材料保留原有 47 步及其先后顺序。补测邮箱大小写、空字符串、负增量、64 位上限和下限、零配额以及默认值的单位和溢出。第四组独立副本验证所有者名称含 `dtable@seafile` 时普通库与虚拟库均免检。MySQL 原版安装表的 `RepoSize.size` 为无符号整数，仅在 SQLite 放入负数并检查相应错误。

## 通过条件

- 同后端两份独立 C 副本逐步一致。若传入候选工厂，另起第三份副本，核对程序、进程、socket 对端、客户端、数据库、隔离网络和实际配置。
- 每个请求只发一次，包括 v5 标为 `raw_only` 的 5 个空参数请求。用原版装饰器同时记录原始响应和解码摘要。每次写入后立即按主键核对 `UserQuota`、`SeafileConf` 及目标行，停服后核对其它业务行和存储对象。失败写入不能被后续成功写入遮蔽。
- 各场景依次执行首次调用、同程序重启、原版 C 接管回读和续写、原版 C 再重启回读。前一服务停服并导出后才启动下一服务。两库各自通过才记为双库通过。仅 C 自比不代表候选验收通过。

## 复测命令

在本兼容工作树运行单测。本次分别通过 69 项和 7 项，其中新增配额回放 8 项、启动配置白名单 1 项。

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
```

准备锁定的 C 镜像、本机 `mysql:8.4` 和 Rust 仓库 C 启动器。将 `COMPAT` 设为本兼容工作树的绝对路径，在 Rust 工作树根目录运行。使用 [66cd09b 的启动器](https://github.com/llwsb001/seafile-server-rs/commit/66cd09b774c043420cc6afdf65f40a72244c13d2) 时，命令仅在临时副本的白名单末尾增加两段冻结配置的 SHA-256。若启动器已支持这两段配置，可直接使用仓库版本。

```sh
for backend in sqlite mysql; do
  PYTHONPATH="$COMPAT/tests:$PWD" uv run --offline --no-cache python -B - "$backend" <<'PY'
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from shutil import copyfile
import sys
from tempfile import TemporaryDirectory
from ci.baseline import build_c, replay
import quota_fixture as fixture

with TemporaryDirectory(prefix="quota-sql-") as tmp:
    src = Path("ci/baseline/c_server.py")
    if sha256(src.read_bytes()).hexdigest() == "ec736bedfe8ab2a5106010b682604724e92c1e501e4b0214f5866da76a50904f":
        dest = Path(tmp) / src.name
        tail = ('(V5_CONFIG, V2_CLOUD, "4eed35d54d7bdc137f7955e0228d7741ae55afa00657be8ad745b35c8dee5e43", '
                '"56d35f8f7d6ecbc8e06b633677b561c71cf702e2c4b6c3bd6db1d6fed1175a11")')
        dest.write_text(src.read_text().replace("(V5_CONFIG, V2_CLOUD)", tail))
        assert sha256(dest.read_bytes()).hexdigest() == "7c9a6714852df00def2accf6b41a562712d80a62c4f2867c6cbaafbb3d969d3e"
        copyfile(src.with_name("c_identity.py"), dest.with_name("c_identity.py"))
        spec = spec_from_file_location("ci.baseline.quota_server", dest)
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        replay.CServer = module.CServer
    sql = Path(tmp) / "sql"
    build_c.export(build_c.main_root() / "repos/seafile-server",
                   build_c.REVISION + ":scripts/sql/mysql", sql)
    report = fixture.run(replay, sys.argv[1], sql_dir=sql)
    print(report["backend"], report["c_revision"], report["client"],
          report["source"].get("mysql_version"), report["writes"], report["calls"])
    for name, profile in report["profiles"].items():
        print(name, profile["writes"], profile["calls"], profile["sha256"],
              profile["instances"][0]["processes"][0]["sha256"])
PY
done
```

回放入口为 `run(api, backend, candidate=None, *, sql_dir=None)`，可选工厂为 `candidate(root, db, *, config_append="")`。传入候选时，同一份副本前两次启动候选，后两次启动原版 C。候选产物须与 C 不同。

## 双库原版自比

两份 C 在 SQLite 和 MySQL 8.4.13 上分别逐步一致。服务器产物 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，客户端为 `/opt/c-src/python/seafile/rpcclient.py`。每份 SQLite 副本执行 123 次请求，含 32 次写入。每份 MySQL 副本执行 119 次请求，含 31 次写入。启动器的就绪探测另计。

| 场景 | SQLite 写入 / 总数 | MySQL 写入 / 总数 | SQLite 对照摘要 | MySQL 对照摘要 |
| --- | ---: | ---: | --- | --- |
| 配额与分享 | 16 / 66 | 16 / 66 | `5cc2366adb4c7d55f193bbe3612349356d94a0a02c6675e3a33f3527ab35247d` | `76784cb54645ea8ce49b5fadf8d3973b4459b97fa532555a2c99221a6cf2ac4d` |
| 缺省配置与缺失大小 | 11 / 36 | 11 / 36 | `3f9eab8ffa3edc67d102b7d2a291122ced19a48868ab8952f00e3a1fce040e6b` | `3f9eab8ffa3edc67d102b7d2a291122ced19a48868ab8952f00e3a1fce040e6b` |
| 缺失分享群组 | 2 / 8 | 2 / 8 | `7fb274ef68273e98923d76c94cadf95151674859787df1a75e255b861311aa93` | `7fb274ef68273e98923d76c94cadf95151674859787df1a75e255b861311aa93` |
| 特殊所有者 | 3 / 13 | 2 / 9 | `0bdebd0ffe552ff6b246f9b48e46c1917508bbc065db701b6351055f3dd0ee1f` | `a6bdd8c77340210c7141200a06a0331c21c1315afb0d1cc8339ced745b195724` |

两端普通库用量均为 150，所有者和仅拥有虚拟库的用户分享用量分别为 1220 和 700。默认配额 `2Kb` 对应 2000，增量 1849 通过，1850 返回 -1。写入显式配额 500 后，另一个用户拥有的虚拟库也按原库判断，增量 350 返回 -1。两端都能无损读回 9007199254740999。

在显式配额为 500、默认值无效时，用大写邮箱查询普通用量、分享用量和配额，SQLite 依次返回 0、0、-2，MySQL 返回 150、1770、500。缺失群组返回错误码 500。空用量列表的原始值为 `null`，原客户端解码为 `[]`。MySQL 建数后首次用量列表与随后调用曾出现不同顺序。各副本统一在启动前执行 `ANALYZE TABLE RepoOwner, VirtualRepo, RepoSize` 后，四次还原的 16 次抽查均先列系统用户。回放逐字比较，保留原始顺序。

每组原版 C 接管后均可改写所有者配额为 701，再次重启仍能读到 701。本次只运行原版 C 自比，Rust 候选及 HTTP 上传配额检查未在此验收。
