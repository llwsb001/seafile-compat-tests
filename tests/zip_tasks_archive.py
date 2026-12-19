"""按原始顺序校验 ZIP，保留压缩数据、权限、标志、额外字段和尾部的字节差异。"""

from email.utils import parsedate_to_datetime
import hashlib
from io import BytesIO
import re
import socket
import struct
import time
from zipfile import ZipFile

from read_rpc_matrix import require


def digest(data):
    return hashlib.sha256(data).hexdigest()


def stream_data():
    return hashlib.shake_256(b"seafile-v7-zip-stream").digest(256 * 1024 + 1)


def bodies(segments):
    return {key: b"".join(part["text"].encode() * part.get("repeat", 1) for part in parts)
            for key, parts in segments.items()}


def entries(kind, inputs, prefix="归档/"):
    a, b = inputs["content_a"], inputs["content_b"]
    return {
        "folder": [(prefix + "空/", b""), (prefix + "报告.txt", a),
                   (prefix + "b/same.txt", b), (prefix + "a/same.txt", a)],
        "empty": [(prefix, b"")],
        "multi": [("空/", b""), ("报告.txt", a), ("same.txt", b), ("same (1).txt", a)],
        "encrypted": [("归档/报告.txt", a)],
        "stream": [("stream.bin", stream_data())],
    }[kind]


def mask_timestamp(data, start, central, name, window):
    signature, fixed, lengths, field = ((b"PK\x01\x02", 46, 28, 12) if central else (b"PK\x03\x04", 30, 26, 10))
    require(data[start:start + 4] == signature, "ZIP 文件头缺失")
    namesize, extra = struct.unpack_from("<HH", data, start + lengths)
    pos = start + fixed
    require(data[pos:pos + namesize] == name, "ZIP 本地与中央目录的名称字节不符")
    pos += namesize
    end = pos + extra
    stamp = None
    while pos < end:
        tag, length = struct.unpack_from("<HH", data, pos)
        pos += 4
        if tag == 0x5455:
            require(stamp is None and length == 5 and data[pos] == 1, "ZIP 扩展时间字段不符")
            stamp, = struct.unpack_from("<I", data, pos + 1)
            require(window[0] <= stamp <= window[1], "ZIP 时间不在任务窗口内")
            data[pos + 1:pos + 5] = bytes(4)
        pos += length
    require(pos == end and stamp is not None, "ZIP 扩展字段截断或缺少时间")
    year, month, day, hour, minute, second = time.localtime(stamp)[:6]
    clock = struct.pack("<HH", hour << 11 | minute << 5 | second >> 1, (year - 1980) << 9 | month << 5 | day)
    pos = start + field
    require(data[pos:pos + 4] == clock, "ZIP DOS 时间与扩展时间不一致")
    data[pos:pos + 4] = bytes(4)
    return stamp, end


def inspect_archive(body, expected, encoding, window):
    normalized, rows, stamps = bytearray(body), [], set()
    with ZipFile(BytesIO(body)) as archive:
        cursor = archive.start_dir
        require(len(archive.infolist()) == len(expected), "ZIP 条目数量不符")
        for info, (name, content) in zip(archive.infolist(), expected):
            encoded = name.encode(encoding)
            stamp, _ = mask_timestamp(normalized, info.header_offset, False, encoded, window)
            other, cursor = mask_timestamp(normalized, cursor, True, encoded, window)
            cursor += len(info.comment)
            stamps.update((stamp, other))
            mode = info.external_attr >> 16
            require(info.is_dir() == name.endswith("/") and mode == (0o40755 if info.is_dir() else 0o100644),
                    "ZIP 文件类型或权限不符")
            require(info.file_size == len(content) and archive.read(info) == content, "ZIP 条目内容或 CRC 不符")
            rows.append({"name": name, "name_hex": encoded.hex(), "mode": mode, "flags": info.flag_bits,
                         "size": len(content), "sha256": digest(content), "crc": info.CRC,
                         "method": info.compress_type, "compressed": info.compress_size})
    require(len(stamps) == 1, "ZIP 各条目的时钟不同")
    return bytes(normalized), rows, stamps.pop()


def request_bytes(spec, path):
    extra = "".join(f"{name}: {value}\r\n" for name, value in spec.get("headers", {}).items())
    return (f"{spec['method']} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n" + extra + "\r\n").encode()


def exchange(request):
    data = bytearray()
    with socket.create_connection(("127.0.0.1", 8082), timeout=8) as sock:
        sock.sendall(request)
        while block := sock.recv(65536):
            data.extend(block)
            require(len(data) < 2_000_000, "ZIP 响应异常过大")
    return bytes(data)


def headers(raw, window, multi):
    first, *lines = raw.decode("ascii").split("\r\n")
    code = int(first.split()[1])
    require(first.startswith(f"HTTP/1.1 {code} "), "状态行不符")
    result, modified = [], None
    for line in lines:
        key, value = line.split(": ", 1)
        lower = key.lower()
        if lower == "last-modified":
            modified = int(parsedate_to_datetime(value).timestamp())
            require(value == time.strftime("%a, %d %b %Y %T GMT", time.gmtime(modified))
                    and window[0] <= modified <= window[1], f"HTTP 时间 {modified} 不在请求窗口 {window}")
            value = "<http-date>"
        if lower == "content-disposition" and multi:
            dates = re.findall(r"documents-export-(\d{4}-\d{2}-\d{2})\.zip", value)
            require(len(dates) == 2 and dates[0] == dates[1] and dates[0] in
                    {time.strftime("%Y-%m-%d", time.localtime(t)) for t in window}, "多选下载日期不符")
            value = value.replace(dates[0], "<date>")
        if code == 304 and lower == "content-length" and value == "0":
            continue
        result.append([lower, value])
    result.sort()
    normalized = "\r\n".join([f"HTTP/1.1 {code}", *(k + ": " + v for k, v in result)]).encode("ascii")
    require((modified is not None) == (code == 200), "Last-Modified 有无不符")
    return code, result, normalized, modified
