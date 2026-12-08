"""把 QQ 的加密库导成一份明文工作库（群消息 + 群名 + 昵称）。

关键点：拷贝时把 -wal / -shm 一起带上，并对副本允许 WAL 恢复，
否则只拷主文件会读到撕裂页（database disk image is malformed）。
QQ 的 1024 字节假头只加在主库上，WAL 页按页号映射到去掉假头之后的偏移，所以一起搬过去可用。
"""

import hashlib
import json
import os
import shutil
import sqlite3
import struct
import sys
import time

import sqlcipher3

import qq_paths

WORK = "work"
QQ_MAGIC = b"SQLite header 3\x00"
OUT = os.path.join(WORK, "qqchat.sqlite")
SNAP = os.path.join(WORK, "snap")
PROGRESS = os.path.join(WORK, "snap_progress.json")
GRAB_CHUNK = 8 << 20


def db_dir():
    path = qq_paths.db_dir()
    if not path:
        raise RuntimeError("没找到 QQ 的 nt_qq 目录：设环境变量 QQ_NT_QQ_DIR，"
                           "或在 work/config.json 填 qq_root，或在面板「设置 → 数据解密」里选")
    return path


def key_info():
    with open(os.path.join(WORK, "db_key.json"), encoding="utf-8") as handle:
        return json.load(handle)


def write_progress(stage, pct):
    """整库拷贝这类长活给面板报个进度，读侧按新鲜度决定显不显示。"""
    os.makedirs(WORK, exist_ok=True)
    tmp = PROGRESS + ".tmp"
    payload = {"stage": stage, "pct": round(pct, 1), "updated": int(time.time())}
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        os.replace(tmp, PROGRESS)
    except OSError:
        pass


def read_progress(max_age=45):
    try:
        with open(PROGRESS, encoding="utf-8") as handle:
            info = json.load(handle)
    except (OSError, ValueError):
        return None
    if int(time.time()) - int(info.get("updated") or 0) > max_age:
        return None
    return info


def _grab(src, dst, strip=False, paced=""):
    """拷库文件；paced 给 GB 级主库分片让出 IO 队列并回报进度，避免面板被饿死。"""
    with open(src, "rb") as handle:
        magic = handle.read(16)
    if strip and magic == QQ_MAGIC:
        with open(src, "rb") as handle:
            handle.seek(16)
            prefix = int.from_bytes(handle.read(2), "big")
        total = max(1, os.path.getsize(src) - prefix)
        done = 0
        ticks = 0
        with open(src, "rb") as source, open(dst, "wb") as target:
            source.seek(prefix)
            while True:
                block = source.read(GRAB_CHUNK)
                if not block:
                    break
                target.write(block)
                done += len(block)
                if paced:
                    ticks += 1
                    if ticks % 4 == 0 or done >= total:
                        write_progress(paced, done * 100.0 / total)
                    time.sleep(0.02)
        if paced:
            write_progress(paced, 100)
    else:
        shutil.copyfile(src, dst)


def hot_copy(name, retries=4):
    """WAL 三明治热拷贝：主库只有在拷贝前后 WAL 未变化时才是一致的。

    只拷主库会读到撕裂页（quick_check 报 2nd reference to page），
    带上前后的 WAL 才能让 SQLite 自己恢复出一致视图。
    """
    os.makedirs(SNAP, exist_ok=True)
    main_src = os.path.join(db_dir(), name)
    wal_src = main_src + "-wal"
    main_dst = os.path.join(SNAP, name)
    for attempt in range(1, retries + 1):
        t0 = time.time()
        if os.path.exists(wal_src):
            _grab(wal_src, os.path.join(SNAP, "wal_a"), strip=False)
        big = os.path.getsize(main_src) > (200 << 20)
        _grab(main_src, main_dst, strip=True, paced=(f"重建 {name} 快照" if big else ""))
        if os.path.exists(wal_src):
            _grab(wal_src, os.path.join(SNAP, "wal_b"), strip=False)
            a = os.path.getsize(os.path.join(SNAP, "wal_a"))
            b = os.path.getsize(os.path.join(SNAP, "wal_b"))
            same = a == b and open(os.path.join(SNAP, "wal_a"), "rb").read(4096) == \
                open(os.path.join(SNAP, "wal_b"), "rb").read(4096)
            if not same:
                print(f"  第{attempt}次：WAL 在拷贝期间变了，主库可能不一致，重试", flush=True)
                continue
            shutil.copyfile(os.path.join(SNAP, "wal_a"), main_dst + "-wal")
        else:
            for junk in (main_dst + "-wal", os.path.join(SNAP, "wal_a"), os.path.join(SNAP, "wal_b")):
                if os.path.exists(junk):
                    os.remove(junk)
        for junk in (main_dst + "-shm", os.path.join(SNAP, "wal_a"), os.path.join(SNAP, "wal_b")):
            if os.path.exists(junk):
                os.remove(junk)
        print(f"  热拷 {name} {os.path.getsize(main_src)/2**20:.0f}MB 第{attempt}次 用时 {time.time()-t0:.0f}s", flush=True)
        return main_dst
    raise RuntimeError(f"{name} 连续 {retries} 次拷不到一致快照")


def _sig(path):
    try:
        st = os.stat(path)
        return [st.st_size, st.st_mtime_ns]
    except OSError:
        return None


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.digest()


def _wal_header(path):
    try:
        with open(path, "rb") as handle:
            data = handle.read(32)
        if len(data) < 32:
            return None
        magic, _version, _page_size, _checkpoint, salt1, salt2, _c1, _c2 = struct.unpack(">8I", data)
        if magic not in (0x377F0682, 0x377F0683):
            return None
        return [salt1, salt2]
    except OSError:
        return None


def _copy_wal(src, dst):
    if not os.path.exists(src):
        for suffix in ("", "-shm"):
            if os.path.exists(dst + suffix):
                os.remove(dst + suffix)
        return True
    a, b = dst + ".a", dst + ".b"
    for _ in range(3):
        shutil.copyfile(src, a)
        shutil.copyfile(src, b)
        same = os.path.getsize(a) == os.path.getsize(b)
        if same:
            same = _sha256_file(a) == _sha256_file(b)
        if same:
            if os.path.exists(dst + "-shm"):
                os.remove(dst + "-shm")
            os.replace(b, dst)
            if os.path.exists(a):
                os.remove(a)
            return True
    for path in (a, b):
        if os.path.exists(path):
            os.remove(path)
    return False


def sync_snapshot(name, force=False, validate=None):
    """维护持久快照：主库只在扩容/checkpoint 时刷新，平时只同步 WAL。"""
    os.makedirs(SNAP, exist_ok=True)
    src = os.path.join(db_dir(), name)
    wal = src + "-wal"
    dst = os.path.join(SNAP, name)
    state_path = os.path.join(SNAP, name + ".state.json")
    try:
        with open(state_path, encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, json.JSONDecodeError):
        state = {}
    main_sig = _sig(src)
    wal_sig = _sig(wal)
    wal_header = _wal_header(wal)
    old_main = state.get("main")
    old_wal_size = state.get("wal_size") or 0
    old_wal_header = state.get("wal_header")
    had_wal = old_wal_header is not None
    checkpointed = bool(old_wal_size and (not wal_sig or wal_sig[0] < old_wal_size))
    if not old_main:
        checkpointed = False
    main_changed = (force or not os.path.exists(dst) or not old_main
                    or not main_sig or checkpointed or "wal_header" not in state)
    if had_wal and wal_header != old_wal_header:
        main_changed = True
    if not had_wal and wal_header is not None and main_sig != old_main:
        main_changed = True
    if not main_changed and not wal_sig and main_sig != old_main:
        main_changed = True
    if not main_changed and wal_sig == state.get("wal"):
        return dst, {"changed": False, "main": False, "wal_bytes": 0}
    t0 = time.time()
    if main_changed:
        tmp = dst + ".tmp"
        for attempt in range(3):
            before_main = _sig(src)
            before_wal_sig = _sig(wal)
            before_wal_header = _wal_header(wal)
            try:
                _grab(src, tmp, strip=True)
                if _sig(src) != before_main:
                    raise RuntimeError("主库在拷贝期间发生变化")
                if not _copy_wal(wal, tmp + "-wal"):
                    raise RuntimeError("WAL 在拷贝期间持续变化")
                after_wal_sig = _sig(wal)
                if before_wal_sig and after_wal_sig and after_wal_sig[0] < before_wal_sig[0]:
                    raise RuntimeError("WAL 在拷贝期间缩短")
                if _wal_header(wal) != before_wal_header:
                    raise RuntimeError("WAL 在拷贝期间重置")
                if validate and not validate(tmp):
                    raise RuntimeError("新快照校验失败")
            except Exception:
                for suffix in ("", "-wal", "-shm", "-wal.a", "-wal.b"):
                    if os.path.exists(tmp + suffix):
                        os.remove(tmp + suffix)
                if attempt == 2:
                    raise RuntimeError(f"{name} 连续 3 次拷不到一致快照") from None
                continue
            main_sig = before_main
            wal_header = before_wal_header
            break
        for suffix in ("-wal", "-shm"):
            if os.path.exists(dst + suffix):
                os.remove(dst + suffix)
        os.replace(tmp, dst)
        if os.path.exists(tmp + "-wal"):
            os.replace(tmp + "-wal", dst + "-wal")
    elif not _copy_wal(wal, dst + "-wal"):
        raise RuntimeError(f"{name} WAL 正在切换，本轮沿用上一份快照")
    if validate and not main_changed and not validate(dst):
        raise RuntimeError(f"{name} WAL 快照校验失败")
    tmp_state = state_path + ".tmp"
    with open(tmp_state, "w", encoding="utf-8") as handle:
        json.dump({"main": main_sig if main_changed else old_main,
                   "wal": wal_sig, "wal_header": wal_header,
                   "wal_size": wal_sig[0] if wal_sig else 0,
                   "updated": int(time.time())}, handle)
    os.replace(tmp_state, state_path)
    return dst, {"changed": True, "main": main_changed,
                 "wal_bytes": wal_sig[0] if wal_sig else 0,
                 "secs": round(time.time() - t0, 2)}


def open_enc(path, readonly=False):
    info = key_info()
    target = f"file:{path.replace(os.sep, '/')}?mode=ro" if readonly else path
    conn = sqlcipher3.connect(target, uri=readonly)
    conn.execute("PRAGMA key = %s" % info["key_expr"])
    for k, v in info["params"]["pragmas"].items():
        conn.execute("PRAGMA %s = %s" % (k, v))
    return conn


def check(conn, label):
    try:
        bad = [r[0] for r in conn.execute("pragma quick_check") if "ok" not in r[0].lower()]
    except sqlcipher3.DatabaseError as exc:
        print(f"  {label} quick_check 抛错: {exc}（按行分块搬运时自动跳过坏页）", flush=True)
        return False
    print(f"  {label} quick_check: {'一致' if not bad else bad[0][:160]}", flush=True)
    return not bad


SELECT = '''select rowid, "40027", "40050", "40020", "40010", coalesce("41704",0), "41701",
    coalesce("41702",'')||'|'||coalesce("41703",'')||'|'||coalesce("41704",'')
     ||'|'||coalesce("41705",'')||'|'||coalesce("41706",'')||'|'||coalesce("41707",''),
    "40001"
    from group_msg_fts where rowid > ? order by rowid limit ?'''
INSERT = """insert or replace into msg
    (rowid,code,ts,uid,sender,kind,sub,text,extra,srcid) values (?,?,?,?,?,?,?,?,?,?)"""


SELECT_DOWN = '''select rowid, "40027", "40050", "40020", "40010", coalesce("41704",0), "41701",
    coalesce("41702",'')||'|'||coalesce("41703",'')||'|'||coalesce("41704",'')
     ||'|'||coalesce("41705",'')||'|'||coalesce("41706",'')||'|'||coalesce("41707",''),
    "40001"
    from group_msg_fts where rowid < ? and rowid > ? order by rowid desc limit ?'''


def move_down(src, plain, stop_at, chunk=60000):
    """从最新往回搬，补上 ascending 被坏页卡住的后面一段。"""
    hi = src.execute("select max(rowid) from group_msg_fts").fetchone()[0]
    if hi is None:
        return 0
    hi += 1
    moved = 0
    while hi > stop_at:
        try:
            rows = src.execute(SELECT_DOWN, (hi, stop_at, chunk)).fetchall()
        except sqlcipher3.DatabaseError:
            if chunk > 1:
                chunk = max(1, chunk // 8)
                print(f"    下行 rowid<{hi} 块缩到 {chunk}", flush=True)
                continue
            try:
                nxt = src.execute("select max(rowid) from group_msg_fts where rowid < ? and rowid > ?",
                                  (hi, stop_at)).fetchone()[0]
            except sqlcipher3.DatabaseError:
                print(f"    下行到 rowid>{stop_at} 附近也撞上坏页，缺口留空", flush=True)
                break
            if nxt is None or nxt == hi - 1:
                break
            hi = nxt
            print(f"    下行跳过坏行 rowid={hi}", flush=True)
            chunk = 60000
            continue
        if not rows:
            break
        plain.executemany(INSERT, [(r[0], r[1], r[2], r[3], "", r[4], r[5], r[6], r[7], r[8]) for r in rows])
        moved += len(rows)
        hi = rows[-1][0]
        chunk = 60000
        plain.commit()
        print(f"    下行累计 {moved} 行，到 rowid={hi}", flush=True)
    plain.commit()
    return moved


def move_rows(src, plain, watermark, chunk=60000, verbose=True, base=60000, collect=False):
    """按 rowid 增量搬运。QQ 自己的库有个别页被重复引用，
    整表扫描会报 malformed，所以分块取、坏块逐级缩小，仍读不出的行直接跳过。
    """
    say = print if verbose else quiet
    moved = skipped = 0
    moved_ids = []
    lo = watermark
    while True:
        try:
            rows = src.execute(SELECT, (lo, chunk)).fetchall()
        except sqlcipher3.DatabaseError:
            if chunk > 1:
                chunk = max(1, chunk // 8)
                say(f"    rowid>{lo} 整块读不出，块缩到 {chunk}", flush=True)
                continue
            try:
                bad = src.execute("select min(rowid) from group_msg_fts where rowid > ?", (lo,)).fetchone()[0]
            except sqlcipher3.DatabaseError:
                say(f"    rowid>{lo} 之后主键树也读不出，交给下行补", flush=True)
                break
            if bad is None or bad == lo:
                break
            lo = bad
            skipped += 1
            chunk = base
            say(f"    跳过坏行 rowid={bad}", flush=True)
            continue
        if not rows:
            break
        plain.executemany(INSERT, [(r[0], r[1], r[2], r[3], "", r[4], r[5], r[6], r[7], r[8]) for r in rows])
        moved += len(rows)
        moved_ids.extend(r[0] for r in rows)
        lo = rows[-1][0]
        chunk = base
        plain.commit()
        say(f"    累计 {moved} 行，水位 rowid={lo}", flush=True)
    plain.commit()
    if collect:
        return moved, skipped, lo, moved_ids
    return moved, skipped, lo


def quiet(*args, **kwargs):
    pass


def main():
    steps = (sys.argv[1] if len(sys.argv) > 1 else "fts").split(",")
    plain = sqlite3.connect(OUT)
    plain.execute("PRAGMA journal_mode=WAL")
    plain.execute("""create table if not exists grp(
        code integer primary key, name text, member_cnt integer, created integer)""")
    plain.execute("""create table if not exists msg(
        rowid integer primary key, code integer, ts integer, uid text, sender text,
        kind integer, sub integer, text text, extra text, srcid integer)""")
    msg_cols = {r[1] for r in plain.execute("pragma table_info(msg)")}
    if "srcid" not in msg_cols:
        plain.execute("alter table msg add column srcid integer")
    plain.execute("create index if not exists msg_ts on msg(ts)")
    plain.execute("create index if not exists msg_code on msg(code)")
    plain.execute("""create table if not exists person(
        uid text primary key, uin integer, nick text)""")

    if "fts" in steps:
        src = open_enc(hot_copy("group_msg_fts.db"))
        check(src, "group_msg_fts")
        total = src.execute("select count(*) from group_msg_fts").fetchone()[0]
        wm = plain.execute("select coalesce(max(rowid),0) from msg").fetchone()[0]
        print(f"  源表 {total} 行，水位 {wm}，开始搬运", flush=True)
        t0 = time.time()
        moved, skipped, wm = move_rows(src, plain, wm)
        down = move_down(src, plain, wm)
        print(f"  上行 {moved} / 下行 {down} / 跳过 {skipped}，用时 {time.time()-t0:.0f}s，"
              f"库内共 {plain.execute('select count(*) from msg').fetchone()[0]} 行", flush=True)
        src.close()

    if "groups" in steps:
        src = open_enc(hot_copy("group_info.db"))
        check(src, "group_info")
        src.execute("attach database ? as out key ''", (OUT,))
        src.execute("""insert or replace into out.grp(code,name,member_cnt,created)
            select "60001", "60007", "60006", "60017" from group_list""")
        src.commit()
        src.close()
        plain.commit()
        print("  群清单:", plain.execute("select count(*) from grp").fetchone()[0], flush=True)

    if "nicks" in steps:
        src = open_enc(hot_copy("profile_info.db"))
        check(src, "profile_info")
        src.execute("attach database ? as out key ''", (OUT,))
        src.execute("""insert or replace into out.person(uid,uin,nick)
            select "1000", "1002", coalesce("20002","20009",'') from profile_info_v6
            where "1000" is not null""")
        src.commit()
        src.close()
        plain.commit()
        print("  昵称:", plain.execute("select count(*) from person").fetchone()[0], flush=True)

    plain.close()
    print("已写", OUT, f"({os.path.getsize(OUT)/2**20:.0f} MB)", flush=True)


if __name__ == "__main__":
    main()
