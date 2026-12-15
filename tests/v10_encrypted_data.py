"""与冻结 v10 的加密库流程使用相同的合成明文。"""

NAME = "v10-encrypted"
OWNER = "owner@example.test"
FILES = {
    "sealed.txt": b"v10 locked client and SQLite bytes\n" * (320 * 1024),
    "after-password.txt": b"v10 write after password change\n",
    "c-continued.txt": b"v10 locked C continues writing to migrated encryption format\n",
}
