"""只读 RPC 验收。将测试副本复制到锁定客户端镜像，实际运行 Linux Rust 产物。"""

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
from tempfile import TemporaryDirectory

C_REVISION = "6b13248efe65bf743883998050197dd80839843b"
# tests/library_template_data.py 中固定的 USTAR 输入。
TEMPLATE_SHA256 = "77732be1e43722085246abeded4cea804be8db86a59e958507c3d2f4e7cdf594"
BINARY = "/tmp/seaf/seaf-server"
DATA = "/tmp/seaf/seafile-data"
BINDINGS = "/opt/c-src/python/seafile/rpcclient.py"
# fixtures/v5/config.json 中 sqlite-config.config_append 的原始 UTF-8 摘要。
V5_CONFIG = "164a6fd12e41a2ba3d6b24b7e683f12fbd3448555b228b5bdffb0f26978fe478"
# fixtures/v5/quota.json 的两段追加配置，保留空行和末尾换行。
V5_QUOTA = (
    "4eed35d54d7bdc137f7955e0228d7741ae55afa00657be8ad745b35c8dee5e43",
    "56d35f8f7d6ecbc8e06b633677b561c71cf702e2c4b6c3bd6db1d6fed1175a11",
)
# v8/history-retention.json 的 configured-default 不含尾换行。
V8_HISTORY = "ce0ac963d99bbfb736a5323f105744f9b34f54f2f2292736a59e6c6f516e8e82"
WEB_COPY = "[web_copy]\nmax_files=3\nmax_size=1\n"
CLOUD_CONFIG = "[general]\ncloud_mode=true\n"
WEB_SETTINGS = {
    "sync-quota": "[quota]\ndefault=1K\n",
    "sync-write": "verify_client_blocks_after_sync=true\n",
    "download-single": "worker_threads=1\n",
    "zip-expiry": "web_token_expire_time=1\n",
    "zip-size-limit": "max_download_dir_size=1\n",
    "zip-windows-encoding": "[zip]\nwindows_encoding=GBK\n",
}
SITE_ROOTS = {"hub-root": "/", "hub-nested": "/seafile/"}
WEB_PROFILES = ("lifecycle", "leading-zero-ttl", "env-enabled", "http-alt", "http-unix", *WEB_SETTINGS, *SITE_ROOTS)
MYSQL_KEYS = (
    "SEAFILE_MYSQL_DB_HOST", "SEAFILE_MYSQL_DB_PORT", "SEAFILE_MYSQL_DB_USER",
    "SEAFILE_MYSQL_DB_PASSWORD", "SEAFILE_MYSQL_DB_CCNET_DB_NAME", "SEAFILE_MYSQL_DB_SEAFILE_DB_NAME",
)


def docker(*args, data=None, env=None, timeout=90):
    return subprocess.check_output(
        ["docker", *args], input=data, env=env, timeout=timeout,
    ).decode().strip()


def network_options(mysql_id, mysql_env):
    """使用隔离 MySQL 实例的网络命名空间。禁止宿主连接和端口映射。"""
    if mysql_id is None and mysql_env is None:
        return "none", {}
    if not re.fullmatch(r"[0-9a-f]{64}", mysql_id or "") or not mysql_env:
        raise ValueError("需要独立的 MySQL 容器 ID 和连接设置")
    if not all(mysql_env.get(key) for key in MYSQL_KEYS) or mysql_env[MYSQL_KEYS[0]] != "127.0.0.1":
        raise ValueError("需要完整的 MySQL 测试配置及回环地址")
    mode = docker("inspect", "--type", "container", "--format",
                  "{{.State.Running}} {{.HostConfig.NetworkMode}}", mysql_id)
    if mode != "true none":
        raise ValueError("MySQL 必须运行在无外部网络的临时容器中")
    return f"container:{mysql_id}", {key: mysql_env[key] for key in MYSQL_KEYS}


def web_config(profile):
    """与原版适配器共用固定场景名称，禁止传任意配置片段或环境变量。"""
    if profile is not None and profile not in WEB_PROFILES:
        raise ValueError("未知的 Web 回放配置")
    host = "unix:/tmp/seaf/http.sock" if profile == "http-unix" else "127.0.0.1"
    port = 18082 if profile == "http-alt" else 8082
    external = profile in ("lifecycle", "leading-zero-ttl")
    config = (f"[fileserver]\nhost={host}\nport={port}\n"
              f"use_go_fileserver={str(external).lower()}\n")
    if profile == "leading-zero-ttl":
        config += "web_token_expire_time=03\n"
    config += WEB_SETTINGS.get(profile, "")
    env = {"SITE_ROOT": SITE_ROOTS[profile]} if profile in SITE_ROOTS else {}
    if external or profile == "env-enabled":
        env["ENABLE_GO_FILESERVER"] = "true" if profile == "env-enabled" else "false"
    return config, env


class ReadServer:
    """调用方负责创建、还原和回收 MySQL 实例。SQLite 直接复制现有数据库。"""

    def __init__(self, root, binary, image, *, mysql_id=None, mysql_env=None, config_append="",
                 create_tables=False, template_tar=None, web_profile=None):
        if web_profile is not None and (config_append or create_tables or template_tar is not None):
            raise ValueError("Web 回放配置不能与其他场景叠加")
        self.web_config, self.web_env = web_config(web_profile)
        if type(create_tables) is not bool:
            raise ValueError("create_tables 必须是布尔值")
        if template_tar is not None and (type(template_tar) is not bytes
                                         or hashlib.sha256(template_tar).hexdigest() != TEMPLATE_SHA256):
            raise ValueError("模板归档未通过固定摘要校验")
        self.create_tables = create_tables
        self.template_tar = template_tar
        if config_append not in ("", CLOUD_CONFIG, WEB_COPY) and (
                hashlib.sha256(config_append.encode()).hexdigest() not in (V5_CONFIG, V8_HISTORY, *V5_QUOTA)):
            raise ValueError("追加配置未通过冻结场景校验")
        self.config_append = config_append
        self.root = Path(root)
        self.binary = Path(binary)
        self.image = image
        self.mysql_id = mysql_id
        self.mysql_env = mysql_env
        self.container_id = ""
        self.evidence = {}
        self.stopped = False

    def __enter__(self):
        if self.container_id or self.stopped:
            raise RuntimeError("实例已经使用过")
        if not (self.root / "seafile-data/storage").is_dir():
            raise ValueError("缺少测试对象目录")
        network, env = network_options(self.mysql_id, self.mysql_env)
        backend = "sqlite" if network == "none" else "mysql"
        if backend == "sqlite" and not (self.root / "seafile-data/seafile.db").is_file():
            raise ValueError("缺少 SQLite 测试库")
        with self.binary.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        image, revision = docker(
            "image", "inspect", "--format",
            '{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}}', self.image,
        ).split()
        if revision != C_REVISION:
            raise ValueError("客户端镜像版本不符")
        config = f"[database]\ntype={backend}\ncreate_tables={str(self.create_tables).lower()}\n" + self.web_config
        if self.config_append:
            config += "\n" + self.config_append + "\n"
        env.update(JWT_PRIVATE_KEY=secrets.token_hex(32), SITE_ROOT="http://127.0.0.1:8082",
                   SEAFILE_DATA_DIR=DATA, CCNET_CONF_DIR="/tmp/seaf/ccnet",
                   SEAFILE_CENTRAL_CONF_DIR="/tmp/seaf/conf")
        env.update(self.web_env)
        self.container_id = docker(
            "create", "--pull=never", "--init", "--network", network,
            *[arg for key in env for arg in ("-e", key)], image,
            BINARY, "-f", "-F", "/tmp/seaf/conf", "-c", "/tmp/seaf/ccnet",
            "-d", DATA, "-P", "/tmp/seaf/pid", env={**os.environ, **env},
        )
        try:
            with TemporaryDirectory(prefix="rust-conf-") as tmp:
                stage = Path(tmp)
                for name in ("ccnet", "conf", "seafile-data"):
                    (stage / name).mkdir()
                (stage / "conf/seafile.conf").write_text(config)
                docker("cp", stage, f"{self.container_id}:/tmp/seaf")
            docker("cp", self.binary, f"{self.container_id}:{BINARY}")
            for name in ("ccnet", "seafile-data"):
                source = self.root / name
                if source.is_dir():
                    docker("cp", f"{source}/.", f"{self.container_id}:/tmp/seaf/{name}")
            if self.template_tar is not None:
                docker("cp", "-", f"{self.container_id}:{DATA}", data=self.template_tar)
            actual = docker("inspect", "--format", "{{.HostConfig.NetworkMode}}", self.container_id)
            if actual != network:
                raise ValueError("Rust 服务的网络与测试库不符")
            docker("start", self.container_id)
            identity = self.run(Path(__file__).with_name("read_identity.py"), {
                "binary": BINARY, "sha256": digest, "client": BINDINGS,
            }, timeout=35)
            if (identity["binary"], identity["sha256"], identity["client"]) != (BINARY, digest, BINDINGS):
                raise ValueError("进程和预期产物不符")
            self.evidence = {
                "container": self.container_id, "backend": backend, "image": image,
                "client_revision": revision, "config": config, **identity,
            }
            return self
        except BaseException:
            self._cleanup()
            raise

    def run(self, script, payload, timeout=90):
        """仅运行调用者核实过的本地探针。业务输入只经标准输入传入。"""
        if not self.container_id or self.stopped:
            raise RuntimeError("测试容器未运行")
        docker("cp", script, f"{self.container_id}:/tmp/runner.py")
        result = docker(
            "exec", "-i", self.container_id, "uv", "run", "--offline", "--no-project",
            "python", "/tmp/runner.py", data=json.dumps(payload).encode(), timeout=timeout,
        )
        return json.loads(result)

    def stop_and_export(self, dest):
        dest = Path(dest)
        if not self.container_id or self.stopped or any(dest.iterdir()):
            raise ValueError("需要运行中的测试实例和空的导出目录")
        docker("stop", "--time", "10", self.container_id)
        self.stopped = True
        code = docker("inspect", "--format", "{{.State.ExitCode}}", self.container_id)
        if code not in ("0", "143"):
            raise RuntimeError(f"Rust 进程退出状态异常，{code}")
        data = dest / "seafile-data"
        if self.mysql_id is None:
            docker("cp", f"{self.container_id}:{DATA}", data)
            docker("cp", f"{self.container_id}:/tmp/seaf/ccnet", dest / "ccnet")
        else:
            data.mkdir()
            docker("cp", f"{self.container_id}:{DATA}/storage", data / "storage")

    def _cleanup(self):
        if self.container_id:
            docker("rm", "--force", "--volumes", self.container_id)
            self.container_id = ""
        self.stopped = True

    def __exit__(self, exc_type, exc_value, traceback):
        self._cleanup()
