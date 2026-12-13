"""加密文件回放的固定来源、请求顺序和预期副作用。"""

from dataclasses import dataclass
import json

ALIASES = ("v1", "v2", "v3", "v4", "v2-pbkdf2", "v4-argon2id")
POST, MULTI, PUT = "seafile_post_file", "seafile_post_multi_files", "seafile_put_file"
SET, UNSET, GET = "seafile_set_passwd", "seafile_unset_passwd", "seafile_get_decrypt_key"
LOOKUP = "seafile_get_file_id_by_path"
POP = ["pop_event", "seaf_server.event"]
BLOCK = 8 << 20
SOURCE = "/tmp/encrypted-files/"
LOCKED = (500, "Passwd is not set")
NO_INPUT = (503, "Invalid input file")
NEW = "正文.dat"
LARGE = BLOCK + 19


def sample(size):
    # 二进制含零字节。大文件末块与首块不同，能检出块序或跨块沿用 IV 的偏差。
    body = bytes(range(251))
    return body * (size // len(body)) + body[:size % len(body)]


@dataclass(frozen=True)
class Upload:
    label: str
    alias: str
    method: str
    sizes: tuple
    names: tuple = (NEW,)
    output: tuple = ()
    user: str = "$owner"
    error: tuple | None = None
    residual: int = 0
    replace: int = 0

    @property
    def indexed(self):
        return self.sizes[:self.residual] if self.error else self.sizes

    def request(self):
        prefix = [self.method, "$" + self.alias]
        if self.method == MULTI:
            paths = [SOURCE + str(i) for i in range(len(self.sizes))]
            return [*prefix, "/", json.dumps(self.names), json.dumps(paths), self.user, self.replace]
        args = [*prefix, SOURCE + "0", "/", self.names[0], self.user]
        return args + [None] if self.method == PUT else args

    def response(self, files):
        if self.error:
            return {"ret": -1 if self.method == POST else None, "err_code": self.error[0], "err_msg": self.error[1]}
        if self.method == POST:
            return {"ret": 0}
        if self.method == PUT:
            return {"ret": files[self.sizes[0]]["id"]}
        rows = [{"name": n, "id": files[s]["id"], "size": s} for n, s in zip(self.output, self.sizes, strict=True)]
        return {"ret": json.dumps(rows, ensure_ascii=False)}

    def description(self):
        name = self.names[0]
        if self.method == PUT:
            return f'Modified "{name}"'
        if self.method == POST:
            return f'Added "{name}"'
        suffix = f" and {len(self.names) - 1} more files" if len(self.names) > 1 else ""
        return f'Added "{name}"{suffix}.'


def cold():
    for kind, method in (("post", POST), ("put", PUT)):
        yield Upload(kind + "-no-input", "v1", method, (None,), error=NO_INPUT)
        yield Upload(kind + "-invalid", "v1", method, (8,), ("a/b",), error=(503, "Invalid filename"))
        yield Upload(kind + "-cold", "v1", method, (8,), ("sealed.txt",), error=LOCKED)
    yield Upload("put-absent", "v1", PUT, (8,), error=(503, "file does not exist"))
    yield Upload("multi-invalid", "v1", MULTI, (None,), ("a/b",), error=(517, "a/b"))
    yield Upload("multi-cold", "v1", MULTI, (None,), error=LOCKED)


def writes(phase):
    if phase == "after_c_handoff":
        for alias in ALIASES:
            yield Upload("c-put-" + alias, alias, PUT, (49,), output=(NEW,))
        return
    if phase != "steps":
        return
    yield Upload("other-user", "v2", POST, (9,), user="$other", error=LOCKED)
    yield Upload("multi-partial", "v2", MULTI, (23, None), ("orphan", "missing"),
                 error=(500, "Failed to index blocks"), residual=1)
    for alias in ALIASES:
        yield Upload("post-" + alias, alias, POST, (16,), output=(NEW,))
        yield Upload("put-same-" + alias, alias, PUT, (16,))
        size = LARGE if alias == "v4" else 33
        yield Upload("put-" + alias, alias, PUT, (size,), output=(NEW,))
        yield Upload("multi-" + alias, alias, MULTI, (0, 15, 17), ("empty", "edge", "edge"),
                     ("empty", "edge", "edge (1)"))
    yield Upload("replace", "v3", MULTI, (31, 32), ("edge", "edge"), ("edge", "edge"), replace=1)


def planned_sizes(alias, phase):
    return sorted({n for w in writes(phase) if w.alias == alias for n in w.indexed})
