#!/usr/bin/env python3
"""Generate synthetic encrypted SQLite repositories with the locked C server."""

import argparse
from contextlib import closing
from hashlib import sha1, sha256
import json
from pathlib import Path
import sqlite3
import tarfile
from tempfile import TemporaryDirectory

from compare_permissions import load_scenarios, prepare, sha256 as file_sha256
from compare_share_writes import server


OWNER = "owner@example.test"
PASSWORD = "synthetic-repository-测试"
NAME = "sealed.txt"
REPOSITORIES = (
    ("v1", 1, None, None),
    ("v2", 2, None, None),
    ("v3", 3, None, None),
    ("v4", 4, None, None),
    ("v2-pbkdf2", 2, "pbkdf2_sha256", "4321"),
    ("v4-argon2id", 4, "argon2id", "2,1024,2"),
)
CALLS = {
    "check": "seafile_check_passwd",
    "set": "seafile_set_passwd",
    "unset": "seafile_unset_passwd",
    "status": "seafile_is_passwd_set",
    "key": "seafile_get_decrypt_key",
}


def legacy_magic(repo_id):
    # The current C creation RPC accepts versions 2–4. A version-1 initial
    # commit uses the 16-byte AES key from EVP_BytesToKey with SHA-1.
    first = (repo_id + PASSWORD).encode() + bytes.fromhex("da9045c306c7cc26")
    for _ in range(1 << 19):
        first = sha1(first).digest()
    return first[:16].hex()


def read_head(root, repo_id):
    with closing(sqlite3.connect(root / "data/seafile.db")) as db:
        (head,) = db.execute(
            "SELECT commit_id FROM Branch WHERE repo_id=? AND name='master'", (repo_id,),
        ).fetchone()
    return root / "data/storage/commits" / repo_id / head[:2] / head[2:]


def install_legacy_commit(root, repo_id):
    path = read_head(root, repo_id)
    commit = json.loads(path.read_text())
    commit["enc_version"] = 1
    commit["magic"] = legacy_magic(repo_id)
    for field in ("key", "salt"):
        commit.pop(field, None)
    # The commit ID does not depend on encryption metadata.
    path.write_text(json.dumps(commit, ensure_ascii=False), encoding="utf-8")


def step(name, method, *args, **checks):
    return {"name": name, "request": [CALLS[method], *args], **checks}


def scenarios(repos, plain, archive):
    symbols = {
        "owner": OWNER, "other": "reader@example.test", "plain": plain,
        "wrong": "wrong-synthetic-口令", "password": PASSWORD,
        "unknown": "00000000-0000-0000-0000-000000000000",
    }
    steps = [
        step("short-repo-id", "set", "short-id", "$owner", "$password"),
        step("null-user", "status", "$unknown", None),
        step("null-magic", "check", "$unknown", None),
        step("unknown-repo", "set", "$unknown", "$owner", "$password"),
        step("unknown-repo-status", "status", "$unknown", "$owner"),
        step("unknown-repo-unset", "unset", "$unknown", "$owner"),
        step("plain-repo-check", "check", "$plain", ""),
        step("plain-repo-set", "set", "$plain", "$owner", "$password"),
        step("plain-repo-key", "key", "$plain", "$owner"),
    ]
    for name, repo in repos.items():
        symbols[name] = repo["id"]
        symbols[name + "-magic"] = repo["magic"]
        id_symbol = "$" + name
        steps.extend((
            step(name + "-check-magic", "check", id_symbol, id_symbol + "-magic"),
            step(name + "-check-wrong-magic", "check", id_symbol, "$wrong"),
            step(name + "-initial-key-missing", "key", id_symbol, "$owner"),
            step(name + "-wrong-password", "set", id_symbol, "$owner", "$wrong"),
            step(name + "-set-password", "set", id_symbol, "$owner", "$password"),
            step(name + "-status", "status", id_symbol, "$owner"),
            step(name + "-key", "key", id_symbol, "$owner", decrypt=repo["decrypt"]),
        ))
    steps.extend((
        step("wrong-password-keeps-key", "set", "$v4", "$owner", "$wrong"),
        step("same-key-after-failed-unlock", "key", "$v4", "$owner", decrypt=repos["v4"]["decrypt"]),
        step("other-user-cannot-read-key", "key", "$v4", "$other"),
        step("username-case-is-distinct", "status", "$v4", OWNER.upper()),
        step("set-other-user", "set", "$v4", "$other", "$password"),
        step("other-user-key", "key", "$v4", "$other", decrypt=repos["v4"]["decrypt"]),
        step("other-repo-isolation", "status", "$v2", "$other"),
        step("revoke-owner", "unset", "$v4", "$owner"),
        step("revoke-owner-again", "unset", "$v4", "$owner"),
        step("revoked-owner-status", "status", "$v4", "$owner"),
        step("revoked-owner-key", "key", "$v4", "$owner"),
        step("other-user-key-survives", "key", "$v4", "$other", decrypt=repos["v4"]["decrypt"]),
        step("null-password", "set", "$v4", "$owner", None),
        step("null-repo", "key", None, "$owner"),
    ))
    return {"profiles": {"encrypted-repos-with-management": {
        "snapshot": "permissions",
        "management": True,
        "config_append": "[fileserver]\nuse_go_fileserver = false",
        "archive": {"path": archive.name, "sha256": file_sha256(archive)},
        "symbols": symbols,
        "steps": steps,
        "after_restart": [
            step("restart-clears-owner-key", "key", "$v2", "$owner"),
            step("restart-clears-other-user-key", "key", "$v4", "$other"),
            step("restart-clears-status", "status", "$v4-argon2id", "$owner"),
            step("unlock-after-restart", "set", "$v4-argon2id", "$owner", "$password"),
            step("key-after-restart", "key", "$v4-argon2id", "$owner",
                 decrypt=repos["v4-argon2id"]["decrypt"]),
        ],
    }}}


def generate(binary, v2, out):
    out.mkdir(exist_ok=True)
    scenario, _ = load_scenarios(v2, "permissions")
    with TemporaryDirectory(prefix="sf-enc-", dir="/tmp") as directory:
        root = Path(directory) / "fixture"
        prepare(v2, scenario, root)
        repos = {}
        with server(binary, root) as (client, _):
            plain = client.seafile_create_repo("Plain control", "Synthetic", OWNER, None, 0, None, None)
            for name, version, algo, params in REPOSITORIES:
                repo = client.seafile_create_repo("Encrypted " + name, "Synthetic", OWNER,
                                                  PASSWORD, max(version, 2), algo, params)
                repos[name] = {"id": repo}
        install_legacy_commit(root, repos["v1"]["id"])

        source = root / NAME
        with server(binary, root) as (client, _):
            for name, version, algo, _ in REPOSITORIES:
                info = repos[name]
                repo = info["id"]
                if client.seafile_set_passwd(repo, OWNER, PASSWORD) != 0:
                    raise ValueError(f"{name} 设置合成口令失败")
                plaintext = f"SQLite encrypted fixture {name}\n密文恢复校验\n".encode()
                source.write_bytes(plaintext)
                if client.seafile_post_file(repo, str(source), "/", NAME, OWNER) != 0:
                    raise ValueError(f"{name} 上传合成明文失败")
                file_id = client.seafile_get_file_id_by_path(repo, "/" + NAME)
                (block,) = client.seafile_list_file_blocks(repo, file_id, 0, 0).splitlines()
                info["magic"] = "" if algo else json.loads(read_head(root, repo).read_text())["magic"]
                info["decrypt"] = {
                    "version": version,
                    "block": f"storage/blocks/{repo}/{block[:2]}/{block[2:]}",
                    "plaintext_sha256": sha256(plaintext).hexdigest(),
                }

        archive = out / "encryption-data.tar.gz"
        with tarfile.open(archive, mode="x:gz") as bundle:
            for path in ("data/seafile.db", "data/storage"):
                bundle.add(root / path, arcname=path)
        with (out / "encryption.json").open("x", encoding="utf-8") as output:
            json.dump(scenarios(repos, plain, archive), output, ensure_ascii=False, indent=2)
            output.write("\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("v2", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    generate(args.binary.resolve(strict=True), args.v2.resolve(strict=True), args.out.resolve())


if __name__ == "__main__":
    main()
