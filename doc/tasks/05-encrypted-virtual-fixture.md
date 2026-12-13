# 阶段 5 · 回放创建加密虚拟库与共享子目录

## 范围与依赖

保持冻结样本不变，使用原版造数和两份原版自比建立断言。核对锁定 C 的 `server/virtual-repo.c:66–123,188–313` 及目录分享调用路径。校验来源库状态、版本与密码，按原版顺序处理重复和嵌套路径，创建以虚拟库 ID 派生的校验信息，沿用原存储和封装数据。保留明文库传密码的原版结果。

原版服务、建库 SQL 和原版 Python 客户端固定为 `6b13248efe65bf743883998050197dd80839843b`。将 `RUST` 指向 seafile-server-rs 主工作树，用原版隔离环境和本仓库 Rust 启停适配。仅在隔离副本中写入，停服导出后再交接，禁止两个核心同时写同一份数据。报告不得暴露密码、明文密钥、随机密钥、校验器或令牌。

## 验证命令与通过条件

```sh
uv run --offline --no-cache python -B -m unittest discover -s tests -p 'test_*.py'
uv run --offline --no-cache python -B -m unittest discover -s environments/rust
for backend in sqlite mysql
do
    PYTHONPATH="$PWD/tests:$RUST" uv run --offline --no-cache python -B - "$backend" <<'PY' || exit 1
import sys
from ci.baseline import replay
import encrypted_virtual_fixture
r = encrypted_virtual_fixture.run(replay, sys.argv[1])
print(sys.argv[1], r["calls"], replay.digest(r))
PY
done
```

SQLite 和 MySQL 各用同一停写快照恢复两份独立原版自比。候选回放须在自比通过后另启第三份。

用原版生成的加密库与冻结样本验证旧版本拒绝、缺口令、错误口令、正确口令、目录不存在、重复创建、嵌套、目录分享、权限和重启。核对来源分支、VirtualRepo 映射、base_commit、可见范围、根 ID、库属性及进程缓存隔离。原版接管后须能解锁、读取既有内容、续写并回读。

记录每端的进程身份、输入与报告摘要、步骤、失败和未验证项。原版自比、Rust 候选和原版接管分别记录，构造测试不计入实测。

## 2026-12-13 原版自比

[回放脚本](../../tests/encrypted_virtual_fixture.py) 提交 `1c54f11544e5ccebeddfa65553d211779305ce00`，使用 Rust 仓库 `e5ae70cf68803504aeee82cd45bf74813daa01e8` 的原版隔离环境。两端每个进程都核对镜像、二进制、配置、后端、原客户端和 socket 对端。镜像摘要为 `sha256:d0a09ed3854996b258327ad1a6f1a380a4e1a6bc898f4d80f30059637cd06576`，服务程序 SHA-256 为 `7e32f0baa30af04c92640f1c0fc56860fcc5c728a81899d378ef91431ef87202`，原版客户端为 `a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52`。MySQL 8.4.13 使用锁定 SQL，核对镜像及每个副本的独立实例 UUID。

- [场景](../../tests/encrypted_virtual_plan.py) 从 v5 冻结归档恢复库，沿用 v2 的账号和组。每端由 C 执行 10 次造数请求，其中包括新建目录和在使用 Argon2id 的加密格式 4 目录内写入 v6 的 69 字节样本。原版停服后复制数据库和对象，两个独立副本各用四个不同进程顺序执行。
- [对象断言](../../tests/encrypted_virtual_objects.py) 逐条推导所有者、库信息、共享关系、主键、分支、逻辑库提交及来源目录。检查每次写入的响应字节、解码值、业务行和新增对象。停服后核对所有旧对象、其它表、模式和 MySQL 自增计数。
- [隔离探针](../../tests/encrypted_virtual_probe.py) 在镜像内按虚拟库 ID 独立复算 magic、PBKDF2 或 Argon2id 校验值。比对继承的封装字段，分别解锁来源与视图，核对同一来源的数据密钥和库、用户的独立缓存。每阶段用本阶段已核对的密钥解密实际块、核对明文摘要。报告只留脱敏结果和摘要。
- [八项单测](../../tests/test_encrypted_virtual_fixture.py) 覆盖拒绝路径、动态字段、共享表、密钥不一致、额外对象、复用进程与重启漂移等负对照。单测共 303 项，Rust 启停适配另 10 项，均通过。

| 阶段 | 每份调用 | 预期错误 | 停服后提交、FS、块数 | 实测内容 |
| --- | ---: | ---: | --- | --- |
| 原版造数 | 10 | 0 | 37、30、7 | 同端两份副本共享这份停服快照 |
| 首次运行 | 108 | 27 | 44、30、7 | 新建 7 个虚拟库，个人和组分享，密码与状态检查顺序，缓存隔离 |
| 重启 | 43 | 6 | 44、30、7 | 复用映射，读取虚拟库、权限及内容，核对缓存清空 |
| C 接管 | 81 | 12 | 46、32、7 | 解锁，向虚拟库写入同内容的第二个文件，等待来源回写与基准更新 |
| C 再次重启 | 46 | 6 | 46、32、7 | 同时回读虚拟库和来源文件，核对无额外写入 |

SQLite 和 MySQL 的两份 C 自比均通过，每份 278 步含 51 个预期错误。造数用例摘要为 `d40af9d8b6567e013ab6e9e46bbd90554df1df988c91865b8557ec45c99680a9`，四阶段合计用例摘要为 `16f60651bf25437b39eabaf54a012df3dca8b1c02917428f8655b51e560d5d53`。每条请求先验证真实回包与原版 Python 解码，再用占位符代替已核实的动态字段。下表按 `replay.digest` 对规范化 JSON 取 SHA-256。输入为数据库摘要和存储清单组成的数组，完整报告含动态 ID 和调用时间，每次运行会变化。

| 后端 | 两份副本共用输入 SHA-256 | 完整报告 SHA-256 |
| --- | --- | --- |
| SQLite | `1132027bab6f09ee74805bdcf4b8629777c9ef1d0786df35697ecc97dac94224` | `62d03cf290a0c6afc923a1d59c2ed7c3c127692b9ca110932592abf412356b84` |
| MySQL | `dd9b24904cb9e7b3c7855873303e2cb433dce35cd8ee29eef77f55bd2551fc90` | `b1eb2b50be0bce193c781da25b98ba3b8d7fe5533f129125c78dabd29f485a37` |

### 行为与边界

1. 原版拒绝加密格式 1，允许格式 2 至 4。来源已有视图会先复用映射，未有视图时再检查状态、版本、口令及路径。嵌套视图指向真正来源和完整路径。明文库提供非空口令时，原版提交仍标记加密并写入加密版本 0，此项只核对提交、数据库和回读。
2. 首轮 SQLite 误将撤销个人权限后的读者视为无权限。核对冻结组 2 的成员及 C 回包后，确认该用户仍继承组读权限。修正预期，并增加无组权限、未获分享的用户对照，重新执行双端全流程。
3. C 接管后通过虚拟库新增 `next.txt`，同内容重用原密文块及文件对象。虚拟库和来源各增加一个单亲提交及目录对象。保留直接写入后的即时采样，只读轮询至两边统计和 `base_commit` 收敛，最长 30 秒。核对来源更新事件、目录内容以及虚拟库 138 字节和来源库 194 字节的统计。
4. 本表只记录两份原版自比及另起原版续写。Rust 候选和交还 C 的结果由 Rust 端独立记录。未在此场景验证并发创建、外层虚拟库单独改密、不同内容写入时的重新分块或存储故障。

## 候选回写后交接

提交 `f042dc8cd88cc9ad4840833c5d239d753a91daac` 增加同一场景的第二种交接顺序。两种模式都先检查两份独立 C 副本，传入候选时才另起第三份相同输入。每次交接都等待上个服务停服并导出，再从导出的业务行和对象启动后续进程。

| 模式 | 第三份副本的前两阶段 | 第三阶段 81 步 | 末段 `verify` 46 步 |
| --- | --- | --- | --- |
| 默认 `write_before_handoff=False` | 候选创建和重启，151 步 | `after_c_handoff` 由原版续写并回写来源 | 原版重启、回读与解密 |
| `write_before_handoff=True` | 候选创建和重启，151 步 | `before_c_handoff` 由候选续写并回写来源 | 原版接管、回读与解密 |

两种模式都逐阶段核对二进制路径、进程、客户端、镜像与配置。独立检查报告中的各段程序 SHA-256，拒绝冒用原版、提前或延后交接、不同阶段更换候选产物。提交、分支、来源目录、基准、共享权限和缓存的预期共用同一份请求计划。末段分别从虚拟库和来源库读取新文件 ID，并用本次进程解锁后核对过的密钥解出同一密文块，校验明文摘要。

以下命令只做原版自比。上文的 `RUST` 仍指向 Rust 主工作树。同一后端两种模式各自用原版造数。恢复第三阶段名称和用例名前缀后，要求所有请求、原文及客户端解码的规范化用例完全相同。

```sh
for backend in sqlite mysql
do
    PYTHONPATH="$PWD/tests:$RUST" uv run --offline --no-cache python -B - "$backend" <<'PY' || exit 1
import sys
from ci.baseline import replay
import encrypted_virtual_fixture as fixture
early = fixture.run(replay, sys.argv[1], write_before_handoff=True)
normal = fixture.run(replay, sys.argv[1])
restored = [dict(c, phase="after_c_handoff", name=c["name"].replace("before_c_handoff-", "after_c_handoff-", 1))
            if c["phase"] == "before_c_handoff" else c for c in early["cases"]]
assert normal["cases"] == restored
for r in (early, normal):
    print(sys.argv[1], r["calls"], r["sha256"], r["instances"][0]["input_sha256"], replay.digest(r))
PY
done
```

本次两个后端各自运行两种模式，每种各两份 C，每份 278 步，含 51 个预期错误。每种模式的 8 个服务进程均核实为原版且容器各不相同。默认模式仍为 `16f60651bf25437b39eabaf54a012df3dca8b1c02917428f8655b51e560d5d53`，新增模式为 `36cf0e86d81caf130c1116ac30e9aee5b6abf09cfac6ea7a0265408a7237c288`，恢复名称后逐条一致。原版造数及基础环境与上表相同，独立记录新输入和报告摘要。含新增模式切换与进程错位负对照的单测 304 项、Rust 启停适配 10 项均通过。候选实际执行和原版接管另由 Rust 端验收。

| 后端 | 第三阶段 | 输入 SHA-256 | 完整报告 SHA-256 |
| --- | --- | --- | --- |
| SQLite | `before_c_handoff` | `218772325e8a4e3904dfceb3d650d078beff7beaa63eb602cf26c4f2c35b4832` | `c04fdb8a51709ca0ef524c4b1ba9287b1c76f9895829aa68f80a9129e948dedc` |
| SQLite | `after_c_handoff` | `019c05ec7673a6218b37c6358d8f8e24842fed9e0cb7f3fadaa1743306ec13c2` | `071e48d941cb78bbb63ad58e8eae31b50053c99fd0c605ea868300edce194b31` |
| MySQL | `before_c_handoff` | `9fa669476b8392c472ff88ca7cf59499ac9974e10dd060d9f0a23df50ca781ec` | `a3000187882fffffecfb07a8acb73e580253d0e7fbc39d25d83369b664176807` |
| MySQL | `after_c_handoff` | `d20d8f6c2753cd788e921074b3c13da39ac3f1791937a7182cad0e6879e68804` | `4768385b654a464465a3b09fccea800f2949840681515d6c1e9a3058db5d40ab` |

## 独立审查后的密钥校验

审查发现一个漏检。在候选先续写的交接顺序中，若把第二份副本里格式 3 的来源库和视图的四次密钥回包同时改错，原文和解码结果保持一致，旧断言仍允许 278 步通过。原因是它用当前副本第一次收到的值作参照。两次返回相同只能证明来源和视图一致。

修订 `8a99bf4d` 从冻结 v5 的解密预期取出五个加密来源各自的数据密钥和 IV 摘要。缺项或同一来源出现冲突会终止。每次收到来源或视图回包，先逐字段对照冻结摘要，再更新副本内的观测记录并脱敏。负对照分别覆盖密钥、IV 和两者同时错误，要求来源和视图在首次返回就失败，且观测缓存保持为空。修订前复现失败，修订后场景单测 11 项通过，仓库单测 316 项、Rust 启停适配 10 项通过。

按上节命令重新在 SQLite 和 MySQL 跑两种模式，每端每种模式各两份 C，每份 278 步，含 51 个预期错误，两种规范化用例摘要不变。还原第三阶段名和前缀后，逐条用例相同。

| 后端 | 第三阶段 | 输入 SHA-256 | 完整报告 SHA-256 |
| --- | --- | --- | --- |
| SQLite | `after_c_handoff` | `9084385e7925c45b2e55f4a16182f841b2c9b3880e1837b5562cc9ca1bbb08c3` | `9926f35355540a142850091cc5bfcc3d5796326cc9cdcc1b339e442c0c627357` |
| SQLite | `before_c_handoff` | `7c413e8b344b438ee128d6717c97411a5ec09c1e50f453b413ff5334886dd99d` | `5caa5d92a8e3044137da93d3482224635849c6f4b773ae50ff1ee935eddab56b` |
| MySQL | `after_c_handoff` | `699a3d39f1dfdf9a04002fd8bb9124e2d11d723694d1e9e006695b5336e21768` | `2e9430e1dad6e57be1e658e1e279ad57dfa2d106844073660bb7a9456582f955` |
| MySQL | `before_c_handoff` | `eae5ead7c04a038d504c141393f501afe5274e323f9c256b545924cc94d8fe99` | `14df63d8d4b82618a641b0b4db88885096ed699179c1f0417dc185d1faa5c91c` |

另在 SQLite 的 `write_before_handoff=True` 两份 C 自比中复跑审查负对照。仅对第二份副本用内存包装 `response`，将 `magic3` 与 `v3` 在首次运行及续写阶段的原文和解码值替换为同一组错误值。验证在 `steps` 的第一个 `magic3` 回包就拒绝，未进入脱敏或缓存。
