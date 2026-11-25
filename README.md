# seafile-compat-tests

Seafile 服务端重写的兼容性验收仓库。与具体语言实现无关：fixtures 和断言都在这里，C / Go / Rust / Zig 实现只是被测对象。

## 为什么单独建仓

服务端重写的判定标准不是"接口能通"，而是"同一份数据和同一串操作，产出完全一致"。这条标准必须能在多个实现之间复用，所以不能写进任何一门语言的工程里。

## 目录

```
fixtures/            冻结的原始数据（只读，带 manifest.json 与 sha256）
  v1/                版本号即冻结批次
data-compat/         第一层：直接读 fixtures，校验对象 ID / CDC / 解密
sync-compat/         第三层：真实客户端双端同步场景
api-compat/          第四层：seahub HTTP API 兼容
integration/         baseline 冒烟、seadrive、webdav
environments/        各实现的启动方式（c-baseline / go / rust / zig）
results/             每次运行的输出，目录名带实现与时间戳
scripts/             锁定源码版本、生成 fixtures、差分比对
```

## 恢复环境（容器随时回收）

一切自建产物都在用户目录，不依赖 `/usr/local`，也不依赖 apt 已装状态：

```bash
scripts/bootstrap.sh      # 装系统依赖 + 编译 libsearpc/hiredis/libevhtp/ccnet/seafile-server 到 ~/opt/seafile-baseline
source scripts/env.sh     # 装载 PATH / LD_LIBRARY_PATH / PYTHONPATH
```

源码在 `~/seafile-src`，按 `versions.lock` 的 hash 取。apt 包可用 `scripts/cache-debs.sh` 预先缓存到 `~/opt/seafile-debs`，供离线恢复。

## 四条命令

```bash
make baseline-up     # 打印 C baseline 的构建方式（源码编译，不走 docker；已在本机完成）
make fixtures        # 在 baseline 上造数据并导出到 fixtures/v1
make test-data       # 对指定实现跑数据层校验：make test-data IMPL=c-baseline
make test-api        # 对指定实现跑 seahub API 兼容测试
```

`IMPL` 取值见 `environments/`。`docker-compose.yml` 只是留给以后 MySQL / HTTPS 场景的备用路径，基线不使用。

## 纪律

1. 先有 C baseline，再谈任何实现的问题。
2. `fixtures/` 只读。要改就开 `v2`，并写清变更原因。
3. 每个实现用独立的数据副本，避免写入互相污染。
4. 断言不写在被测实现里。

## 当前状态

- C baseline 已跑通：sqlite3 + c_fileserver，`117 passed / 0 failed`（`results/baseline-report.md`）。
- 版本与 fork 见 `versions.lock`：只有 `llwsb001/seafile-server` 是 fork，其余直接用上游 hash。
- 下一步：第 2 周造 `fixtures/v1`。
