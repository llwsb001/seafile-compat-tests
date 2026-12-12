"""在 Linux 容器内使用固定字节的目录项，避免宿主改写 Unicode 或拒收非 UTF-8 名称。"""

from io import BytesIO
import tarfile

SHA256 = "77732be1e43722085246abeded4cea804be8db86a59e958507c3d2f4e7cdf594"
FILES = {
    "guide": None,
    "guide/Cafe\u0301": None,
    "guide/Cafe\u0301/re\u0301sume\u0301.txt": "模板内容\n".encode(),
    "guide/empty": None,
    "empty.txt": b"",
    "hello.txt": b"Welcome to Seafile!\n",
    "bad-\udcff": b"must be skipped",
    "dir-\udcfe": None,
    "dir-\udcfe/hidden": b"must be skipped too",
}


def archive():
    output = BytesIO()
    with tarfile.open(fileobj=output, mode="w", format=tarfile.USTAR_FORMAT, encoding="utf-8") as tar:
        for name, data in FILES.items():
            item = tarfile.TarInfo("library-template/" + name)
            if data is None:
                item.type, item.mode = tarfile.DIRTYPE, 0o755
                tar.addfile(item)
            else:
                item.size = len(data)
                tar.addfile(item, BytesIO(data))
    return output.getvalue()
