# v10 SQLite RPC 契约起点

本轮按任务 1 核对 35 个候选 RPC。锁定 C 的 SQLite 版本为 `fa46d4c43a9a23ff2f70acf92c14e6cb28955664`，Go 初始候选为 `3c8754e3a2d18504e4dfbda57a124ce713cbe931`。在原生 arm64 Linux 使用同一个校验过的 v2 快照建立独立实例，启动锁定 Seahub。C 的 35 个入口均给出业务响应或参数错误。Go 的安装态 35 个入口均返回未注册。 [任务计划](https://github.com/llwsb001/seafile-server/blob/6b9bb297c9a403512e656fa05d79e15b0619b4d6/doc/go-migration-sqlite-functional-coverage.md) · [C 版本锁](../../ci/sqlite-fileserver.lock)

下表的返回是初次探针样本，供功能 PR 扩展。调用列标明锁定 Seahub 实际代码入口或 Python 封装层。真实 HTTP 回放覆盖管理库列表、目录浏览和库内搜索，结果单独记录。

| 任务 | RPC | C SQLite 探针 | 锁定调用入口 |
| --- | --- | --- | --- |
| 2 | `seafile_get_repo_list` | 两条列表按指定分页返回 | Seahub `AdminLibraries.get` |
| 2 | `seafile_count_repos` | 返回快照和新增库的库数 | Seahub `admin/sysinfo.py` |
| 3 | `seafile_get_repos_by_id_prefix` | 已知前缀返回匹配库 | Seahub `admin/libraries.py` |
| 3 | `seafile_search_repos_by_name` | 按已知库名找到目标 | Seahub `admin/libraries.py` |
| 4 | `seafile_get_orphan_repo_list` | 当前输入返回 `null` | `seaserv.api` 代理 |
| 4 | `seafile_server_repo_size` | 已上传文件的 26 字节 | `seaserv.api` 与旧 `seaserv.service` |
| 5 | `get_total_file_number` | 样本计数 1 | Seahub `admin/sysinfo.py` |
| 5 | `get_total_storage` | 样本统计 26 字节 | Seahub `admin/sysinfo.py` |
| 6 | `seafile_edit_repo` | 改名返回 0，主分支推进 | Seahub 后台库更新、普通库所有者改名、群组拥有库和 Wiki |
| 7 | `seafile_set_repo_owner` | 返回 0，`RepoOwner` 变化 | Seahub 账号和库转让 |
| 8 | `set_repo_status` | 状态 1 返回 0，主分支未变 | Seahub 后台库更新 |
| 9 | `seafile_repo_set_access_property` | `own` 返回 0 | Seahub `views.repo_set_access_property` |
| 9 | `seafile_repo_query_access_property` | 设置前返回 `null` | `seaserv` RPC 代理 |
| 10 | `get_system_default_repo_id` | 样本启动后返回库 ID | Seahub `admin/system_library.py` |
| 11 | `list_dir_with_perm` | 根目录返回目录和文件两项 | Seahub `dir.py`、后台目录、移动合并 |
| 12 | `seafile_get_file_size` | 文件大小 26 | Seahub `api2/utils.py` 的大小封装 |
| 12 | `seafile_get_dir_size` | 根目录大小 26 | `seaserv.api` 代理 |
| 13 | `seafile_calc_files_last_modified` | 根目录返回两项 | `seaserv.api` 代理 |
| 14 | `search_files` | 按名称返回上传文件 | Seahub `SearchFile.get` 和库令牌查询 |
| 14 | `search_files_by_path` | 从根路径查询返回一条 | `seaserv.api` 代理 |
| 15 | `seafile_is_valid_filename` | 合法文件名返回 1 | `seaserv.service` 文件名校验及 `seaserv.api` |
| 16 | `get_virtual_repos_by_owner` | 返回一个视图库 | `seaserv.api` 代理 |
| 16 | `get_virtual_repo` | 通过原库、路径和所有者取回视图 | Seahub 分享和通知 |
| 17 | `seafile_get_shared_users_for_subdir` | 无分享的输入返回 `null` | Seahub 分享明细和后台分享 |
| 17 | `seafile_get_shared_groups_for_subdir` | 无分享的输入返回 `null` | Seahub 分享明细和后台分享 |
| 18 | `seafile_branch_gets` | 返回当前库一个分支 | 旧 `seaserv.service` 分支封装 |
| 19 | `set_base_commit` | 视图和现有提交返回 0 | `seaserv.api` 代理。锁定 Seahub 与桌面源码未发现调用此服务端 RPC 的维护入口 |
| 20 | `generate_magic_and_random_key` | 合成口令返回 v2 加密材料 | 锁定 Seahub 加密库集成测试经 `seaserv.api` 模拟客户端。桌面 daemon 有同名本地 RPC |
| 21 | `seafile_create_enc_repo` | 导入样本创建库，分支和所有者出现 | Seahub `api2/views.py` 加密库创建 |
| 22 | `seafile_change_repo_passwd` | 普通库返回 503 | Seahub `repo_set_password.py` |
| 23 | `seafile_upgrade_repo_pwd_hash_algorithm` | 不支持的算法名返回 503 | `seaserv.api` 代理 |
| 24 | `seafile_post_file` | 暂存导入成功，主分支推进 | Seahub 内部 API 和 SeaDoc 暂存文件 |
| 25 | `seafile_post_multi_files` | 返回文件清单，主分支推进 | 服务端 RPC。C HTTP 上传代码直接调用底层 repo-manager 方法，锁定消费者中未找到该私有 RPC 调用 |
| 26 | `seafile_list_file_blocks` | 小文件返回一行块 ID | `seaserv.api` 块清单封装 |
| 26 | `seafile_check_repo_blocks_missing` | 返回提交的缺块 ID | Seahub `api2/views.py` 缺块接口 |

已定位的调用路径可从以下锁定文件重查。 [后台库](https://github.com/haiwen/seahub/blob/62ab79b210c45c77c32f3fc0d7eeaf68c710f5ab/seahub/api2/endpoints/admin/libraries.py) · [目录](https://github.com/haiwen/seahub/blob/62ab79b210c45c77c32f3fc0d7eeaf68c710f5ab/seahub/api2/endpoints/dir.py) · [搜索](https://github.com/haiwen/seahub/blob/62ab79b210c45c77c32f3fc0d7eeaf68c710f5ab/seahub/api2/endpoints/search_file.py) · [Python RPC](https://github.com/llwsb001/seafile-server/blob/3c8754e3a2d18504e4dfbda57a124ce713cbe931/python/seaserv/api.py)

## 真实 HTTP 回放

两次原生 arm64 Linux 回放得到相同的状态码。测试用锁定 Seahub 登录，经过真实管理员或库所有者权限检查。C 的 35 项中，33 项返回有效结果或空值，另外两项返回预期的业务错误。两份 Go 报告都记录 35 项未注册。

| 锁定 Seahub 路由 | C SQLite | 初始 Go SQLite |
| --- | --- | --- |
| `GET /api/v2.1/admin/libraries/`，真实管理员 | 200 | 500 |
| `GET /api/v2.1/repos/{id}/dir/`，普通库所有者 | 200 | 500 |
| `GET /api/v2.1/search-file/`，普通库所有者 | 500 | 500 |

C 的 `search_files` 经私有 socket 可返回上传的文件。普通用户 HTTP 搜索随后调用 Seahub 的隐藏路径过滤。在缓存为空的 SQLite 实例上，锁定 Seahub 的 `SeafileDB` 初始化抛出 `NoOptionError: No option 'db_name' in section: 'database'`，且后续查询使用跨库表名。任务 14 的另一条真实调用路径是 `GET /api/v2.1/via-repo-token/search-files/`，经库令牌鉴权后调用 `search_files`。`set_base_commit` 与 `seafile_post_multi_files` 的成功样本基于私有 RPC；其维护用途和源文件权限按对应计划单独验收。 [隐藏路径过滤](https://github.com/haiwen/seahub/blob/62ab79b210c45c77c32f3fc0d7eeaf68c710f5ab/seahub/search/utils.py#L315) · [数据库读取](https://github.com/haiwen/seahub/blob/62ab79b210c45c77c32f3fc0d7eeaf68c710f5ab/seahub/utils/db_api.py#L31) · [库令牌搜索](https://github.com/haiwen/seahub/blob/62ab79b210c45c77c32f3fc0d7eeaf68c710f5ab/seahub/api2/endpoints/via_repo_token.py#L522)

## 复现

使用 v9 的锁定运行环境，准备 C 二进制和校验过的 Go 归档。探针启动真实服务，报告包含归档 SHA-256、原始响应的规范化字段、主分支和所有者变动。临时实例使用本机回环端口，报告路径应为空。探针检查 C 的 35 项注册和两个当前可回放的 HTTP 路由。Go 结果写入报告，供后续功能逐项验收。 [安装验收运行环境](../v9/README.md)

```sh
uv run --python "$SEAHUB_PYTHON" --script tests/check_sqlite_rpc_surface.py \
  --fixtures fixtures/v7 --baseline "$C_CORE" \
  --archive "$GO_ARCHIVE" --archive-sha256 "$GO_ARCHIVE_SHA256" \
  --go-install "$GO_INSTALL_DIR" --seahub "$SEAHUB_DIR" \
  --seahub-python "$SEAHUB_PYTHON" --report "$RPC_SURFACE_REPORT"
```
