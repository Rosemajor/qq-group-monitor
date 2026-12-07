"""用候选密钥爆破验证 QQ NT 加密库。

只做小文件的一次性拷贝（去掉 QQ 的 1024 字节假头），再逐个候选 + 参数组合试开。
"""

import json
import os
import shutil
import sys
import time

import sqlcipher3

import qq_paths

WORK = "work"
QQ_MAGIC = b"SQLite header 3\x00"

# SQLCipher 参数组合，按 QQ NT 社区经验排序（kdf_iter=4000 最可能）
PARAM_SETS = [
    {"label": "p4096/i4000/hmac512/kdf512",
     "pragmas": {"cipher_page_size": 4096, "kdf_iter": 4000,
                 "cipher_hmac_algorithm": "HMAC_SHA512", "cipher_kdf_algorithm": "PBKDF2_HMAC_SHA512"}},
    {"label": "p4096/i4000/hmac1/kdf1",
     "pragmas": {"cipher_page_size": 4096, "kdf_iter": 4000,
                 "cipher_hmac_algorithm": "HMAC_SHA1", "cipher_kdf_algorithm": "PBKDF2_HMAC_SHA1"}},
    {"label": "p4096/i4000/hmac1/kdf512",
     "pragmas": {"cipher_page_size": 4096, "kdf_iter": 4000,
                 "cipher_hmac_algorithm": "HMAC_SHA1", "cipher_kdf_algorithm": "PBKDF2_HMAC_SHA512"}},
    {"label": "p1024/i4000/hmac1/kdf1",
     "pragmas": {"cipher_page_size": 1024, "kdf_iter": 4000,
                 "cipher_hmac_algorithm": "HMAC_SHA1", "cipher_kdf_algorithm": "PBKDF2_HMAC_SHA1"}},
    {"label": "compat=2", "pragmas": {"cipher_compatibility": 2}},
    {"label": "compat=3", "pragmas": {"cipher_compatibility": 3}},
    {"label": "compat=4", "pragmas": {"cipher_compatibility": 4}},
    {"label": "p4096/i256000/hmac512/kdf512",
     "pragmas": {"cipher_page_size": 4096, "kdf_iter": 256000,
                 "cipher_hmac_algorithm": "HMAC_SHA512", "cipher_kdf_algorithm": "PBKDF2_HMAC_SHA512"}},
]


def strip_prefix(src, dst):
    """去掉 QQ 自己的 1024 字节假头，得到真正的 SQLCipher 库。"""
    with open(src, "rb") as fh:
        head = fh.read(24)
        if head[:16] != QQ_MAGIC:
            shutil.copyfile(src, dst)
            return 0
        prefix = int.from_bytes(head[16:18], "big")
        fh.seek(prefix)
        with open(dst, "wb") as out:
            shutil.copyfileobj(fh, out)
        return prefix


def try_open(path, key_expr, params):
    uri = "file:" + path.replace("\\", "/") + "?mode=ro"
    try:
        conn = sqlcipher3.connect(uri, uri=True)
    except sqlcipher3.DatabaseError:
        return None
    try:
        conn.execute("PRAGMA key = %s" % key_expr)
        for name, value in params["pragmas"].items():
            conn.execute("PRAGMA %s = %s" % (name, value))
        return [r[0] for r in conn.execute("select name from sqlite_master limit 8")]
    except sqlcipher3.DatabaseError:
        return None
    finally:
        conn.close()


def quote(text):
    return "'%s'" % text.replace("'", "''")


def randomness(text):
    classes = sum(any(c in set(cls) for c in text)
                  for cls in ("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
                              "0123456789"))
    distinct = len(set(text))
    return classes * 100 + distinct * 3 + (1 if any(not c.isalnum() for c in text) else 0)


def main():
    data = json.load(open(os.path.join(WORK, "key_candidates.json"), encoding="utf-8"))
    phrases = sorted(set(data["passphrase_candidates"]), key=randomness, reverse=True)
    rawhex = sorted(set(data["raw_hex_keys"]))
    keys = [(quote(k), k) for k in phrases] + [('"x\'%s\'"' % k, "raw:" + k) for k in rawhex]
    print(f"口令候选 {len(phrases)} + raw-hex 候选 {len(rawhex)} = {len(keys)} 次尝试/参数组", flush=True)

    probes = []
    for name in ("settings.db",):
        src = os.path.join(qq_paths.db_dir(), name)
        if not os.path.exists(src):
            continue
        dst = os.path.join(WORK, f"probe_{name}")
        prefix = strip_prefix(src, dst)
        probes.append((name, dst))
        print(f"探针 {name}: 前缀={prefix} 大小={os.path.getsize(dst)}", flush=True)

    for params in PARAM_SETS:
        t0 = time.time()
        for idx, (expr, shown) in enumerate(keys, 1):
            for name, path in probes:
                rows = try_open(path, expr, params)
                if rows:
                    print(f"\n命中! key={shown!r} params={params['label']} 库={name}", flush=True)
                    print("表: %s" % rows, flush=True)
                    json.dump({"key_expr": expr, "key": shown, "params": params,
                               "db": name, "tables": rows},
                              open(os.path.join(WORK, "db_key.json"), "w", encoding="utf-8"),
                              ensure_ascii=False, indent=2)
                    return 0
            if idx % 5000 == 0:
                print(f"  [{params['label']}] {idx}/{len(keys)} 用时 {time.time()-t0:.0f}s", flush=True)
        print(f"[{params['label']}] 全试 {len(keys)} 个，耗时 {time.time()-t0:.1f}s", flush=True)

    print("所有参数组合都没命中：密钥形态或参数与假设不符", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
