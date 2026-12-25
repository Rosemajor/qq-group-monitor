"""按需调用本机 Umi-OCR HTTP 接口，提取已缓存图片的文字供搜索。"""

import base64
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import time
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed

import media_cache
import msg_media
import rules

DEFAULT_URL = "http://127.0.0.1:1224"
MAX_EDGE = 2400
MAX_TEXT = 8000
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")
EXTS_SQL = ",".join("'%s'" % ext for ext in IMAGE_EXTS)


def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _tiny_png():
    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data +
                struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    width = height = 24
    raw = b"".join(b"\x00" + b"\xff\xff\xff" * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" +
            chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) +
            chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


_TINY_PNG = _tiny_png()


def base_url(cfg=None):
    cfg = cfg if cfg is not None else rules.load()
    raw = str(cfg.get("ocr_url") or "").strip().rstrip("/")
    return raw or DEFAULT_URL


def ensure_schema(conn):
    conn.execute("""create table if not exists media_ocr(
        hash text primary key,
        text text not null default '',
        status text not null default '',
        engine text not null default '',
        updated integer not null default 0)""")
    conn.execute("create index if not exists media_ocr_status on media_ocr(status, updated)")


def table_exists(conn):
    try:
        return bool(conn.execute(
            "select 1 from sqlite_master where type='table' and name='media_ocr'").fetchone())
    except sqlite3.Error:
        return False


def _prepare_image(path):
    with open(path, "rb") as handle:
        data = handle.read()
    if len(data) <= 2 * 1024 * 1024:
        return data
    ffmpeg = media_cache.FFMPEG or shutil.which("ffmpeg") or ""
    if not ffmpeg:
        return data
    tmp_dir = tempfile.mkdtemp(prefix="qqocr_")
    dst = os.path.join(tmp_dir, "in.jpg")
    try:
        subprocess.run(
            [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", path,
             "-vf", "scale='min(iw,2400)':'min(ih,2400)':force_original_aspect_ratio=decrease",
             "-frames:v", "1", "-q:v", "4", dst],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False)
        if os.path.isfile(dst) and os.path.getsize(dst) > 0:
            with open(dst, "rb") as handle:
                return handle.read()
    except (OSError, subprocess.SubprocessError):
        pass
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    return data


def _call_ocr(url, image_bytes, timeout=60):
    body = {"base64": base64.b64encode(image_bytes).decode("ascii"), "lang": "ch"}
    req = urllib.request.Request(
        url.rstrip("/") + "/api/ocr",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    with _opener().open(req, timeout=timeout) as resp:
        data = json.load(resp)
    code = data.get("code")
    payload = data.get("data")
    if code == 101:
        return {"ok": True, "text": ""}
    if code == 100:
        texts = []
        if isinstance(payload, list):
            for block in payload:
                if isinstance(block, dict):
                    text = str(block.get("text") or "").strip()
                elif isinstance(block, str):
                    text = block.strip()
                else:
                    text = ""
                if text:
                    texts.append(text)
        elif isinstance(payload, str) and payload.strip():
            texts.append(payload.strip())
        return {"ok": True, "text": "\n".join(texts)[:MAX_TEXT]}
    shown = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return {"ok": False, "error": f"OCR 返回 code={code}: {str(shown)[:140]}"}


def ping(cfg=None, timeout=4):
    url = base_url(cfg)
    try:
        res = _call_ocr(url, _TINY_PNG, timeout=timeout)
        return {"ok": bool(res.get("ok")), "url": url,
                "error": "" if res.get("ok") else str(res.get("error") or "")[:160]}
    except Exception as exc:
        return {"ok": False, "url": url, "error": f"{type(exc).__name__}: {exc}"[:160]}


def _ocr_one(url, path):
    try:
        data = _prepare_image(path)
    except OSError as exc:
        return {"ok": False, "error": f"读取图片失败：{exc}"[:160]}
    last = ""
    for attempt in range(2):
        try:
            res = _call_ocr(url, data)
            if res.get("ok"):
                return res
            last = str(res.get("error") or "")
        except Exception as exc:
            last = f"{type(exc).__name__}: {exc}"
        if attempt == 0:
            time.sleep(0.25)
    return {"ok": False, "error": last[:160]}


def _candidate_rows(conn, days=0, force=False, limit=None):
    since = time.time() - int(days) * 86400 if int(days or 0) > 0 else 0
    sql = f"""select m.hash, m.ext, coalesce(m.path,'') path
        from media m
        left join media_ocr o on o.hash = m.hash
        where lower(m.ext) in ({EXTS_SQL}) and m.mtime >= ?
          and (o.hash is null or (? = 1 and o.status = 'error'))
        order by case when o.hash is null then 0 else 1 end, m.mtime desc"""
    args = [since, 1 if force else 0]
    if limit:
        sql += " limit ?"
        args.append(int(limit))
    return conn.execute(sql, args).fetchall()


def remaining(conn, force=False, days=0):
    try:
        if not table_exists(conn):
            return int(conn.execute(
                f"select count(*) from media where lower(ext) in ({EXTS_SQL})").fetchone()[0])
        since = time.time() - int(days) * 86400 if int(days or 0) > 0 else 0
        sql = f"""select count(*) from media m left join media_ocr o on o.hash=m.hash
            where lower(m.ext) in ({EXTS_SQL}) and m.mtime >= ?
              and (o.hash is null or (? = 1 and o.status = 'error'))"""
        return int(conn.execute(sql, (since, 1 if force else 0)).fetchone()[0])
    except sqlite3.Error:
        return 0


def stats(conn):
    out = {"total": 0, "done": 0, "with_text": 0, "failed": 0, "pending": 0}
    try:
        out["total"] = int(conn.execute(
            f"select count(*) from media where lower(ext) in ({EXTS_SQL})").fetchone()[0])
    except sqlite3.Error:
        return out
    if table_exists(conn):
        try:
            out["done"] = int(conn.execute(
                "select count(*) from media_ocr where status='ok'").fetchone()[0])
            out["with_text"] = int(conn.execute(
                "select count(*) from media_ocr where status='ok' and text<>''").fetchone()[0])
            out["failed"] = int(conn.execute(
                "select count(*) from media_ocr where status='error'").fetchone()[0])
            out["pending"] = group_pending(conn)
        except sqlite3.Error:
            pass
    else:
        out["pending"] = out["total"]
    return out


def group_pending(conn):
    return int(conn.execute(
        f"""select count(*) from media m left join media_ocr o on o.hash=m.hash
            where lower(m.ext) in ({EXTS_SQL}) and o.hash is null""").fetchone()[0])


def scan(conn, cfg=None, limit=10, force=False, days=0):
    ensure_schema(conn)
    url = base_url(cfg)
    limit = max(1, min(30, int(limit or 10)))
    rows = _candidate_rows(conn, days=days, force=force, limit=limit)
    tasks = []
    for row in rows:
        path = msg_media.media_file_path(row["hash"], row["ext"], row["path"] or "")
        if os.path.isfile(path):
            tasks.append((row["hash"], path, ""))
        else:
            tasks.append((row["hash"], "", "图片缓存文件不在本机"))
    live = [(h, p) for h, p, _err in tasks if p]
    result = {"ok": True, "processed": 0, "with_text": 0, "empty": 0, "failed": 0,
              "remaining": 0, "errors": [], "url": url}
    if live:
        probe = ping(cfg, timeout=3)
        if not probe.get("ok"):
            result.update(ok=False, processed=0,
                          error=f"连不上本机 OCR 服务（{url}）：先启动 Umi-OCR 并打开 HTTP 接口。{probe.get('error', '')}"[:240],
                          remaining=remaining(conn, force=force, days=days))
            return result
    ok_text = empty = failed = 0
    errors = []
    if tasks:
        results = {}
        if live:
            with ThreadPoolExecutor(max_workers=min(3, len(live))) as pool:
                futures = {pool.submit(_ocr_one, url, path): h for h, path in live}
                for future in as_completed(futures):
                    results[futures[future]] = future.result()
        now = int(time.time())
        for h, path, err in tasks:
            if not path:
                res = {"ok": False, "error": err}
            else:
                res = results.get(h) or {"ok": False, "error": "未知错误"}
            text = str(res.get("text") or "")[:MAX_TEXT] if res.get("ok") else ""
            status = "ok" if res.get("ok") else "error"
            conn.execute(
                """insert into media_ocr(hash,text,status,engine,updated) values(?,?,?,?,?)
                   on conflict(hash) do update set text=excluded.text, status=excluded.status,
                   engine=excluded.engine, updated=excluded.updated""",
                (h, text, status, "umi-ocr", now))
            if res.get("ok"):
                if text.strip():
                    ok_text += 1
                else:
                    empty += 1
            else:
                failed += 1
                if len(errors) < 3:
                    errors.append(f"{h[:8]}: {str(res.get('error') or '')[:120]}")
        conn.commit()
    result.update(processed=len(tasks), with_text=ok_text, empty=empty, failed=failed,
                  errors=errors, remaining=remaining(conn, force=force, days=days))
    return result


def search(conn, kw, days=30, limit=60):
    kw = str(kw or "").strip()
    if not kw or not table_exists(conn):
        return []
    since = 0 if int(days or 30) == 9999 else time.time() - int(days or 30) * 86400
    try:
        rows = conn.execute(
            f"""select o.hash, o.text, o.updated, m.ext, m.bytes, m.mtime,
                   (select mm.rowid from msg_media mm where mm.hash=o.hash
                    order by mm.rowid desc limit 1) rowid,
                   (select m2.code from msg_media mm join msg m2 on m2.rowid=mm.rowid
                    where mm.hash=o.hash order by mm.rowid desc limit 1) code,
                   (select m2.ts from msg_media mm join msg m2 on m2.rowid=mm.rowid
                    where mm.hash=o.hash order by mm.rowid desc limit 1) ts,
                   (select g.name from msg_media mm join msg m2 on m2.rowid=mm.rowid
                    left join grp g on g.code=m2.code
                    where mm.hash=o.hash order by mm.rowid desc limit 1) name,
                   (select p.nick from msg_media mm join msg m2 on m2.rowid=mm.rowid
                    left join person p on p.uid=m2.uid
                    where mm.hash=o.hash order by mm.rowid desc limit 1) who
                from media_ocr o join media m on m.hash=o.hash
                where o.status='ok' and o.text like ? and m.mtime >= ?
                order by m.mtime desc limit ?""",
            (f"%{kw}%", since, max(1, min(200, int(limit or 60))))).fetchall()
    except sqlite3.Error:
        return []
    out = []
    for row in rows:
        item = dict(row)
        if item.get("rowid") is not None:
            item["rowid"] = str(item["rowid"])
        item["ts"] = int(item.get("ts") or 0)
        out.append(item)
    return out
