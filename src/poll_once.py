"""采集一次：FTS 持久快照增量读文本，媒体索引与原始消息 WAL 补媒体。

常驻监控由数据库目录变更触发；主库只在 checkpoint/扩容时刷新。
用法：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe src/poll_once.py
"""

import json
import os
import sqlite3
import sqlcipher3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import msg_media  # noqa: E402
from snapshot import OUT, move_rows, open_enc, sync_snapshot  # noqa: E402


def quiet(*args, **kwargs):
    pass


def _validate_fts(path):
    conn = open_enc(path, readonly=True)
    conn.execute("pragma query_only=on")
    try:
        return bool(conn.execute("select count(*) from sqlite_master where type='table' and name='group_msg_fts'").fetchone()[0])
    except (sqlite3.DatabaseError, sqlcipher3.dbapi2.DatabaseError):
        return False
    finally:
        conn.close()


def _dedupe_new_rows(plain, moved_ids):
    moved_set = set(moved_ids)
    srcids = []
    for start in range(0, len(moved_ids), 400):
        chunk = moved_ids[start:start + 400]
        marks = ",".join("?" for _ in chunk)
        srcids.extend(r[0] for r in plain.execute(
            f"""select distinct m.srcid from msg m
                where m.rowid in ({marks}) and m.srcid is not null
                  and exists(select 1 from msg x where x.srcid=m.srcid and x.rowid<>m.rowid)
                order by m.srcid""", chunk).fetchall())
    removed = 0
    canonical_ids = []
    columns = "rowid,code,ts,uid,sender,kind,sub,text,extra"
    for srcid in dict.fromkeys(srcids):
        all_rows = plain.execute(
            f"""select {columns} from msg m where srcid=?
                order by (exists(select 1 from msg_media mm where mm.rowid=m.rowid)
                          + exists(select 1 from msg_voice v where v.rowid=m.rowid)) desc,
                         rowid""", (srcid,)).fetchall()
        new_rows = [r for r in all_rows if r[0] in moved_set]
        old_rows = [r for r in all_rows if r[0] not in moved_set]
        if not new_rows:
            continue
        canonical = all_rows[0]
        canonical_id = canonical[0]
        ids = [r[0] for r in all_rows]
        marks = ",".join("?" for _ in ids)
        placeholders = {"[图片]", "[视频]", "[语音]", "[文件]"}
        for kind, name in plain.execute(
            f"select kind,name from msg_media where rowid in ({marks})", ids
        ):
            if kind == "file":
                placeholders.add("[文件]" + os.path.basename(name or ""))

        def preferred(index, skip_placeholders=False):
            for row in new_rows:
                value = row[index]
                if value in (None, ""):
                    continue
                if skip_placeholders and str(value).strip() in placeholders:
                    continue
                return value
            if canonical[index] not in (None, ""):
                value = canonical[index]
                if not skip_placeholders or str(value).strip() not in placeholders:
                    return value
            for row in old_rows:
                value = row[index]
                if value in (None, ""):
                    continue
                if skip_placeholders and str(value).strip() in placeholders:
                    continue
                return value
            return canonical[index]

        text = preferred(7, skip_placeholders=True)
        if text in (None, ""):
            text = preferred(7)
        plain.execute(
            """update msg set code=?,ts=?,uid=?,sender=?,kind=?,sub=?,text=?,extra=?
               where rowid=?""",
            (preferred(1), preferred(2), preferred(3), preferred(4),
             preferred(5), preferred(6), text, preferred(8), canonical_id))
        for row in all_rows:
            if row[0] != canonical_id:
                plain.execute("delete from msg where rowid=?", (row[0],))
                removed += 1
        canonical_ids.append(canonical_id)
    return removed, canonical_ids


def _rows_by_ids(plain, rowids):
    rows = []
    for start in range(0, len(rowids), 400):
        chunk = rowids[start:start + 400]
        marks = ",".join("?" for _ in chunk)
        rows.extend(plain.execute(
            f"""select m.rowid, m.code, g.name, m.ts, m.uid,
                       coalesce(p.nick,''), m.text, m.extra
                from msg m left join grp g on g.code=m.code
                left join person p on p.uid=m.uid
                where m.rowid in ({marks}) order by m.rowid""", chunk).fetchall())
    return rows


def _mappings_by_ids(plain, rowids):
    mappings = []
    for start in range(0, len(rowids), 400):
        chunk = rowids[start:start + 400]
        marks = ",".join("?" for _ in chunk)
        mappings.extend(plain.execute(
            f"select rowid,srcid,ts,text from msg where rowid in ({marks})", chunk).fetchall())
    return mappings


FUNNEL_TOTALS_FILE = os.path.join(os.path.dirname(OUT), "funnel_totals.json")
FUNNEL_TOTALS_TTL = 6 * 3600


def refresh_funnel_totals(force=False):
    """消息总数要全表扫（1.5G 库实测 65 秒），只在这里跑，别放进面板进程拖死接口。"""
    try:
        with open(FUNNEL_TOTALS_FILE, encoding="utf-8") as handle:
            old = json.load(handle)
        if not force and time.time() - float(old.get("ts") or 0) < FUNNEL_TOTALS_TTL:
            return False
    except (OSError, ValueError, TypeError):
        pass
    cfg = json.load(open(os.path.join(os.path.dirname(OUT), "config.json"), encoding="utf-8"))
    groups = [int(g) for g in cfg.get("groups", []) if str(g).isdigit()]
    if not groups:
        return False
    db = sqlite3.connect(f"file:{OUT.replace(os.sep, '/')}?mode=ro", uri=True)
    try:
        marks = ",".join("?" for _ in groups)
        payload = {"ts": time.time(), "groups": groups,
                   "total_all": db.execute("select count(*) from msg").fetchone()[0],
                   "total_watch": db.execute(
                       f"select count(*) from msg where code in ({marks})", groups).fetchone()[0],
                   "loading": False}
    finally:
        db.close()
    tmp = FUNNEL_TOTALS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False)
    os.replace(tmp, FUNNEL_TOTALS_FILE)
    return True


def poll(verbose=True, groups=None):
    plain = sqlite3.connect(OUT, timeout=30)
    msg_media.ensure_schema(plain)
    plain.execute("create table if not exists sync_state(key text primary key, value integer)")
    state = plain.execute("select value from sync_state where key='fts_rowid'").fetchone()
    watermark = state[0] if state else None
    t0 = time.time()
    fts_path, fts_snap = sync_snapshot("group_msg_fts.db", validate=_validate_fts)
    src = open_enc(fts_path, readonly=True)
    if watermark is None:
        watermark = src.execute("select coalesce(max(rowid),0) from group_msg_fts").fetchone()[0]
    moved, skipped, new_watermark, moved_ids = move_rows(
        src, plain, watermark, verbose=verbose, collect=True)
    src.close()
    deduped, canonical_ids = _dedupe_new_rows(plain, moved_ids)
    plain.execute("insert or replace into sync_state(key,value) values('fts_rowid',?)", (new_watermark,))
    plain.commit()
    t1 = time.time()
    mapping_ids = list(dict.fromkeys(moved_ids + canonical_ids))
    mappings = _mappings_by_ids(plain, mapping_ids)
    media_stats = msg_media.sync_files_media(plain, groups or [], mappings)
    try:
        raw_stats = msg_media.sync_raw_messages(plain, groups or [], days=14, scan_history=False)
        pending_stats = msg_media.resolve_pending(plain, limit=200, days=2)
        backlog_stats = msg_media.resolve_backlog(plain)
        msg_media.relink_media(plain)
        history_stats = msg_media.sync_raw_history(plain, groups or [], per_group=3000,
                                                   budget=3.0, history=False)
        pending_stats = {"pending": pending_stats["pending"] + backlog_stats["pending"],
                         "resolved": pending_stats["resolved"] + backlog_stats["resolved"]}
    except Exception as exc:
        print(f"  原始消息补图跳过：{type(exc).__name__} {exc}", flush=True)
        raw_stats = {"scanned": 0, "inserted": 0, "rowids": [], "snapshot_secs": 0.0,
                     "error": f"{type(exc).__name__}: {exc}"}
        pending_stats = {"pending": 0, "resolved": 0}
        history_stats = {"scanned": 0, "inserted": 0, "media": 0, "resolved": 0, "groups": 0}
    rowids = list(dict.fromkeys(mapping_ids + media_stats.get("rowids", [])
                                + raw_stats.get("rowids", [])))
    rows = _rows_by_ids(plain, rowids)
    t2 = time.time()
    plain.close()
    if verbose:
        print(f"  FTS 快照 {fts_snap.get('secs', 0):.1f}s / 搬运 {t1-t0:.1f}s / 媒体 {t2-t1:.1f}s"
              f"（新增 {len(rows)} 行，跳过 {skipped}，去重 {deduped}，"
              f"原始补入 {raw_stats.get('inserted', 0)}，"
              f"回补媒体消息 {history_stats.get('inserted', 0)}）", flush=True)
    return rows, {"copy": round(fts_snap.get("secs", 0.0) + media_stats.get("snapshot_secs", 0.0)
                                + raw_stats.get("snapshot_secs", 0.0), 1),
                  "move": round((t1 - t0) + (t2 - t1), 1), "moved": len(rows),
                  "skipped": skipped, "deduped": deduped,
                  "collector": "fts-wal+media-index+raw-wal", "media": media_stats,
                  "raw": raw_stats, "history": history_stats}


def main():
    try:
        groups = json.load(open(os.path.join("work", "config.json"), encoding="utf-8")).get("groups", [])
    except (OSError, json.JSONDecodeError):
        groups = []
    rows, stats = poll(groups=groups)
    now = time.time()
    print(f"新增 {len(rows)} 条，耗时 {stats}")
    if rows:
        stamp = lambda x: time.strftime("%H:%M:%S", time.localtime(x))
        print(f"  {stamp(rows[0][3])} ~ {stamp(rows[-1][3])}，落库延迟 {(now - rows[-1][3]):.0f}s")
        for r in rows[-6:]:
            print(f"  {stamp(r[3])} [{str(r[2])[:18]}] {str(r[5])[:12]}: {str(r[6])[:60]}")
    json.dump({"count": len(rows), "stats": stats},
              open("work/last_poll.json", "w", encoding="utf-8"), ensure_ascii=False)


if __name__ == "__main__":
    main()
