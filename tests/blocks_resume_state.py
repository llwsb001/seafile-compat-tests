"""逐次检查块字节、分片与业务行，独立推导成功提交，停服后复算全部对象。"""

from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import runpy
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
form = SimpleNamespace(**runpy.run_path(str(HERE / "multipart_fixture.py")))
files = SimpleNamespace(**runpy.run_path(str(HERE / "blocks_resume_files.py")))
rows, require = form.rows, form.require
sql, v1 = rows.sql, rows.v1
TABLE = "WebUploadTempFiles"
# run_path 创建的专用表集合供造数、每批快照和停服导出共用。
rows.first.TABLES[TABLE] = "repo_id,file_path,tmp_file_path"
STARTS = {"first-chunk-old-mtime", "first-chunk-new-mtime", "ajax-first", "update-first", "handoff-first"}
RAW = {"raw-block-upload-with-repeat", "raw-second-block-upload"}


class History(rows.History):
    def raw(self, step):
        for part in step["http"]["multipart"]:
            require(part["name"] == "file" and self.store("blocks", part["text"].encode()) == part["filename"],
                    "按块请求中的块摘要与字节不符")

    def block_bytes(self):
        return {v1.sha1(content): content for path, content in self.objects.items() if path.startswith("blocks/")}

    def publish(self, step, record, stamp):
        http = step["http"]
        if "-blks-api/" not in http["path"]:
            return super().publish(step, record, stamp)
        sql.in_window(stamp, record["window"])
        fields = {p["name"]: p["text"] for p in http["multipart"]}
        name = fields.get("target_file", fields.get("file_name")).lstrip("/")
        write, = step["writes"]
        ids, blocks = json.loads(fields["blockids"]), self.block_bytes()
        require(ids and all(oid in blocks for oid in ids), "提交引用未上传的块")
        data = b"".join(blocks[oid] for oid in ids)
        require(len(data) == int(fields["file_size"]) and name == write["name"] and data == write["text"].encode(),
                "分块拼接顺序、文件名或大小不符")
        mtime = write["mtime"]
        if mtime is None:
            mtime = sql.in_window(record["files"][name]["mtime"], [record["window"][0], stamp])
        oid = self.store("fs", v1.fs_bytes({"block_ids": ids, "size": len(data), "type": 1, "version": 1}))
        entries = {e["name"]: e for e in self.entries}
        entries[name] = {"id": oid, "mode": 0o100644, "modifier": v1.OWNER, "mtime": mtime,
                         "name": name, "size": len(data)}
        self.entries = [entries[k] for k in sorted(entries, reverse=True)]
        # 两个入口都走 commit_file_blocks，update 使用 replace 仍生成 Added 描述，无句号。
        self.save(stamp, f'Added "{name}"')


class State(rows.State):
    def __init__(self, api, root, db, seed):
        super().__init__(api, root, db, seed)
        require(not self.rows[TABLE] and len(self.history.commits) == 1, "初始会话或提交数不符")
        history = History(self.history.repo)
        history.save(self.history.commits[0]["ctime"], "Created library")
        require(history.objects == self.history.objects, "还原后的初始提交不符")
        self.history = history
        self.temp = {}
        self.prefix = None

    def start(self, step, observed):
        require(not self.temp and not self.rows[TABLE] and len(observed) == 1, "首片前存在旧行或首片后文件数不符")
        http = step["http"]
        part, = [p for p in http["multipart"] if p["name"] == "file"]
        fields = {p["name"]: p["text"] for p in http["multipart"] if p["name"] != "file"}
        name = fields.get("target_file", part["filename"]).lstrip("/")
        key, = observed
        require(re.fullmatch(f"{files.SHARED}/{re.escape(name)}[0-9A-Za-z]{{6}}", key), "临时路径或随机后缀不符")
        self.prefix = part["text"]
        data = self.prefix.encode()
        stamp = int(datetime.fromisoformat(fields["file_mtime"]).timestamp())
        require(http["headers"]["Content-Range"] == "bytes 0-3/8" and len(data) == 4, "首片范围或内容长度不符")
        self.temp = {key: {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data),
                           "mode": 0o600, "mtime": str(stamp)}}
        sql.insert(self.rows, self.keys, TABLE, self.history.repo, "/" + name, str(files.DATA / "httptemp" / key))

    def transition(self, step, observed):
        name = step["name"]
        if name in RAW:
            self.history.raw(step)
        elif name in STARTS:
            self.start(step, observed)
        elif name == "offset-resets-on-mtime-change" or (
                step.get("writes") and "Content-Range" in step["http"].get("headers", {})):
            require(len(self.temp) == len(self.rows[TABLE]) == 1, "无分片可重置或续传")
            path = self.rows[TABLE][0][2]
            if "rpc" in step:
                require(step["rpc"][2] == path and str(step["rpc"][3]) != next(iter(self.temp.values()))["mtime"],
                        "重置查询没有改变对应文件的修改时间")
            else:
                suffix, = [p["text"] for p in step["http"]["multipart"] if p["name"] == "file"]
                write, = step["writes"]
                require(step["http"]["headers"]["Content-Range"] == "bytes 4-7/8" and len(suffix.encode()) == 4
                        and "/" + write["name"] == path and self.prefix + suffix == write["text"],
                        "续传未写入原分片或完成内容不符")
            self.temp, self.rows[TABLE], self.prefix = {}, [], None
        require(self.temp == observed, f"{name} 共享临时文件、权限、前缀字节或扩展属性不符")

    def observe(self, server, *, restart=False):
        payload = {"repo": self.history.repo}
        if restart:
            payload["restore"] = self.temp
        return server.run(HERE / "blocks_resume_files.py", payload)

    def check_disk(self, disk):
        blocks = {oid: hashlib.sha256(content).hexdigest() for oid, content in self.history.block_bytes().items()}
        require(disk == {"temp": self.temp, "blocks": blocks}, "共享分片或原始块集合不符")

    def apply(self, api, server, db, batch, report, result):
        disk = self.observe(server)
        last = batch[-1]
        self.transition(last, disk["temp"])
        super().apply(api, server, db, batch, report, result,
                      initial_blocks=last["name"] == "raw-block-upload-with-repeat")
        self.check_disk(disk)
        result["disk"][last["name"]] = disk

    def export(self, api, root, db, issued):
        data = root / "seafile-data"
        require(files.inventory(data / "httptemp") == files.without_attributes(self.temp),
                "停服后分片文件与容器内不符")
        return {**super().export(api, root, db, issued), "temp": self.temp}
