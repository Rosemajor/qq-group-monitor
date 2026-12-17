"""从 QQ 原始消息元素提取图片/视频/语音元数据，并关联本机缓存与转写记录。"""

import base64
import hashlib
import json
import mmap
import os
import re
import shutil
import sqlite3
import sqlcipher3
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

import rules
import qq_paths

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(os.path.dirname(HERE), "work")
DB = os.path.join(WORK, "qqchat.sqlite")
LEGACY_MEDIA_DIR = os.path.join(WORK, "media")
PIC = qq_paths.pic_dir()
EMOJI_PIC = qq_paths.emoji_pic_dir()
PTT = qq_paths.ptt_dir()
RAW_DB = os.path.join(WORK, "enc_nt_msg.db")
RAW_STATE = os.path.join(WORK, "raw_msg_state.json")
FTS_DB = os.path.join(WORK, "snap", "group_msg_fts.db")
FILES_DB = os.path.join(WORK, "snap", "files_in_chat.db")
QQ_DATA = qq_paths.data_dir()
MARKERS = re.compile(r"\[(图片|视频|文件|语音|表情)\]")
KINDS = {2: "image", 3: "audio", 4: "video", 5: "file", 16: "voice"}
IMG_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")
RAW_DB_ERRORS = (sqlite3.DatabaseError, sqlcipher3.dbapi2.DatabaseError, MemoryError)


def refresh_paths():
    """配置改了 QQ 目录后由监控/面板调用；测试里直接 patch 常量，不需要它。"""
    global PIC, EMOJI_PIC, PTT, QQ_DATA
    PIC = qq_paths.pic_dir()
    EMOJI_PIC = qq_paths.emoji_pic_dir()
    PTT = qq_paths.ptt_dir()
    QQ_DATA = qq_paths.data_dir()


def pic_roots():
    return tuple(root for root in (PIC, EMOJI_PIC) if root)


def ensure_schema(conn):
    cols = {r[1] for r in conn.execute("pragma table_info(msg)")}
    if "srcid" not in cols:
        conn.execute("alter table msg add column srcid integer")
    cols = {r[1] for r in conn.execute("pragma table_info(media)")}
    if "md5" not in cols:
        conn.execute("alter table media add column md5 text")
    if "path" not in cols:
        conn.execute("alter table media add column path text")
    conn.execute("create index if not exists media_md5 on media(md5)")
    conn.execute("create index if not exists msg_srcid on msg(srcid)")
    if {"code", "ts"}.issubset(cols):
        conn.execute("create index if not exists msg_code_ts on msg(code,ts desc)")
    conn.execute("""create table if not exists pic_index(
        md5 text primary key, path text, mtime integer, bytes integer, ext text)""")
    pic_cols = {r[1] for r in conn.execute("pragma table_info(pic_index)")}
    if "quality" not in pic_cols:
        conn.execute("alter table pic_index add column quality integer default 0")
    conn.execute("""create table if not exists pic_content(
        path text primary key, size integer, mtime integer, md5 text not null default '')""")
    conn.execute("create index if not exists pic_content_size on pic_content(size,md5)")
    conn.execute("""create table if not exists msg_media(
        rowid integer, idx integer, kind text, name text, md5 text, sha1 text,
        bytes integer, width integer, height integer, hash text,
        primary key(rowid, idx))""")
    conn.execute("create index if not exists msg_media_hash on msg_media(hash)")
    conn.execute("""create table if not exists msg_voice(
        rowid integer primary key, md5 text, path text, sha256 text,
        duration integer default 0, status text not null default 'pending',
        text text not null default '', error text not null default '', updated integer not null default 0)""")
    conn.execute("create index if not exists msg_voice_sha on msg_voice(sha256,status)")
    conn.execute("create index if not exists msg_voice_pending on msg_voice(status,updated)")
    conn.execute("""create table if not exists media_cursor(
        source text primary key, seq integer not null default 0)""")
    conn.execute("""create table if not exists media_retry(
        rowid integer primary key, updated integer not null default 0)""")
    conn.execute("""create table if not exists auto_fetch_attempt(
        md5 text primary key, rowid integer not null, idx integer not null,
        ts integer not null default 0, ok integer not null default 0,
        reason text not null default '')""")
    conn.commit()


def pic_stem(name):
    stem = os.path.splitext(os.path.basename(name or ""))[0]
    m = re.fullmatch(r"([0-9a-fA-F]{32})(?:_(?:0|720))?", stem)
    if m:
        return m.group(1).lower()
    m = re.fullmatch(r"\{?([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\}?", stem)
    return m.group(1).replace("-", "").lower() if m else ""


def index_pic_file(conn, path, st=None):
    md5 = pic_stem(path)
    if not md5:
        return False
    st = st or os.stat(path)
    parts = path.replace("/", "\\").split("\\")
    quality = 0
    if "Ori" in parts:
        quality = 4
    elif "OriTemp" in parts:
        quality = 3
    elif "Thumb" in parts:
        quality = 2 if "_0." in path or path.endswith("_0") else 1
    conn.execute("""insert into pic_index(md5,path,mtime,bytes,ext,quality) values(?,?,?,?,?,?)
        on conflict(md5) do update set path=excluded.path,mtime=excluded.mtime,
        bytes=excluded.bytes,ext=excluded.ext,quality=excluded.quality
        where excluded.quality>pic_index.quality
           or (excluded.quality=pic_index.quality and excluded.mtime>pic_index.mtime)""",
        (md5, path, int(st.st_mtime), int(st.st_size), os.path.splitext(path)[1].lower(), quality))
    return True


def _pic_months(root, limit=None):
    try:
        months = sorted((m for m in os.listdir(root) if re.fullmatch(r"\d{4}-\d{2}", m)), reverse=True)
    except OSError:
        return []
    return months if limit is None else months[:limit]


def _pic_files(months_back=None):
    """新月份优先遍历本机图片缓存目录，遍历预算交给调用方控制。"""
    for root in pic_roots():
        if not os.path.isdir(root):
            continue
        for month in _pic_months(root, months_back):
            for sub in ("Ori", "OriTemp", "Thumb", "ThumbTemp"):
                folder = os.path.join(root, month, sub)
                if not os.path.isdir(folder):
                    continue
                try:
                    with os.scandir(folder) as it:
                        for ent in it:
                            try:
                                if ent.is_file():
                                    yield ent.path, ent.stat()
                            except OSError:
                                continue
                except OSError:
                    continue


def _index_content_sig(conn, path, st):
    row = conn.execute("select mtime,size from pic_content where path=?", (path,)).fetchone()
    if row and row[0] == int(st.st_mtime) and row[1] == int(st.st_size):
        return
    conn.execute("insert or replace into pic_content(path,size,mtime,md5) values(?,?,?,'')",
                 (path, int(st.st_size), int(st.st_mtime)))


def index_pic_tree(conn, months_back=None, budget=0.0):
    """登记图片缓存的文件名索引和「路径+字节+时间」指纹；budget 让它能切成小口跑。"""
    ensure_schema(conn)
    started = time.time()
    named = visited = 0
    complete = True
    for path, st in _pic_files(months_back):
        if index_pic_file(conn, path, st):
            named += 1
        _index_content_sig(conn, path, st)
        visited += 1
        if visited % 2000 == 0:
            conn.commit()
            if budget and time.time() - started >= budget:
                complete = False
                break
    conn.commit()
    return {"named": named, "visited": visited, "complete": complete,
            "secs": round(time.time() - started, 1)}


def index_pic_names(conn):
    return index_pic_tree(conn)["named"]


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def md5_file(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def media_dir():
    return rules.cache_paths()["media"]


def media_file_path(hash_value, ext, stored_path=""):
    name = hash_value + ext
    candidates = []
    if stored_path:
        candidates.append(stored_path)
    candidates.append(os.path.join(media_dir(), hash_value[:2], name))
    candidates.append(os.path.join(LEGACY_MEDIA_DIR, hash_value[:2], name))
    for path in candidates:
        if os.path.isfile(path):
            return path
    return candidates[0]


def media_add_path(conn, path, md5="", count_copy=False):
    st = os.stat(path)
    h = md5.lower() if re.fullmatch(r"[0-9a-f]{32}", md5 or "") else sha256_file(path)
    row = conn.execute("select hash from media where hash=?", (h,)).fetchone()
    if row:
        conn.execute("""update media set copies=copies+?,mtime=max(mtime,?),
            md5=coalesce(nullif(md5,''),?) where hash=?""",
            (1 if count_copy else 0, int(st.st_mtime), md5 or None, h))
        return h
    ext = os.path.splitext(path)[1].lower() or ".jpg"
    dst_dir = os.path.join(media_dir(), h[:2])
    os.makedirs(dst_dir, exist_ok=True)
    dst = os.path.join(dst_dir, h + ext)
    if not os.path.exists(dst):
        try:
            os.link(path, dst)
        except OSError:
            shutil.copy2(path, dst)
    conn.execute("""insert or replace into media(hash,ext,bytes,copies,mtime,src,md5,path)
        values(?,?,?,?,?,?,?,?)""", (h, ext, st.st_size, 1, int(st.st_mtime), path, md5 or None, dst))
    return h


def find_qq_voice(md5, ts):
    """只查本机 QQ 已缓存的 AMR；查不到就留 missing，绝不触发网络下载。"""
    if not re.fullmatch(r"[0-9a-f]{32}", md5 or ""):
        return ""
    if not os.path.isdir(PTT):
        return ""
    months = {time.strftime("%Y-%m", time.localtime(ts)), time.strftime("%Y-%m", time.localtime())}
    for month in months:
        for folder in ("Ori", "OriTemp", "Thumb", "ThumbTemp"):
            for ext in (".amr", ".silk", ""):
                path = os.path.join(PTT, month, folder, md5 + ext)
                if os.path.isfile(path):
                    return path
    return ""


def find_qq_image(md5, name, ts):
    if not md5:
        return ""
    ext = os.path.splitext(name or "")[1].lower()
    if ext not in IMG_EXTS:
        ext = ".jpg"
    months = set()
    try:
        message_month = time.localtime(ts)
        current_month = time.localtime()
        for year, month in ((message_month.tm_year, message_month.tm_mon - 1),
                            (message_month.tm_year, message_month.tm_mon),
                            (message_month.tm_year, message_month.tm_mon + 1),
                            (current_month.tm_year, current_month.tm_mon)):
            months.add(time.strftime("%Y-%m", time.localtime(time.mktime(
                (year, month, 1, 0, 0, 0, 0, 0, -1)))))
    except (OSError, OverflowError, ValueError):
        pass
    for month in sorted(months, reverse=True):
        for root in pic_roots():
            for suffix in (ext, ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"):
                for rel in (("Ori", md5 + suffix), ("OriTemp", md5 + suffix),
                            ("Thumb", md5 + "_0." + suffix.lstrip(".")),
                            ("Thumb", md5 + "_720." + suffix.lstrip("."))):
                    p = os.path.join(root, month, rel[0], rel[1])
                    if os.path.isfile(p):
                        return p
            p = os.path.join(root, month, "ThumbTemp", md5 + "_0")
            if os.path.isfile(p):
                return p
    return ""


def find_image_by_content(conn, md5, size):
    """文件名对不上时，用「字节数一致 + 内容 md5 一致」找回：QQ 表情缓存会换成另一套文件名。"""
    key = (md5 or "").lower()
    if not re.fullmatch(r"[0-9a-f]{32}", key):
        return ""
    row = conn.execute("select path from pic_content where md5=? limit 1", (key,)).fetchone()
    if row and os.path.isfile(row[0]):
        return row[0]
    if not size:
        return ""
    for (path,) in conn.execute(
            "select path from pic_content where size=? and md5='' order by mtime desc limit 6", (int(size),)).fetchall():
        try:
            digest = md5_file(path)
        except OSError:
            continue
        conn.execute("update pic_content set md5=? where path=?", (digest, path))
        if digest == key:
            return path
    return ""


def resolve_image(conn, md5, name, ts, path="", size=0):
    if path:
        candidate = os.path.realpath(path)
        local = False
        for root in pic_roots():
            try:
                if os.path.commonpath([os.path.normcase(os.path.realpath(root)),
                                       os.path.normcase(candidate)]) == os.path.normcase(os.path.realpath(root)):
                    local = True
                    break
            except ValueError:
                continue
        if local and os.path.isfile(candidate):
            try:
                index_pic_file(conn, candidate)
                return media_add_path(conn, candidate, md5)
            except OSError:
                pass
    if not md5:
        return None
    row = conn.execute("select hash from media where md5=? order by mtime desc limit 1", (md5,)).fetchone()
    if row:
        return row[0]
    keys = [md5]
    alt = pic_stem(name)
    if alt and alt not in keys:
        keys.append(alt)
    marks = ",".join("?" for _ in keys)
    path = ""
    for (_, candidate) in conn.execute(f"select md5,path from pic_index where md5 in ({marks})", keys).fetchall():
        if candidate and os.path.isfile(candidate):
            path = candidate
            break
    if not path:
        path = find_qq_image(md5, name, ts)
    if not path:
        path = find_image_by_content(conn, md5, size)
    if not path:
        return None
    try:
        index_pic_file(conn, path)
        return media_add_path(conn, path, md5)
    except OSError:
        return None


def _safe_qq_path(value):
    base = qq_paths.storage_root()
    if not value or not base or not QQ_DATA:
        return ""
    candidate = os.path.realpath(os.path.join(base, str(value).lstrip("\\/")))
    root = os.path.realpath(QQ_DATA)
    try:
        local = os.path.commonpath([os.path.normcase(root), os.path.normcase(candidate)]) == os.path.normcase(root)
    except ValueError:
        local = False
    return candidate if local and os.path.isfile(candidate) else ""


def _media_md5(value, name):
    if value:
        try:
            raw = base64.b64decode(value, validate=True)
            if len(raw) == 16:
                return raw.hex()
        except (ValueError, TypeError):
            pass
    return pic_stem(name)


def _attach_files_row(conn, row, rowid, ts):
    mid, code, ts, uid, typ, name, size, md5_value, local_path, seq = row
    kind = {2: "image", 3: "video", 4: "voice", 5: "file"}.get(typ)
    if not kind:
        return False
    md5 = _media_md5(md5_value, name)
    name = os.path.basename(name or "")
    if kind == "voice":
        path = find_qq_voice(md5, ts)
        status = "pending" if path else "missing"
        conn.execute("""insert into msg_voice(rowid,md5,path,duration,status,text,updated)
            values(?,?,?,0,?,'',?)
            on conflict(rowid) do update set md5=excluded.md5,
            path=case when excluded.path<>'' then excluded.path else msg_voice.path end,
            status=case when msg_voice.status in ('done','error') then msg_voice.status else excluded.status end,
            updated=excluded.updated""",
            (rowid, md5, path, status, int(time.time())))
        return True
    if conn.execute("""select 1 from msg_media where rowid=? and kind=? and name=?
        and coalesce(md5,'')=?""", (rowid, kind, name, md5)).fetchone():
        return False
    idx = conn.execute("select coalesce(max(idx),-1)+1 from msg_media where rowid=?", (rowid,)).fetchone()[0]
    media_hash = None
    if kind == "image":
        path = _safe_qq_path(local_path)
        media_hash = resolve_image(conn, md5, name, ts, path, int(size or 0))
    conn.execute("""insert or replace into msg_media
        (rowid,idx,kind,name,md5,sha1,bytes,width,height,hash) values(?,?,?,?,?,?,?,0,0,?)""",
        (rowid, idx, kind, name, md5, "", int(size or 0), media_hash))
    return True


def _files_rows_by_ids(raw, ids):
    marks = ",".join("?" for _ in ids)
    columns = '"40001","40027","40050","40020","45002","45402","45405","45406","45403","45001"'
    try:
        return raw.execute(f"select {columns} from files_in_chat_table where \"40001\" in ({marks})",
                           ids).fetchall()
    except (sqlite3.DatabaseError, sqlcipher3.dbapi2.DatabaseError):
        rows = []
        for mid in ids:
            try:
                row = raw.execute(f"select {columns} from files_in_chat_table where \"40001\"=?", (mid,)).fetchone()
                if row:
                    rows.append(row)
            except (sqlite3.DatabaseError, sqlcipher3.dbapi2.DatabaseError):
                continue
        return rows


def _validate_files(path):
    from snapshot import open_enc

    conn = open_enc(path, readonly=True)
    conn.execute("pragma query_only=on")
    try:
        return bool(conn.execute("select count(*) from sqlite_master where type='table' and name='files_in_chat_table'").fetchone()[0])
    except (sqlite3.DatabaseError, sqlcipher3.dbapi2.DatabaseError):
        return False
    finally:
        conn.close()


def sync_files_media(conn, groups, mappings=(), initial_days=14,
                     max_rows=1000, max_seconds=6.0):
    """从 6MB 级媒体索引增量关联图片/视频/语音/文件，并补入纯媒体消息。"""
    from snapshot import open_enc, sync_snapshot

    ensure_schema(conn)
    groups = {int(g) for g in groups if str(g).isdigit()}
    if not groups:
        return {"scanned": 0, "attached": 0, "inserted": 0, "rowids": [], "snapshot_secs": 0.0,
                "processed": 0, "more": False}
    path, snap = sync_snapshot("files_in_chat.db", validate=_validate_files)
    raw = open_enc(path, readonly=True)
    raw.execute("pragma query_only=on")
    attached = 0
    inserted_rows = []
    started = time.time()
    processed = 0
    more = False
    try:
        by_srcid = {mid: rowid for rowid, mid, _ts, _text in mappings if mid}
        ids = list(by_srcid)[:500]
        for start in range(0, len(ids), 200):
            for row in _files_rows_by_ids(raw, ids[start:start + 200]):
                if row[1] in groups and _attach_files_row(conn, row, by_srcid[row[0]], row[2]):
                    attached += 1
        state = conn.execute("select seq from media_cursor where source='files_in_chat'").fetchone()
        cursor = state[0] if state else 0
        cutoff = time.time() - initial_days * 86400
        columns = '"40001","40027","40050","40020","45002","45406","45402","45405","45403","45001"'
        more = time.time() - started >= max_seconds
        while not more and processed < max_rows:
            limit = min(1000, max_rows - processed)
            rows = raw.execute(f"""select {columns} from files_in_chat_table
                where "45001">? order by "45001" limit ?""", (cursor, limit)).fetchall()
            if not rows:
                break
            handled = 0
            for row in rows:
                mid, code, ts, uid, typ, md5_value, name, size, local_path, seq = row
                if code not in groups or not mid:
                    handled += 1
                    processed += 1
                else:
                    if not state and ts < cutoff:
                        handled += 1
                        processed += 1
                    else:
                        found = conn.execute("select rowid from msg where srcid=?", (mid,)).fetchone()
                        if found:
                            rowid = found[0]
                        else:
                            marker = {2: "[图片]", 3: "[视频]", 4: "[语音]", 5: "[文件]"}.get(typ, "[文件]")
                            text = marker + (os.path.basename(name or "") if typ == 5 else "")
                            rowid = mid
                            if conn.execute("select 1 from msg where rowid=?", (rowid,)).fetchone():
                                rowid = -mid
                            conn.execute("""insert or replace into msg
                                (rowid,code,ts,uid,sender,kind,sub,text,extra,srcid)
                                values(?,?,?,?,'',0,0,?,'',?)""", (rowid, code, ts, uid or "", text, mid))
                            inserted_rows.append(rowid)
                        if _attach_files_row(conn, (mid, code, ts, uid, typ, name, size, md5_value, local_path, seq), rowid, ts):
                            attached += 1
                        handled += 1
                        processed += 1
                if time.time() - started >= max_seconds:
                    more = True
                    break
            cursor = max(r[9] for r in rows[:handled])
            conn.execute("""insert into media_cursor(source,seq) values('files_in_chat',?)
                on conflict(source) do update set seq=excluded.seq""", (cursor,))
            conn.commit()
            if more or handled < len(rows) or len(rows) < limit:
                break
        else:
            more = True
    finally:
        raw.close()
    return {"scanned": cursor, "attached": attached, "inserted": len(inserted_rows),
            "rowids": inserted_rows, "snapshot_secs": snap.get("secs", 0.0),
            "processed": processed, "more": more}


def _varint(data, pos):
    value = shift = 0
    while pos < len(data) and shift < 70:
        b = data[pos]
        pos += 1
        value |= (b & 127) << shift
        if b < 128:
            return value, pos
        shift += 7
    raise ValueError("bad varint")


def _fields(data):
    out = []
    pos = 0
    while pos < len(data):
        tag, pos = _varint(data, pos)
        num, wire = tag >> 3, tag & 7
        if wire == 0:
            value, pos = _varint(data, pos)
        elif wire == 1:
            value = data[pos:pos + 8]
            pos += 8
        elif wire == 2:
            size, pos = _varint(data, pos)
            value = data[pos:pos + size]
            pos += size
        elif wire == 5:
            value = data[pos:pos + 4]
            pos += 4
        else:
            raise ValueError("bad wire type")
        if wire == 2 and len(value) != size:
            raise ValueError("truncated")
        out.append((num, wire, value))
    return out


def _text(value):
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return ""


def _num(value):
    return value if isinstance(value, int) else 0


def _collect_segments(raw, depth=0):
    try:
        fields = _fields(raw)
    except (ValueError, IndexError):
        return []
    values = {}
    for n, w, v in fields:
        values.setdefault(n, v)
    typ = _num(values.get(45002))
    media_fields = any(n in values for n in (45402, 45405, 45406, 45812))
    if typ == 1 or typ == 16 or (typ in KINDS and media_fields):
        return [values]
    if depth >= 8:
        return []
    out = []
    for n, w, v in fields:
        if w == 2 and n not in (45101, 45402, 45812) and isinstance(v, bytes) and v:
            out.extend(_collect_segments(v, depth + 1))
    return out


def parse_elements(blob):
    if not blob:
        return []
    out = []
    for values in _collect_segments(blob):
        typ = _num(values.get(45002))
        if typ == 1:
            voice_text = _text(values.get(45101)).strip()
            if voice_text.startswith("[语音]"):
                transcript = voice_text[len("[语音]"):].strip()
                duration = 0
                timed = re.match(r"^(\d+)\s*[\"″]\s*(.*)$", transcript)
                if timed:
                    duration, transcript = int(timed.group(1)), timed.group(2).strip()
                out.append({"kind": "voice_text", "name": "voice", "md5": "", "sha1": "",
                            "bytes": 0, "width": 0, "height": 0, "duration": duration,
                            "text": transcript})
            continue
        kind = KINDS.get(typ)
        if not kind:
            continue
        name = os.path.basename(_text(values.get(45402))) or kind
        md5 = values.get(45406)
        md5 = md5.hex() if isinstance(md5, bytes) and len(md5) == 16 else ""
        md5 = md5 or pic_stem(name)
        sha1 = values.get(45408)
        sha1 = sha1.hex() if isinstance(sha1, bytes) and len(sha1) == 20 else ""
        out.append({
            "kind": kind, "name": name[:160], "md5": md5, "sha1": sha1,
            "bytes": _num(values.get(45405)),
            "width": _num(values.get(45411)),
            "height": _num(values.get(45412)),
            "path": _text(values.get(45812)).strip() if kind == "image" else "",
            "server": _text(values.get(45503)).strip(),
        })
    return out


def message_text(blob):
    if not blob:
        return ""
    parts = []
    for values in _collect_segments(blob):
        typ = _num(values.get(45002))
        if typ == 1:
            text = _text(values.get(45101)).strip()
            if text:
                parts.append(text)
        elif typ == 2:
            parts.append("[图片]")
        elif typ == 3:
            parts.append("[语音]")
        elif typ == 4:
            parts.append("[视频]")
        elif typ == 5:
            name = os.path.basename(_text(values.get(45402)))
            parts.append("[文件]" + (name or ""))
        elif typ == 16:
            parts.append("[卡片消息]")
    return "".join(parts)


def _xml_attrs(text):
    import html
    return {k.lower(): html.unescape(v or "") for k, v in
            re.findall(r'([A-Za-z_][\w.-]*)\s*=\s*["\']([^"\']*)["\']', text or "")}


def parse_voice_forward(text, blob):
    """QQ 常把语音包成类型16合并转发；只从 XML 文件名关联本机 Ptt 缓存。"""
    attrs = _xml_attrs(text or "")
    duration = 0
    try:
        elements = [v for n, w, v in _fields(blob) if n == 40800 and w == 2]
    except (ValueError, IndexError):
        elements = []
    for raw in elements:
        try:
            values = {n: v for n, w, v in _fields(raw)}
        except (ValueError, IndexError):
            continue
        if _num(values.get(45002)) != 16:
            continue
        nested = _xml_attrs(_text(values.get(48602)))
        attrs.update(nested)
        if not duration:
            match = re.search(r"\[语音\]\s*(\d+)\s*[\"″]?", _text(values.get(48602)))
            if match:
                duration = int(match.group(1))
    guid = attrs.get("m_filename") or attrs.get("m_file_name") or ""
    name = guid or "voice"
    md5 = pic_stem(name)
    match = re.search(r"\[语音\]\s*(\d+)\s*[\"″]?", text or "")
    duration = duration or (int(match.group(1)) if match else 0)
    return {"kind": "voice", "name": name, "md5": md5,
            "duration": duration,
            "sha1": "", "bytes": 0, "width": 0, "height": 0}


def _sig(path):
    if not os.path.exists(path):
        return None
    st = os.stat(path)
    return [st.st_size, st.st_mtime_ns]


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.digest()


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
    if os.path.exists(a):
        os.remove(a)
    if os.path.exists(b):
        os.remove(b)
    return False


def _validate_raw(path, probe_ids):
    from snapshot import open_enc

    conn = open_enc(path, readonly=True)
    conn.execute("pragma query_only=on")
    try:
        table = conn.execute("select count(*) from sqlite_master where type='table' and name='group_msg_table'").fetchone()[0]
        if not table:
            return False
        if not probe_ids:
            return True
        for mid in probe_ids[:3]:
            try:
                if conn.execute('select 1 from group_msg_table where "40001"=?', (mid,)).fetchone():
                    return True
            except RAW_DB_ERRORS:
                continue
        return False
    except RAW_DB_ERRORS:
        return False
    finally:
        conn.close()


def _wal_checksum(data, s0, s1, big_endian):
    fmt = ">II" if big_endian else "<II"
    for offset in range(0, len(data), 8):
        x0, x1 = struct.unpack_from(fmt, data, offset)
        s0 = (s0 + x0 + s1) & 0xffffffff
        s1 = (s1 + x1 + s0) & 0xffffffff
    return s0, s1


def _checkpoint_raw_snapshot():
    wal = RAW_DB + "-wal"
    if not os.path.exists(RAW_DB):
        return False
    if not os.path.exists(wal) or os.path.getsize(wal) < 32:
        return True
    try:
        with open(wal, "rb") as handle:
            header = handle.read(32)
            magic, _version, page_size, _checkpoint, salt1, salt2, c1, c2 = struct.unpack(">8I", header)
            if magic not in (0x377f0682, 0x377f0683) or page_size <= 0:
                return False
            big_endian = magic == 0x377f0683
            if _wal_checksum(header[:24], 0, 0, big_endian) != (c1, c2):
                return False
            s0, s1 = c1, c2
            frames = []
            last_commit = -1
            final_pages = 0
            while True:
                frame_header = handle.read(24)
                if len(frame_header) < 24:
                    break
                page = handle.read(page_size)
                if len(page) < page_size:
                    break
                page_no, db_size, frame_salt1, frame_salt2, f1, f2 = struct.unpack(">6I", frame_header)
                if (frame_salt1, frame_salt2) != (salt1, salt2) or page_no <= 0:
                    break
                s0, s1 = _wal_checksum(frame_header[:8] + page, s0, s1, big_endian)
                if (s0, s1) != (f1, f2):
                    break
                frames.append((page_no, page))
                if db_size:
                    last_commit = len(frames) - 1
                    final_pages = db_size
        if last_commit < 0:
            for suffix in ("-wal", "-shm"):
                if os.path.exists(RAW_DB + suffix):
                    os.remove(RAW_DB + suffix)
            return True
        with open(RAW_DB, "r+b", buffering=0) as target:
            for page_no, page in frames[:last_commit + 1]:
                target.seek((page_no - 1) * page_size)
                target.write(page)
            target.truncate(final_pages * page_size)
            target.flush()
        for suffix in ("-wal", "-shm"):
            if os.path.exists(RAW_DB + suffix):
                os.remove(RAW_DB + suffix)
        return True
    except (OSError, struct.error):
        return False


def _copy_main_consistent(src, dst):
    from snapshot import QQ_MAGIC, _grab, write_progress

    write_progress("重建 nt_msg 原始库快照", 0)
    _grab(src, dst, strip=True, paced="重建 nt_msg 原始库快照")
    with open(src, "rb") as handle:
        magic = handle.read(16)
        if magic == QQ_MAGIC:
            handle.seek(16)
            prefix = int.from_bytes(handle.read(2), "big")
        else:
            prefix = 0
    size = os.path.getsize(src) - prefix
    for _ in range(10):
        before = _sig(src)
        with open(src, "rb", buffering=0) as source, open(dst, "r+b", buffering=0) as target:
            source_map = mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ)
            target_map = mmap.mmap(target.fileno(), size, access=mmap.ACCESS_WRITE)
            try:
                def scan(start, end):
                    changed = []
                    for offset in range(start, end, 1 << 20):
                        chunk_end = min(end, offset + (1 << 20))
                        if source_map[prefix + offset:prefix + chunk_end] == target_map[offset:chunk_end]:
                            continue
                        for page in range(offset, chunk_end, 4096):
                            page_end = min(page + 4096, chunk_end)
                            if source_map[prefix + page:prefix + page_end] != target_map[page:page_end]:
                                changed.append(page)
                    return changed

                part = (size + 3) // 4
                with ThreadPoolExecutor(max_workers=4) as pool:
                    futures = [pool.submit(scan, index * part, min(size, (index + 1) * part))
                               for index in range(4)]
                    changed = [page for future in futures for page in future.result()]
            finally:
                target_map.close()
                source_map.close()
        after = _sig(src)
        if not changed and before == after:
            return after
        if changed:
            with open(src, "rb", buffering=0) as source, open(dst, "r+b", buffering=0) as target:
                for offset in changed:
                    source.seek(prefix + offset)
                    target.seek(offset)
                    target.write(source.read(min(4096, size - offset)))
                target.flush()
                os.fsync(target.fileno())
    raise RuntimeError("主库复制后仍无法收敛到一致快照")


def sync_raw_snapshot(force=False, probe_ids=None):
    from snapshot import _wal_header, db_dir

    src = os.path.join(db_dir(), "nt_msg.db")
    wal = src + "-wal"
    try:
        with open(RAW_STATE, encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, json.JSONDecodeError):
        state = {}
    main_sig = _sig(src)
    wal_sig = _sig(wal)
    wal_header = _wal_header(wal)
    old_source_main = state.get("source_main") or state.get("main")
    old_wal_size = state.get("wal_size") or 0
    state_wal_header = state.get("wal_header")
    old_wal_header = state_wal_header
    local_wal = RAW_DB + "-wal"
    wal_checkpointed = bool(state.get("wal_checkpointed"))
    if old_wal_header and not _wal_header(local_wal):
        old_wal_header = None
        old_wal_size = 0
        wal_checkpointed = True
    generation_changed = bool(state_wal_header and wal_header != state_wal_header)
    generation_changed = generation_changed or bool(
        old_wal_size and (not wal_sig or wal_sig[0] < old_wal_size))
    size_changed = bool(old_source_main and main_sig
                        and main_sig[0] != old_source_main[0])
    needs_full = force or not os.path.exists(RAW_DB) or not old_source_main \
        or not main_sig or size_changed
    if not old_wal_header and wal_header is not None and old_source_main \
            and main_sig != old_source_main and not wal_checkpointed:
        needs_full = True
    can_checkpoint = generation_changed and old_wal_header \
        and os.path.isfile(local_wal) and _wal_header(local_wal) == old_wal_header
    if generation_changed and not needs_full and not wal_checkpointed:
        if not can_checkpoint or not _checkpoint_raw_snapshot():
            needs_full = True
    if not needs_full and not generation_changed and (wal_sig != state.get("wal") or wal_checkpointed):
        if not _copy_wal(wal, local_wal):
            print("  nt_msg WAL 正在切换，本轮沿用上一份素材快照", flush=True)
            return False
    elif not needs_full and not generation_changed and not wal_checkpointed:
        if main_sig == old_source_main:
            return True
    if needs_full:
        tmp = RAW_DB + ".tmp"
        try:
            source_main_sig = _copy_main_consistent(src, tmp)
            before_wal_sig = _sig(wal)
            before_wal_header = _wal_header(wal)
            if not _copy_wal(wal, tmp + "-wal"):
                raise RuntimeError("WAL 在拷贝期间持续变化")
            after_wal_sig = _sig(wal)
            if before_wal_sig and after_wal_sig and after_wal_sig[0] < before_wal_sig[0]:
                raise RuntimeError("WAL 在拷贝期间缩短")
            if _wal_header(wal) != before_wal_header:
                raise RuntimeError("WAL 在拷贝期间重置")
            if not _validate_raw(tmp, probe_ids):
                raise RuntimeError("新快照校验失败")
        except Exception as exc:
            for suffix in ("", "-wal", "-shm", "-wal.a", "-wal.b"):
                if os.path.exists(tmp + suffix):
                    os.remove(tmp + suffix)
            print(f"  新 nt_msg 快照校验未通过（{type(exc).__name__}: {exc}），继续使用上一份快照", flush=True)
            return False
        for suffix in ("-wal", "-shm"):
            if os.path.exists(RAW_DB + suffix):
                os.remove(RAW_DB + suffix)
        os.replace(tmp, RAW_DB)
        if os.path.exists(tmp + "-wal"):
            os.replace(tmp + "-wal", RAW_DB + "-wal")
        source_wal_sig = before_wal_sig
        source_wal_header = before_wal_header
        print("  已刷新 nt_msg 主库快照（整库较大，平时只同步很小的 WAL）", flush=True)
    else:
        if generation_changed and not _copy_wal(wal, local_wal):
            print("  nt_msg WAL 正在切换，本轮沿用上一份素材快照", flush=True)
            return False
        source_main_sig = main_sig
        source_wal_sig = wal_sig
        source_wal_header = wal_header
        if generation_changed:
            print("  nt_msg 已用本地 WAL 完成 checkpoint，接入新一代 WAL", flush=True)
    tmp_state = RAW_STATE + ".tmp"
    with open(tmp_state, "w", encoding="utf-8") as f:
        json.dump({"main": source_main_sig, "source_main": source_main_sig,
                   "main_seen": main_sig,
                   "main_updated": int(time.time()) if needs_full else state.get("main_updated", 0),
                   "wal": source_wal_sig, "wal_header": source_wal_header,
                   "wal_size": source_wal_sig[0] if source_wal_sig else 0,
                   "wal_checkpointed": False, "base_size": os.path.getsize(RAW_DB),
                   "updated": int(time.time())}, f)
    os.replace(tmp_state, RAW_STATE)
    return True


def _raw_rows(raw, ids):
    marks = ",".join(["?"] * len(ids))
    try:
        return raw.execute(f'select "40001","40800" from group_msg_table where "40001" in ({marks})', ids).fetchall()
    except RAW_DB_ERRORS:
        rows = []
        for mid in ids:
            try:
                row = raw.execute('select "40001","40800" from group_msg_table where "40001"=?', (mid,)).fetchone()
                if row:
                    rows.append(row)
            except RAW_DB_ERRORS:
                continue
        return rows


def _sync_mappings(conn, mappings, raw, deadline=None):
    mappings = [r for r in mappings if r[1] and MARKERS.search(r[3] or "")]
    if not mappings:
        return {"matched": 0, "media": 0, "resolved": 0, "processed": [], "deferred": False}
    matched = media_count = resolved = 0
    processed = []
    deferred = False
    for start in range(0, len(mappings), 200):
        if deadline and time.time() >= deadline:
            deferred = True
            break
        chunk = mappings[start:start + 200]
        ids = [r[1] for r in chunk]
        found = {r[0]: r[1] for r in _raw_rows(raw, ids)}
        processed.extend(rowid for rowid, _srcid, _ts, _text in chunk)
        for rowid, srcid, ts, text in chunk:
            blob = found.get(srcid)
            if blob is None:
                continue
            matched += 1
            conn.execute("update msg set srcid=? where rowid=?", (srcid, rowid))
            items = parse_elements(blob)
            for kind, marker in (("image", "[图片]"), ("video", "[视频]")):
                parsed = sum(1 for item in items if item["kind"] == kind)
                missing = max(0, (text or "").count(marker) - parsed)
                for _ in range(min(missing, 50)):
                    items.append({"kind": kind, "name": "未缓存" + ("图片" if kind == "image" else "视频"),
                                  "md5": "", "sha1": "", "bytes": 0, "width": 0, "height": 0})
            media_items = [item for item in items if item["kind"] in ("image", "video")]
            existing_media = set(conn.execute("""select kind,name,md5 from msg_media
                where rowid=? and kind in ('image','video')""", (rowid,)).fetchall())
            media_complete = bool(media_items) and len(existing_media) == len(media_items) and all(
                (item["kind"], item["name"], item["md5"]) in existing_media for item in media_items)
            if not media_complete:
                conn.execute("delete from msg_media where rowid=? and kind in ('image','video')", (rowid,))
                for idx, item in enumerate(media_items):
                    h = resolve_image(conn, item["md5"], item["name"], ts, item.get("path", ""),
                                      item.get("bytes", 0)) if item["kind"] == "image" else None
                    if h:
                        resolved += 1
                    conn.execute("""insert or replace into msg_media
                        (rowid,idx,kind,name,md5,sha1,bytes,width,height,hash) values(?,?,?,?,?,?,?,?,?,?)""",
                        (rowid, idx, item["kind"], item["name"], item["md5"], item["sha1"],
                         item["bytes"], item["width"], item["height"], h))
            media_count += len(media_items)
            voice_items = []
            for item in items:
                if item["kind"] == "voice" and not item["md5"]:
                    enriched = parse_voice_forward(text, blob)
                    if enriched.get("md5"):
                        item.update(enriched)
                if item["kind"] in ("voice", "voice_text"):
                    voice_items.append(item)
            if not voice_items and "[语音]" in (text or ""):
                voice_items.append(parse_voice_forward(text, blob))
            for item in voice_items:
                transcript = (item.get("text") or "").strip() if item["kind"] == "voice_text" else ""
                path = "" if item["kind"] == "voice_text" else find_qq_voice(item["md5"], ts)
                status = "done" if transcript else ("pending" if path else "missing")
                conn.execute("""insert into msg_voice(rowid,md5,path,duration,status,text,updated)
                    values(?,?,?,?,?,?,?)
                    on conflict(rowid) do update set md5=excluded.md5,path=excluded.path,
                    duration=excluded.duration,
                    status=case when excluded.text<>'' then 'done'
                                when excluded.path='' then 'missing'
                                when msg_voice.path=excluded.path and msg_voice.status in ('done','error')
                                then msg_voice.status else 'pending' end,
                    text=case when excluded.text<>'' then excluded.text else msg_voice.text end,
                    updated=excluded.updated""", (rowid, item["md5"], path, item.get("duration", 0),
                                            status, transcript, int(time.time())))
        conn.commit()
    return {"matched": matched, "media": media_count, "resolved": resolved,
            "processed": processed, "deferred": deferred}


def sync_voice_rows(conn, limit=1000):
    from snapshot import open_enc

    ensure_schema(conn)
    rows = conn.execute("""select rowid,srcid,ts,text from msg
        where instr(text,'[语音]')>0 and srcid is not null order by rowid desc limit ?""", (limit,)).fetchall()
    if not rows:
        return {"matched": 0, "voice": 0, "available": 0}
    if not os.path.exists(RAW_DB):
        sync_raw_snapshot()
    raw = open_enc(RAW_DB, readonly=True)
    raw.execute("pragma query_only=on")
    try:
        stats = _sync_mappings(conn, rows, raw)
    finally:
        raw.close()
    counts = conn.execute("""select count(*) total,
        sum(case when path<>'' then 1 else 0 end) available from msg_voice""").fetchone()
    return {"matched": stats["matched"], "voice": counts[0], "available": counts[1]}


def _public_stats(stats):
    out = dict(stats)
    out.pop("processed", None)
    return out


def sync_missing_media(conn, limit=1000):
    """给功能上线前遗漏的图片/视频消息补建素材关联，再交给本地缓存匹配。"""
    from snapshot import open_enc

    ensure_schema(conn)
    rows = conn.execute("""select m.rowid,m.srcid,m.ts,m.text from msg m
        where m.srcid is not null
          and (instr(m.text,'[图片]')>0 or instr(m.text,'[视频]')>0)
          and (not exists(select 1 from msg_media x where x.rowid=m.rowid)
            or exists(select 1 from msg_media x where x.rowid=m.rowid
              and x.kind in ('image','video') and x.md5=''))
        order by m.ts desc limit ?""", (limit,)).fetchall()
    if not rows:
        return {"scanned": 0, "matched": 0, "media": 0, "resolved": 0}
    if not os.path.exists(RAW_DB):
        sync_raw_snapshot()
    raw = open_enc(RAW_DB, readonly=True)
    raw.execute("pragma query_only=on")
    try:
        stats = _sync_mappings(conn, rows, raw)
    finally:
        raw.close()
    return {"scanned": len(rows), **_public_stats(stats)}


def _raw_group_rows(raw, group, per_group):
    columns = '"40001","40027","40050","40010","40012","40020","40800"'
    try:
        return raw.execute(f"""select {columns} from group_msg_table
            where "40027"=? order by "40003" desc limit ?""", (group, per_group)).fetchall()
    except RAW_DB_ERRORS:
        pass
    try:
        ids = [r[0] for r in raw.execute("""select "40001" from group_msg_table
            where "40027"=? order by "40003" desc limit ?""", (group, per_group)).fetchall()]
    except RAW_DB_ERRORS:
        return None
    rows = []
    for mid in ids:
        try:
            row = raw.execute(f"select {columns} from group_msg_table where \"40001\"=?", (mid,)).fetchone()
            if row:
                rows.append(row)
        except RAW_DB_ERRORS:
            continue
    return rows


def _known_media_mappings(conn, groups, cutoff, limit=500, retry_seconds=21600):
    if not groups:
        return []
    marks = ",".join("?" for _ in groups)
    retry_cutoff = time.time() - retry_seconds
    return conn.execute(f"""select m.rowid,m.srcid,m.ts,m.text from msg m
        where m.code in ({marks}) and m.ts>=? and m.srcid is not null
          and not exists(select 1 from media_retry r where r.rowid=m.rowid and r.updated>?)
          and (instr(m.text,'[图片]')>0 or instr(m.text,'[视频]')>0 or instr(m.text,'[语音]')>0)
          and (((instr(m.text,'[图片]')>0 or instr(m.text,'[视频]')>0)
                and (not exists(select 1 from msg_media x where x.rowid=m.rowid)
                  or exists(select 1 from msg_media x where x.rowid=m.rowid
                            and x.kind in ('image','video') and x.md5='')))
            or (instr(m.text,'[语音]')>0
                and not exists(select 1 from msg_voice v where v.rowid=m.rowid)))
        order by m.ts desc limit ?""", [*groups, cutoff, retry_cutoff, limit]).fetchall()


def sync_raw_messages(conn, groups, per_group=120, days=14, scan_history=True, budget=8.0):
    """优先按已知消息 ID 补媒体；历史群扫描只用于显式补挖。budget 给大库回读封顶。"""
    from snapshot import open_enc

    ensure_schema(conn)
    groups = [int(g) for g in groups if str(g).isdigit()]
    if not groups:
        return {"scanned": 0, "inserted": 0, "matched": 0, "media": 0, "resolved": 0,
                "rowids": [], "snapshot_secs": 0.0}
    sync_started = time.time()
    raw_ready = sync_raw_snapshot()
    snapshot_secs = round(time.time() - sync_started, 2)
    if not raw_ready and not os.path.exists(RAW_DB):
        raise RuntimeError("没有可用的 nt_msg 快照")
    raw = open_enc(RAW_DB, readonly=True)
    raw.execute("pragma query_only=on")
    cutoff = time.time() - days * 86400
    scanned = inserted = 0
    deadline = time.time() + budget
    mappings = list(_known_media_mappings(conn, groups, cutoff, limit=150))
    known_count = len(mappings)
    known_srcids = {r[1] for r in mappings}
    skipped_groups = []
    try:
        if scan_history:
            for group in groups:
                try:
                    rows = _raw_group_rows(raw, group, per_group)
                    if rows is None:
                        raise sqlcipher3.dbapi2.DatabaseError("群索引页损坏")
                except RAW_DB_ERRORS as exc:
                    skipped_groups.append(group)
                    print(f"  原始群 {group} 媒体页损坏，本轮跳过：{exc}", flush=True)
                    continue
                for mid, code, ts, kind, sub, uid, blob in rows:
                    if ts < cutoff or mid in known_srcids:
                        continue
                    scanned += 1
                    text = message_text(blob)
                    items = parse_elements(blob)
                    existing = conn.execute("select rowid from msg where srcid=?", (mid,)).fetchone()
                    if existing:
                        image_video = any(item["kind"] in ("image", "video") for item in items)
                        voice = any(item["kind"] in ("voice", "voice_text") for item in items)
                        if not image_video and not voice:
                            continue
                        rowid = existing[0]
                        needs_media = image_video and (
                            not conn.execute("""select 1 from msg_media where rowid=?
                                and kind in ('image','video') limit 1""", (rowid,)).fetchone()
                            or conn.execute("""select 1 from msg_media where rowid=?
                                and kind in ('image','video') and md5='' limit 1""", (rowid,)).fetchone())
                        needs_voice = voice and not conn.execute(
                            "select 1 from msg_voice where rowid=?", (rowid,)).fetchone()
                        if not needs_media and not needs_voice:
                            continue
                        map_text = text
                        if not MARKERS.search(map_text):
                            if image_video:
                                map_text += "[图片]"
                            if voice:
                                map_text += "[语音]"
                        mappings.append((rowid, mid, ts, map_text))
                        known_srcids.add(mid)
                        continue
                    if not text and not items:
                        continue
                    rowid = mid
                    if conn.execute("select 1 from msg where rowid=?", (rowid,)).fetchone():
                        rowid = -mid
                    conn.execute("""insert or replace into msg
                        (rowid,code,ts,uid,sender,kind,sub,text,extra,srcid)
                        values(?,?,?,?,'',?,?,?,'',?)""",
                        (rowid, code, ts, uid or "", kind or 0, sub or 0, text, mid))
                    mappings.append((rowid, mid, ts, text))
                    known_srcids.add(mid)
                    inserted += 1
        conn.commit()
        try:
            stats = _sync_mappings(conn, mappings, raw, deadline) if mappings else {
                "matched": 0, "media": 0, "resolved": 0, "processed": [], "deferred": False}
        except RAW_DB_ERRORS as exc:
            print(f"  原始媒体素材关联跳过：{exc}", flush=True)
            stats = {"matched": 0, "media": 0, "resolved": 0, "processed": [], "deferred": False}
        else:
            now = int(time.time())
            conn.executemany("insert or replace into media_retry(rowid,updated) values(?,?)",
                             [(rowid, now) for rowid in stats.get("processed", [])])
            conn.commit()
    finally:
        raw.close()
    deferred = stats.pop("deferred", False)
    stats.pop("processed", None)
    return {"scanned": scanned + known_count, "inserted": inserted, **stats,
            "skipped_groups": skipped_groups, "rowids": [r[0] for r in mappings],
            "snapshot_secs": snapshot_secs}


MEDIA_KINDS = ("image", "video", "audio", "file", "voice", "voice_text")
RAW_SEQ_NEW = (1 << 62)
RAW_NEW_LOOKBACK = 2000


def _raw_seq_rows(raw, code, mark, limit, forward=False):
    """按群内序号取一段原始消息；整块读不出就逐条取，坏页只丢单条。"""
    columns = '"40001","40050","40010","40012","40020","40800","40003"'
    op = ">" if forward else "<"
    order = "asc" if forward else "desc"
    tail = (f'from group_msg_table where "40027"=? and "40003"{op}? '
            f'order by "40003" {order} limit ?')
    try:
        return raw.execute(f"select {columns} {tail}", (code, mark, limit)).fetchall()
    except RAW_DB_ERRORS:
        pass
    try:
        ids = [r[0] for r in raw.execute(f'select "40001" {tail}', (code, mark, limit)).fetchall()]
    except RAW_DB_ERRORS:
        return None
    rows = []
    for mid in ids:
        try:
            row = raw.execute(f'select {columns} from group_msg_table where "40001"=?', (mid,)).fetchone()
        except RAW_DB_ERRORS:
            continue
        if row:
            rows.append(row)
    return rows


def _raw_group_tip(raw, code):
    """正向游标第一次起步就落在群内最新序号上，只追之后的新消息，历史交给反向游标。"""
    try:
        row = raw.execute('select max("40003") from group_msg_table where "40027"=?', (code,)).fetchone()
    except RAW_DB_ERRORS:
        return 0
    return row[0] or 0


def _ingest_raw_rows(conn, code, rows, raw, budget):
    """把一段原始消息里带媒体的补进 msg，再走一遍媒体关联。

    budget 前 60% 给读取入库、后 40% 给媒体关联，两头都封顶，免得单轮拖到几十秒。
    """
    started = time.time()
    read_stop = started + budget * 0.6
    sync_stop = started + budget
    mappings = []
    seq_by_rowid = {}
    lo = hi = None
    inserted = 0
    mids = [row[0] for row in rows]
    known = {}
    for start in range(0, len(mids), 400):
        chunk = mids[start:start + 400]
        marks = ",".join("?" * len(chunk))
        known.update({srcid: rowid for rowid, srcid in conn.execute(
            f"select rowid,srcid from msg where srcid in ({marks})", chunk)})
    for mid, ts, kind, sub, uid, blob, seq in rows:
        if lo is not None and time.time() >= read_stop:
            break
        lo = seq if lo is None else min(lo, seq)
        hi = seq if hi is None else max(hi, seq)
        try:
            items = parse_elements(blob)
        except (ValueError, IndexError):
            continue
        if not any(item["kind"] in MEDIA_KINDS for item in items):
            continue
        text = message_text(blob)
        if not MARKERS.search(text):
            continue
        found = known.get(mid)
        if found is not None:
            rowid = found
        else:
            plain = MARKERS.sub("", text).strip()
            twin = None
            if plain:
                twin = conn.execute("""select rowid from msg where code=? and ts=? and uid=?
                    and srcid is null and trim(coalesce(text,''))=? limit 1""",
                    (code, ts, uid or "", plain)).fetchone()
            if twin:
                rowid = twin[0]
                conn.execute("update msg set srcid=? where rowid=?", (mid, rowid))
            else:
                rowid = mid
                if conn.execute("select 1 from msg where rowid=?", (rowid,)).fetchone():
                    rowid = -mid
                conn.execute("""insert or replace into msg
                    (rowid,code,ts,uid,sender,kind,sub,text,extra,srcid)
                    values(?,?,?,?,'',?,?,?,'',?)""",
                    (rowid, code, ts, uid or "", kind or 0, sub or 0, text, mid))
                inserted += 1
        mappings.append((rowid, mid, ts, text))
        seq_by_rowid[rowid] = seq
        if inserted and inserted % 500 == 0:
            conn.commit()
            time.sleep(0.05)
    conn.commit()
    result = _sync_mappings(conn, mappings, raw, sync_stop) if mappings else {
        "media": 0, "resolved": 0, "processed": [], "deferred": False}
    done = [seq_by_rowid[rowid] for rowid in result["processed"] if rowid in seq_by_rowid]
    return {"inserted": inserted, "media": result["media"], "resolved": result["resolved"],
            "deferred": result["deferred"], "lo": lo, "hi": hi,
            "done_lo": min(done) if done else None, "done_hi": max(done) if done else None}


def _walk_raw(conn, raw, code, source, forward, limit, budget, stats):
    """读一段原始消息补进 msg，并把游标推到真正处理完的位置。"""
    state = conn.execute("select seq from media_cursor where source=?", (source,)).fetchone()
    if forward:
        if state:
            mark = state[0]
        else:
            tip = _raw_group_tip(raw, code)
            # 反向游标已经覆盖它以下的区间，正向从「最新往前留一截」接上即可，
            # 既立刻追到新消息，也补上回补开始后新增的那段
            back = conn.execute("select seq from media_cursor where source=?",
                                (f"raw_hist_{code}",)).fetchone()
            floor = max(0, tip - RAW_NEW_LOOKBACK)
            mark = max(back[0] if back and back[0] else 0, floor)
            conn.execute("""insert into media_cursor(source,seq) values(?,?)
                on conflict(source) do update set seq=excluded.seq""", (source, int(mark)))
            conn.commit()
    else:
        mark = state[0] if state and state[0] else RAW_SEQ_NEW
    rows = _raw_seq_rows(raw, code, mark, limit, forward)
    if not rows:
        return
    got = _ingest_raw_rows(conn, code, rows, raw, budget)
    stats["scanned"] += len(rows)
    stats["inserted"] += got["inserted"]
    stats["media"] += got["media"]
    stats["resolved"] += got["resolved"]
    if got["deferred"]:
        seq = got["done_hi" if forward else "done_lo"]
    else:
        seq = got["hi" if forward else "lo"]
    if seq is None:
        return
    conn.execute("""insert into media_cursor(source,seq) values(?,?)
        on conflict(source) do update set seq=excluded.seq""", (source, int(seq)))
    conn.commit()


def sync_raw_history(conn, groups, per_group=4000, budget=8.0, history=True, refresh=True):
    """QQ 的文本索引只收文本消息，图片/视频/语音消息只能从原始库补进消息流。

    每轮所有群先正向追新（通常没有新行，很便宜）；history=True 时把剩余预算给一个群往回补历史，
    群之间按 raw_turn 轮转，免得大群饿死小群。轮询里只追新（history=False），历史回补交给
    `src/backfill_history.py`，否则采集会被拖到一分多钟一轮。
    refresh=False 表示不维护原始库快照（交给常驻监控），避免两个进程抢着替换快照文件。
    """
    from snapshot import open_enc

    ensure_schema(conn)
    groups = [int(g) for g in groups if str(g).isdigit()]
    stats = {"scanned": 0, "inserted": 0, "media": 0, "resolved": 0, "groups": 0}
    if not groups:
        return stats
    if refresh and not sync_raw_snapshot() and not os.path.exists(RAW_DB):
        return stats
    if not os.path.exists(RAW_DB):
        return stats
    row = conn.execute("select seq from media_cursor where source='raw_turn'").fetchone()
    turn = (row[0] if row else 0) % len(groups)
    raw = open_enc(RAW_DB, readonly=True)
    raw.execute("pragma query_only=on")
    started = time.time()
    try:
        new_budget = max(1.5, budget * (0.6 if history else 1.0))
        for code in groups[turn:] + groups[:turn]:
            if time.time() - started >= new_budget:
                break
            # 每群至少给 1.5 秒，否则读取就把预算吃光，媒体关联一轮也做不完
            _walk_raw(conn, raw, code, f"raw_new_{code}", True, per_group, 1.5, stats)
        left = budget - (time.time() - started)
        if history and left > 0.5:
            stats["groups"] += 1
            _walk_raw(conn, raw, groups[turn], f"raw_hist_{groups[turn]}", False,
                      per_group, left, stats)
    finally:
        raw.close()
    conn.execute("""insert into media_cursor(source,seq) values('raw_turn',?)
        on conflict(source) do update set seq=excluded.seq""", (turn + 1,))
    conn.commit()
    return stats


def sync_from_raw(conn, mappings):
    from snapshot import open_enc

    ensure_schema(conn)
    mappings = [r for r in mappings if r[1] and MARKERS.search(r[3] or "")]
    if not mappings:
        return {"matched": 0, "media": 0, "resolved": 0}
    probes = [r[1] for r in mappings[:3]]
    if not sync_raw_snapshot(probe_ids=probes) and not os.path.exists(RAW_DB):
        raise RuntimeError("没有可用的 nt_msg 快照")
    raw = open_enc(RAW_DB, readonly=True)
    raw.execute("pragma query_only=on")
    try:
        return _public_stats(_sync_mappings(conn, mappings, raw))
    finally:
        raw.close()


def resolve_pending(conn, limit=1000, days=None):
    ensure_schema(conn)
    if days is None:
        index_pic_tree(conn)
        rows = conn.execute("""select md5,name,bytes,rowid from msg_media
            where kind='image' and hash is null and md5<>''""").fetchall()
    else:
        rows = conn.execute("""select mm.md5,mm.name,mm.bytes,mm.rowid from msg_media mm
            join msg m on m.rowid=mm.rowid
            where mm.kind='image' and mm.hash is null and mm.md5<>'' and m.ts>=?
            order by m.ts desc limit ?""", (time.time() - days * 86400, limit)).fetchall()
    pending = {}
    for md5, name, size, rowid in rows:
        if md5 in pending:
            continue
        row = conn.execute("select ts from msg where rowid=?", (rowid,)).fetchone()
        pending[md5] = (name, size or 0, row[0] if row else int(time.time()))
    resolved = 0
    for md5, (name, size, ts) in pending.items():
        h = resolve_image(conn, md5, name, ts, size=size)
        if h:
            conn.execute("update msg_media set hash=? where kind='image' and md5=? and hash is null", (h, md5))
            resolved += 1
    conn.commit()
    return {"pending": len(pending), "resolved": resolved}


def relink_media(conn, limit=400, budget=3.0, every=1200, force=False):
    """老记录只有元数据、字节没进缓存的，按 md5 重新指回本机文件并补硬链。"""
    ensure_schema(conn)
    now = int(time.time())
    if not force:
        row = conn.execute("select seq from media_cursor where source='media_relink'").fetchone()
        if row and now - row[0] < every:
            return {"scanned": 0, "relinked": 0}
    rows = conn.execute("""select hash, md5 from media
        where (path is null or path='') and md5 is not null and md5<>'' limit ?""", (limit,)).fetchall()
    if not rows:
        return {"scanned": 0, "relinked": 0}
    started = time.time()
    fixed = 0
    for h, md5 in rows:
        if fixed and time.time() - started >= budget:
            break
        row = conn.execute("select path from pic_index where md5=?", (md5.lower(),)).fetchone()
        path = row[0] if row and row[0] else ""
        if not path or not os.path.isfile(path):
            path = find_qq_image(md5, "", now)
        if not path:
            continue
        try:
            st = os.stat(path)
            dst_dir = os.path.join(media_dir(), h[:2])
            os.makedirs(dst_dir, exist_ok=True)
            dst = os.path.join(dst_dir, h + (os.path.splitext(path)[1].lower() or ".jpg"))
            if not os.path.exists(dst):
                try:
                    os.link(path, dst)
                except OSError:
                    shutil.copy2(path, dst)
        except OSError:
            continue
        conn.execute("update media set path=?, bytes=?, mtime=? where hash=?",
                     (dst, int(st.st_size), int(st.st_mtime), h))
        fixed += 1
    conn.execute("""insert into media_cursor(source,seq) values('media_relink',?)
        on conflict(source) do update set seq=excluded.seq""", (now,))
    conn.commit()
    return {"scanned": len(rows), "relinked": fixed}


def resolve_backlog(conn, limit=120, budget=1.5, every=21600, months_back=3):
    """把「磁盘上已经有了但当时没落上」的老图片分批补上，试过的按冷却期再试，不重复扫盘。"""
    ensure_schema(conn)
    now = int(time.time())
    rows = conn.execute("""select mm.md5,mm.name,mm.bytes,mm.rowid,m.ts from msg_media mm
        join msg m on m.rowid=mm.rowid
        where mm.kind='image' and mm.hash is null and mm.md5<>''
          and not exists(select 1 from media_retry r where r.rowid=mm.rowid and r.updated>?)
        order by m.ts desc limit ?""", (now - every, limit)).fetchall()
    if not rows:
        return {"pending": 0, "resolved": 0, "indexed": 0}
    started = time.time()
    scan = index_pic_tree(conn, months_back=months_back, budget=max(budget / 4, 0.4))
    seen = set()
    resolved = 0
    tried = 0
    for md5, name, size, rowid, ts in rows:
        if tried and time.time() - started >= budget:
            break
        tried += 1
        if md5 not in seen:
            seen.add(md5)
            h = resolve_image(conn, md5, name, ts, size=size or 0)
            if h:
                conn.execute("update msg_media set hash=? where kind='image' and md5=? and hash is null",
                             (h, md5))
                resolved += 1
        conn.execute("insert or replace into media_retry(rowid,updated) values(?,?)", (rowid, now))
    conn.commit()
    return {"pending": tried, "resolved": resolved, "indexed": scan["named"],
            "secs": round(time.time() - started, 1)}


def auto_fetch_due(conn, groups, since, limit=1):
    """自动下载候选：开启时刻之后落库、属于监控群、尚未缓存、且这张图（按 md5）从没自动试过。"""
    codes = sorted({int(g) for g in (groups or [])})
    if not codes or not since:
        return []
    marks = ",".join(["?"] * len(codes))
    rows = conn.execute(
        f"""select mm.rowid, mm.idx, lower(mm.md5) from msg m
            join msg_media mm on mm.rowid = m.rowid
            where m.ts >= ? and m.code in ({marks})
              and mm.kind = 'image' and mm.hash is null and coalesce(mm.md5, '') <> ''
              and not exists(select 1 from auto_fetch_attempt a where a.md5 = lower(mm.md5))
            order by m.ts, mm.rowid, mm.idx limit ?""",
        [int(since)] + codes + [int(limit)]).fetchall()
    return [(int(r[0]), int(r[1]), r[2]) for r in rows]


def record_auto_fetch(conn, md5, rowid, idx, result):
    conn.execute(
        "insert or replace into auto_fetch_attempt(md5, rowid, idx, ts, ok, reason) "
        "values(?,?,?,?,?,?)",
        (str(md5).lower(), int(rowid), int(idx), int(time.time()),
         1 if result.get("ok") else 0,
         str(result.get("source") or result.get("reason") or "")))
    conn.commit()


def attach_to_rows(conn, rows):
    if not rows:
        return
    ids = [int(r["rowid"]) for r in rows]
    marks = ",".join(["?"] * len(ids))
    found = {}
    for r in conn.execute(f"""select rowid,idx,kind,name,bytes,width,height,hash
            from msg_media where rowid in ({marks}) order by rowid,idx""", ids):
        found.setdefault(str(r[0]), []).append({
            "idx": r[1], "kind": r[2], "name": r[3], "bytes": r[4], "width": r[5],
            "height": r[6], "hash": r[7],
        })
    for row in rows:
        row["media"] = found.get(str(row["rowid"]), [])


GCHATPIC_URL = "https://gchat.qpic.cn/gchatpic_new/0/0-0-{md5}/0"


def _no_proxy_get(url, timeout=12, limit=40 * 1024 * 1024):
    """直连：本机系统代理是 fake-IP 模式，走它会劫持回环和直连请求。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0", "Accept": "image/*,*/*;q=0.8"})
    with opener.open(req, timeout=timeout) as resp:
        return resp.read(limit), (resp.headers.get("Content-Type") or "").lower()


def _media_file_ok(conn, hash_value):
    row = conn.execute("select ext, path from media where hash=?", (hash_value,)).fetchone()
    return bool(row) and os.path.isfile(media_file_path(hash_value, row[0], row[1] or ""))


NT_ORIGIN_HOST = "multimedia.nt.qq.com.cn"
RKEY_RE = re.compile(rb"rkey=([A-Za-z0-9_\-%]{30,600})")
RKEY_REUSE_SECS = 3600
_RKEY_LOCK = threading.Lock()
_RKEY_STATE = {"rkey": "", "ts": 0.0}


def _nt_url_from_blob(blob, md5):
    """从消息元素里找目标图片的 NT 原始下载地址（spec=0）。"""
    for values in _collect_segments(blob):
        if KINDS.get(_num(values.get(45002))) != "image":
            continue
        raw_md5 = values.get(45406)
        if not (isinstance(raw_md5, bytes) and len(raw_md5) == 16 and raw_md5.hex() == md5):
            continue
        path = _text(values.get(45804)).strip()
        if not path.startswith("/download?") or "spec=0" not in path:
            continue
        host = _text(values.get(45816)).strip()
        if not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]+", host or ""):
            host = NT_ORIGIN_HOST
        return host, path
    return None


def _nt_original_info(conn, rowid, md5):
    row = conn.execute("select srcid from msg where rowid=?", (int(rowid),)).fetchone()
    if not row or not row[0] or not os.path.exists(RAW_DB):
        return None
    from snapshot import open_enc

    try:
        raw = open_enc(RAW_DB, readonly=True)
    except RAW_DB_ERRORS:
        return None
    try:
        raw.execute("pragma query_only=on")
        try:
            found = raw.execute('select "40800" from group_msg_table where "40001"=?',
                                (row[0],)).fetchone()
        except RAW_DB_ERRORS:
            found = None
    finally:
        raw.close()
    if not found or not found[0]:
        return None
    return _nt_url_from_blob(found[0], md5)


def _qq_main_pids():
    try:
        import psutil
    except ImportError:
        return []
    pids = []
    for proc in psutil.process_iter(["name", "pid", "cmdline", "memory_info"]):
        try:
            if (proc.info["name"] or "").lower() != "qq.exe":
                continue
            if any("--type=" in arg for arg in (proc.info["cmdline"] or [])):
                continue
            mem = proc.info.get("memory_info")
            if mem is not None and mem.rss >= 100 << 20:
                pids.append(proc.info["pid"])
        except psutil.Error:
            continue
    return pids


def _scan_qq_rkeys():
    """只读扫描 QQ 主进程私有可写内存，提取 rkey 会话凭证候选（不注入、不写目标进程）。"""
    if sys.platform != "win32":
        return []
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return []
    pids = _qq_main_pids()
    if not pids:
        return []
    kernel32 = ctypes.windll.kernel32
    PROCESS_VM_READ = 0x0010
    PROCESS_QUERY_INFORMATION = 0x0400
    MEM_COMMIT = 0x1000
    MEM_PRIVATE = 0x20000
    PAGE_GUARD = 0x100
    CHUNK = 8 << 20

    class MBI(ctypes.Structure):
        _fields_ = [
            ("BaseAddress", ctypes.c_void_p),
            ("AllocationBase", ctypes.c_void_p),
            ("AllocationProtect", wintypes.DWORD),
            ("RegionSize", ctypes.c_size_t),
            ("State", wintypes.DWORD),
            ("Protect", wintypes.DWORD),
            ("Type", wintypes.DWORD),
        ]

    found = {}
    buf = ctypes.create_string_buffer(CHUNK)
    read = ctypes.c_size_t(0)
    for pid in pids:
        handle = kernel32.OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION, False, pid)
        if not handle:
            continue
        try:
            addr = 0
            mbi = MBI()
            while addr < 0x7FFFFFFF0000:
                if not kernel32.VirtualQueryEx(handle, ctypes.c_void_p(addr), ctypes.byref(mbi),
                                               ctypes.sizeof(mbi)):
                    break
                size = mbi.RegionSize
                protect = mbi.Protect
                if (mbi.State != MEM_COMMIT or mbi.Type != MEM_PRIVATE
                        or (protect & 0xFF) not in (0x04, 0x08) or protect & PAGE_GUARD):
                    addr += size
                    continue
                pos = 0
                while pos < size:
                    want = min(CHUNK, size - pos)
                    if kernel32.ReadProcessMemory(handle, ctypes.c_void_p(addr + pos), buf, want,
                                                  ctypes.byref(read)):
                        data = buf.raw[: read.value]
                        if b"rkey=" in data:
                            for m in RKEY_RE.finditer(data):
                                key = m.group(1).decode("ascii", "replace")
                                found[key] = found.get(key, 0) + 1
                    pos += want - 700 if want > 700 else want
                addr += size
        finally:
            kernel32.CloseHandle(handle)
    items = list(found.items())
    # 类型 4（CAQS 前缀）是 appid 1407 原图下载用的那类；出现次数少的更可能是刚刷新的凭证
    items.sort(key=lambda kv: (0 if kv[0].startswith("CAQS") else 1, kv[1]))
    return [k for k, _ in items]


def _rkey_get(url, timeout, limit):
    try:
        data, _ctype = _no_proxy_get(url, timeout=timeout, limit=limit)
        return data
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, TimeoutError, ValueError):
        return None


def _rkey_download(conn, rowid, md5, size):
    """带 rkey 下载 NT 原图。返回 (data, via)；data 为 None 时 via 说明失败原因。"""
    info = _nt_original_info(conn, rowid, md5)
    if not info:
        return None, "no_url"
    host, path = info
    base = f"https://{host}{path}"
    limit = max(40 * 1024 * 1024, int(size or 0) + 1024 * 1024)

    def good(data):
        if data is None:
            return False
        if size and len(data) != int(size):
            return False
        return hashlib.md5(data).hexdigest() == md5

    with _RKEY_LOCK:
        cached = _RKEY_STATE.get("rkey") or ""
        if cached and time.time() - _RKEY_STATE.get("ts", 0.0) < RKEY_REUSE_SECS:
            data = _rkey_get(f"{base}&rkey={cached}", 20, limit)
            if good(data):
                return data, "rkey"
            _RKEY_STATE["rkey"] = ""
        candidates = _scan_qq_rkeys()
        if not candidates:
            return None, "no_qq"
        pool = ThreadPoolExecutor(max_workers=6)
        try:
            pending = {pool.submit(_rkey_get, f"{base}&rkey={key}", 15, limit): key
                       for key in candidates}
            for fut in as_completed(pending):
                try:
                    data = fut.result()
                except Exception:
                    continue
                if good(data):
                    _RKEY_STATE["rkey"] = pending[fut]
                    _RKEY_STATE["ts"] = time.time()
                    return data, "rkey"
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
    return None, "rejected"


def _rkey_fail_message(via):
    if via == "no_url":
        return ("消息里没有这张图的原始下载地址（可能 QQ 已清理这条消息）；"
                "在 QQ 里打开这条消息点一下「查看原图」，再回来点占位图")
    if via == "no_qq":
        return ("没读到 QQ 的登录凭证：请确认 QQ 正在运行并已登录后再点一次；"
                "也可以直接在 QQ 里打开这条消息点「查看原图」")
    return ("QQ 图床没有放行这张图：登录凭证可能刚过期，"
            "在 QQ 里点一下「查看原图」或稍后再点占位图")


def fetch_original(conn, rowid, idx):
    """下载一张未缓存图片的原图（手动点占位图，或自动下载线程触发）：
    先重查本地缓存，再对这张图试一次 QQ 图床匿名直链，
    匿名直链被拒的新式（NT）图片再带 QQ 登录会话的 rkey 试一次。

    自动回补（匹配本机已落盘文件）仍是纯本地；只有手动点某一张图、或开启自动下载后
    对监控群开启后新落库的图，才会发起网络请求。
    """
    ensure_schema(conn)
    row = conn.execute("""select mm.kind, mm.name, mm.md5, mm.bytes, mm.hash, coalesce(m.ts, 0)
        from msg_media mm left join msg m on m.rowid = mm.rowid
        where mm.rowid = ? and mm.idx = ?""", (int(rowid), int(idx))).fetchone()
    if not row:
        return {"ok": False, "reason": "not_found", "error": "没有这条图片记录，刷新消息流后再试"}
    kind, name, md5, size, existing, ts = row
    if existing and _media_file_ok(conn, existing):
        return {"ok": True, "hash": existing, "source": "cached"}
    if kind != "image":
        return {"ok": False, "reason": "unsupported", "error": "只有图片支持下载原图"}
    md5 = (md5 or "").lower()
    if not re.fullmatch(r"[0-9a-f]{32}", md5):
        return {"ok": False, "reason": "no_md5", "error": "这张图没有 MD5 指纹，定位不到原图"}
    ts = ts or int(time.time())
    h = resolve_image(conn, md5, name, ts, size=size or 0)
    if h and _media_file_ok(conn, h):
        conn.execute("update msg_media set hash=? where kind='image' and md5=? and hash is null",
                     (h, md5))
        conn.commit()
        return {"ok": True, "hash": h, "source": "local"}
    # QQ 刚在客户端里点开过的话文件刚落盘：补扫最近一个月索引再找一遍
    try:
        index_pic_tree(conn, months_back=1, budget=0.8)
    except OSError:
        pass
    h = resolve_image(conn, md5, name, ts, size=size or 0)
    if h and _media_file_ok(conn, h):
        conn.execute("update msg_media set hash=? where kind='image' and md5=? and hash is null",
                     (h, md5))
        conn.commit()
        return {"ok": True, "hash": h, "source": "local"}
    try:
        data, _ctype = _no_proxy_get(GCHATPIC_URL.format(md5=md5.upper()))
    except urllib.error.HTTPError as exc:
        if exc.code not in (400, 403, 404):
            return {"ok": False, "reason": "http_error", "error": f"QQ 图床返回 HTTP {exc.code}"}
        data, via = _rkey_download(conn, rowid, md5, size)
        if data is None:
            return {"ok": False, "reason": "rkey_required", "error": _rkey_fail_message(via)}
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        return {"ok": False, "reason": "network", "error": f"连不上 QQ 图床：{exc}"}
    if size and len(data) != int(size):
        return {"ok": False, "reason": "mismatch",
                "error": f"下载到的内容 {len(data)} 字节，和记录 {size} 字节对不上，已丢弃"}
    if hashlib.md5(data).hexdigest() != md5:
        return {"ok": False, "reason": "mismatch", "error": "下载到的内容 MD5 对不上，已丢弃"}
    ext = os.path.splitext(name or "")[1].lower()
    if ext not in IMG_EXTS:
        ext = ".jpg"
    tmp_dir = os.path.join(WORK, "media_fetch_tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    tmp = os.path.join(tmp_dir, md5 + ext)
    with open(tmp, "wb") as handle:
        handle.write(data)
    try:
        h = media_add_path(conn, tmp, md5)
        if not _media_file_ok(conn, h):
            # media 表里有旧记录但文件早没了：media_add_path 不会再落盘，这里补写
            dst_dir = os.path.join(media_dir(), h[:2])
            os.makedirs(dst_dir, exist_ok=True)
            dst = os.path.join(dst_dir, h + ext)
            shutil.copy2(tmp, dst)
            conn.execute("update media set path=?, ext=? where hash=?", (dst, ext, h))
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    conn.execute("update msg_media set hash=? where kind='image' and md5=? and hash is null",
                 (h, md5))
    conn.commit()
    return {"ok": True, "hash": h, "source": "download", "bytes": len(data)}


def backfill():
    from snapshot import open_enc

    conn = sqlite3.connect(DB)
    ensure_schema(conn)
    print("  建立本地原图文件名索引…", flush=True)
    print(f"  已索引 {index_pic_names(conn)} 个原图文件", flush=True)
    candidates = conn.execute("""select rowid,ts,text from msg
        where instr(text,'[图片]')>0 or instr(text,'[视频]')>0
           or instr(text,'[文件]')>0 or instr(text,'[语音]')>0
           or instr(text,'[表情]')>0 order by rowid""").fetchall()
    fts = open_enc(FTS_DB)
    fts.execute("pragma query_only=on")
    all_rows = []
    for rowid, ts, text in candidates:
        try:
            row = fts.execute('select "40001" from group_msg_fts where rowid=?', (rowid,)).fetchone()
        except (sqlite3.DatabaseError, sqlcipher3.dbapi2.DatabaseError):
            row = None
        if row and row[0]:
            all_rows.append((rowid, row[0], ts, text))
    fts.close()
    print(f"  找到 {len(all_rows)} 条非文本消息，准备原始元素快照…", flush=True)
    probes = [r[1] for r in all_rows[-3:]]
    if not sync_raw_snapshot(probe_ids=probes) and not os.path.exists(RAW_DB):
        raise RuntimeError("没有可用的 nt_msg 快照")
    raw = open_enc(RAW_DB, readonly=True)
    raw.execute("pragma query_only=on")
    total = matched = media_count = resolved = 0
    for start in range(0, len(all_rows), 500):
        chunk = all_rows[start:start + 500]
        stats = _sync_mappings(conn, chunk, raw)
        total += len(chunk)
        matched += stats["matched"]
        media_count += stats["media"]
        resolved += stats["resolved"]
        if total % 2000 == 0:
            print(f"  已扫描 {total} 条非文本消息…", flush=True)
    raw.close()
    conn.close()
    print(f"完成：扫描 {total}，匹配原始消息 {matched}，图片/视频元素 {media_count}，本地可用图片 {resolved}")
    return 0


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "backfill"
    if mode == "index":
        conn = sqlite3.connect(DB)
        print(f"已索引 {index_pic_names(conn)} 个原图文件")
        conn.close()
    elif mode == "resolve":
        conn = sqlite3.connect(DB)
        print(resolve_pending(conn))
        conn.close()
    else:
        sys.exit(backfill())
