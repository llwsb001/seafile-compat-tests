"""v10 普通库验收的合成输入，容器和停写副本共用。"""

OWNER = "owner@example.test"
READER = "reader@example.test"
DESC = "SQLite v9 installed release fixture"
SEED = {"seed.md": b"v10 visible seed\n"}
IMPORTS = {
    "single.txt": b"v10 single import\n",
    "batch-one.txt": b"v10 first batch entry\n",
    "batch-two.txt": b"v10 second batch entry\n",
}
SINGLE = {**SEED, "single.txt": IMPORTS["single.txt"]}
FILES = {**SEED, **IMPORTS}
AFTER = {"c-continued.txt": b"v10 C continued after staged import\n"}
DEVICES = ("left", "right")
