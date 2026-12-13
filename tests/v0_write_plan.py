"""复用阶段 1 已由原版确认的 CDC 输入。其余小文件各只产生一个块。"""

from dataclasses import dataclass
from hashlib import shake_256
import json

PLAIN, SEALED = ALIASES = ("legacy", "sealed")
DIR, EMPTY = "seafile_post_dir", "seafile_post_empty_file"
POST, MULTI, PUT = "seafile_post_file", "seafile_post_multi_files", "seafile_put_file"
RENAME, DELETE = "seafile_rename_file", "seafile_del_file"
LARGE, CUT, MAX = 23 << 20, (6 << 20) + 115, 10 << 20
SOURCE = "/tmp/v0-write/"
OUTER, INNER = "资料", "目录"
FOLDER = "/" + OUTER + "/" + INNER
DEMO, FINAL, BLANK = "分块.bin", "改名.bin", "空.txt"


def sample(size):
    if size == LARGE:
        return bytes(CUT - 1) + b"\x13" + shake_256(b"v0 fixture").digest(LARGE - CUT)
    return bytes(range(size))


def chunks(body):
    if len(body) == LARGE:
        return body[:CUT], body[CUT:CUT + MAX], body[CUT + MAX:]
    return (body,) if body else ()


@dataclass(frozen=True)
class Step:
    label: str
    method: str
    names: tuple
    sizes: tuple = ()
    parent: str = FOLDER
    error: tuple | None = None
    retained: int = 0
    unchanged: bool = False

    @property
    def indexed(self):
        return self.sizes[:self.retained] if self.error else self.sizes

    @property
    def publishes(self):
        return not self.error and not self.unchanged

    @property
    def schedule(self):
        return self.publishes and self.method not in (DIR, RENAME)

    def request(self, alias):
        args = [self.method, "$" + alias]
        if self.method in (POST, PUT):
            args.extend([SOURCE + "0", self.parent, self.names[0], "$owner"])
            return args + [None] if self.method == PUT else args
        if self.method == MULTI:
            paths = [SOURCE + str(i) for i in range(len(self.sizes))]
            return [*args, self.parent, json.dumps(self.names), json.dumps(paths), "$owner", 0]
        if self.method == DELETE:
            return [*args, self.parent, json.dumps(self.names), "$owner"]
        return [*args, self.parent, *self.names, "$owner"]

    def response(self, ids):
        if self.error:
            code, message = self.error
            return {"ret": None if self.method in (PUT, MULTI) else -1, "err_code": code, "err_msg": message}
        if self.method == PUT:
            return {"ret": ids[self.sizes[0]]}
        if self.method == MULTI:
            rows = [{"name": name, "id": ids[n], "size": n} for name, n in zip(self.names, self.sizes, strict=True)]
            return {"ret": json.dumps(rows, ensure_ascii=False)}
        return {"ret": 0}

    def description(self):
        verb = {DIR: "Added directory", EMPTY: "Added", POST: "Added", MULTI: "Added",
                PUT: "Modified", RENAME: "Renamed", DELETE: "Deleted"}[self.method]
        suffix = f" and {len(self.names) - 1} more files." if self.method == MULTI else ""
        return f'{verb} "{self.names[0]}"{suffix}'


LOCKED = Step("locked", POST, ("拒绝",), (11,), "/", error=(500, "Passwd is not set"))
STEPS = (
    Step("outer", DIR, (OUTER,), parent="/"),
    Step("inner", DIR, (INNER,), parent="/" + OUTER),
    Step("empty", EMPTY, (BLANK,)),
    Step("invalid", POST, ("bad/name",), (12,), error=(503, "Invalid filename")),
    Step("partial", MULTI, ("孤立", "缺失"), (23, None), error=(500, "Failed to index blocks"), retained=1),
    Step("upload", POST, (DEMO,), (17,)),
    Step("same", PUT, (DEMO,), (17,), unchanged=True),
    Step("cdc", PUT, (DEMO,), (LARGE,)),
    Step("batch", MULTI, ("zero", "删除", "保留"), (0, 15, 16)),
    Step("rename", RENAME, (DEMO, FINAL)),
    Step("delete", DELETE, ("删除",)),
)
HANDOFF = (
    Step("C-replace", PUT, ("保留",), (33,)),
    Step("C-post", POST, ("续写",), (49,)),
)


def writes(phase):
    batch = {"steps": STEPS, "after_c_handoff": HANDOFF}.get(phase, ())
    return [(alias, step) for alias in ALIASES for step in batch]
