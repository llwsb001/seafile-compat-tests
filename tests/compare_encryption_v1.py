#!/usr/bin/env python3
"""Compare decryption of the original frozen C v1 encrypted repository."""

import argparse
from pathlib import Path
import shutil
import socket
import tarfile
from tempfile import TemporaryDirectory

from compare_permissions import DATABASES, call_raw, read_json, sha256
from compare_share_writes import check, server
from compare_stage4 import verify_decryption


PLAINTEXT_SHA256 = "86f171daa2afa652e1478e750021548b6dec798795a3f4d5d6b48291aef70277"


def prepare_v1(fixtures, root):
    for name, relative in DATABASES.items():
        source = fixtures / "db" / (name if name == "seafile.db" else "ccnet/" + name)
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    with tarfile.open(fixtures / "storage.tar", "r:") as archive:
        archive.extractall(root / "data", filter="data")
    (root / "seafile.conf").write_text(
        "[database]\ntype=sqlite\n[fileserver]\nuse_go_fileserver=true\n", encoding="utf-8",
    )


def observe(binary, root, repo, *, go):
    data = root / "data"
    (block,) = (path for path in (data / "storage/blocks" / repo).glob("*/*") if path.is_file())
    spec = {"version": 2, "block": block.relative_to(data), "plaintext_sha256": PLAINTEXT_SHA256}
    args = (repo, "fixture@local")
    with server(binary, root, extra_args=("--enable-management-rpcs",) if go else ()) as (client, _):
        check("初始密钥状态", 0, client.seafile_is_passwd_set(*args))
        check("设置 v1 样本口令", 0, client.seafile_set_passwd(*args, "123"))
        reply = call_raw(client, ["seafile_get_decrypt_key", *args])
        return verify_decryption(root, spec, reply)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    try:
        socket.setdefaulttimeout(8)
        fixtures = args.fixtures.resolve(strict=True)
        baseline, target = (binary.resolve(strict=True) for binary in (args.baseline, args.target))
        manifest = read_json(fixtures / "manifest.json")
        if manifest["fixture"] != "v1":
            raise ValueError("需要原始 v1 冻结样本")
        for path, field in (("db/seafile.db", "seafile_db_sha256"), ("storage.tar", "storage_tar_sha256")):
            if sha256(fixtures / path) != manifest[field]:
                raise ValueError(f"v1 的 {path} SHA-256 不匹配")
        repo = manifest["repos"]["encrypted"]
        with TemporaryDirectory(prefix="sf-encv1-", dir="/tmp") as directory:
            root = Path(directory)
            for profile in ("baseline", "target"):
                prepare_v1(fixtures, root / profile)
            c_hashes = observe(baseline, root / "baseline", repo, go=False)
            go_hashes = observe(target, root / "target", repo, go=True)
            check("v1 密钥、IV 和明文摘要", c_hashes, go_hashes)
        print(f"v1 冻结加密库的 C／Go 密钥与 IV 摘要一致，明文 SHA-256 {PLAINTEXT_SHA256}")
    except (KeyError, OSError, ValueError, tarfile.TarError) as err:
        parser.exit(1, f"v1 加密库回放失败：{err}\n")


if __name__ == "__main__":
    main()
