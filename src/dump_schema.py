"""按 work/db_key.json 里的密钥与参数，把某个 QQ 库解密并导出结构信息。

用法：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe src/dump_schema.py nt_msg.db
"""

import json
import os
import shutil
import sys

import sqlcipher3

import qq_paths

WORK = "work"
QQ_MAGIC = b"SQLite header 3\x00"


def load_key():
    info = json.load(open(os.path.join(WORK, "db_key.json"), encoding="utf-8"))
    return info["key_expr"], info["params"]


def strip_prefix(src, dst):
    """去掉 QQ 的假头，得到真正的 SQLCipher 库；返回前缀长度。"""
    with open(src, "rb") as fh:
        head = fh.read(24)
        if head[:16] != QQ_MAGIC:
            prefix = 0
        else:
            prefix = int.from_bytes(head[16:18], "big")
        total = os.path.getsize(src)
        with open(dst, "wb") as out:
            if prefix:
                fh.seek(prefix)
            shutil.copyfileobj(fh, out, 16 << 20)
        print(f"  拷贝 {total/2**20:.0f} MB，前缀 {prefix}", flush=True)
        return prefix


def open_ro(path, key_expr, params):
    conn = sqlcipher3.connect("file:%s?mode=ro" % path.replace("\\", "/"), uri=True)
    conn.execute("PRAGMA key = %s" % key_expr)
    for name, value in params["pragmas"].items():
        conn.execute("PRAGMA %s = %s" % (name, value))
    conn.execute("select count(*) from sqlite_master").fetchone()
    return conn


def main():
    name = sys.argv[1] if len(sys.argv) > 1 else "nt_msg.db"
    with_counts = "counts" in sys.argv[2:]
    key_expr, params = load_key()
    plain = os.path.join(WORK, "enc_" + name)
    if not os.path.exists(plain):
        strip_prefix(os.path.join(qq_paths.db_dir(), name), plain)
    conn = open_ro(plain, key_expr, params)
    rep = open(os.path.join(WORK, "schema_%s.txt" % name), "w", encoding="utf-8")
    tables = [r[0] for r in conn.execute(
        "select name from sqlite_master where type='table' order by name")]
    print(f"{name}: {len(tables)} 张表", file=rep)
    for t in tables:
        try:
            cols = [c[1] for c in conn.execute('pragma table_info("%s")' % t)]
            if with_counts:
                cnt = conn.execute('select count(*) from "%s"' % t).fetchone()[0]
                print(f"\n[{t}] rows={cnt} cols={cols}", file=rep)
            else:
                print(f"\n[{t}] cols={cols}", file=rep)
            if with_counts or len(cols) <= 12:
                row = conn.execute('select * from "%s" limit 1' % t).fetchone()
                print("  样本: %s" % str(row)[:1500], file=rep)
        except Exception as exc:
            print(f"\n[{t}] 读取失败 {type(exc).__name__}: {exc}", file=rep)
        rep.flush()
    rep.close()
    conn.close()
    print(f"结构已写 work/schema_{name}.txt", flush=True)


if __name__ == "__main__":
    main()
