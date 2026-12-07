"""对解密后的 QQ 库跑任意 SQL，方便逐步摸清结构。

用法：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe src/sql.py group_info.db "select * from group_list limit 3"
库名可省 work/enc_ 前缀；加 --blob 显示字节列。
"""

import json
import os
import sys

import sqlcipher3

WORK = "work"


def open_db(name):
    info = json.load(open(os.path.join(WORK, "db_key.json"), encoding="utf-8"))
    path = os.path.join(WORK, "enc_" + name)
    conn = sqlcipher3.connect("file:%s?mode=ro" % path.replace("\\", "/"), uri=True)
    conn.execute("PRAGMA key = %s" % info["key_expr"])
    for k, v in info["params"]["pragmas"].items():
        conn.execute("PRAGMA %s = %s" % (k, v))
    return conn


def show(value, as_blob):
    if isinstance(value, bytes) and not as_blob:
        return "BLOB(%d):%s" % (len(value), value[:60].hex())
    return repr(value)


def main():
    args = [a for a in sys.argv[1:] if a != "--blob"]
    as_blob = "--blob" in sys.argv[1:]
    name, sql = args[0], args[1]
    conn = open_db(name)
    cur = conn.execute(sql)
    cols = [d[0] for d in cur.description] if cur.description else []
    print("cols:", cols)
    n = 0
    for row in cur:
        n += 1
        print(" | ".join(show(v, as_blob) for v in row))
    print(f"-- {n} 行 --")
    conn.close()


if __name__ == "__main__":
    main()
