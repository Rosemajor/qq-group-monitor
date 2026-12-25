"""用户侧消息状态、精品/候选全文检索与反馈统计。"""

import re
import sqlite3
import time

STATE_FIELDS = {
    "is_read": int,
    "starred": int,
    "tags": str,
    "note": str,
    "feedback": int,
    "feedback_reason": str,
}


def ensure_schema(conn):
    conn.executescript("""
    create table if not exists user_msg_state(
        rowid integer primary key,
        is_read integer not null default 0,
        manual_unread integer not null default 0,
        starred integer not null default 0,
        tags text not null default '',
        note text not null default '',
        feedback integer not null default 0,
        feedback_reason text not null default '',
        updated integer not null default 0);
    create index if not exists user_state_starred on user_msg_state(starred, updated);
    create index if not exists user_state_read on user_msg_state(is_read, updated);
    create index if not exists hit_code_ts on hit(code, ts);
    create index if not exists hit_ts_score on hit(ts, score);
    create index if not exists cand_code_ts on cand(code, ts);
    create index if not exists msg_code_ts on msg(code, ts);
    create index if not exists msg_ts_code on msg(ts, code);
    """)
    columns = {r[1] for r in conn.execute("pragma table_info(user_msg_state)")}
    if "manual_unread" not in columns:
        conn.execute("alter table user_msg_state add column manual_unread integer not null default 0")
    fts_broken = _fts_broken_update_triggers(conn)
    try:
        had_fts = conn.execute(
            "select 1 from sqlite_master where type='table' and name='hit_fts'").fetchone()
        if fts_broken:
            for name in ("hit_fts_ai", "hit_fts_ad", "hit_fts_au",
                         "cand_fts_ai", "cand_fts_ad", "cand_fts_au"):
                conn.execute(f"drop trigger if exists {name}")
        # FTS5 外部内容表不支持 UPDATE，旧版触发器一更新就报 malformed；
        # 更新应写成 delete + insert。
        conn.executescript("""
        create virtual table if not exists hit_fts using fts5(
            text, why, content='hit', content_rowid='rowid', tokenize='unicode61');
        create virtual table if not exists cand_fts using fts5(
            text, why, content='cand', content_rowid='rowid', tokenize='unicode61');
        create trigger if not exists hit_fts_ai after insert on hit begin
            insert into hit_fts(rowid,text,why) values(new.rowid,new.text,new.why);
        end;
        create trigger if not exists hit_fts_ad after delete on hit begin
            insert into hit_fts(hit_fts,rowid,text,why) values('delete',old.rowid,old.text,old.why);
        end;
        create trigger if not exists hit_fts_au after update on hit begin
            insert into hit_fts(hit_fts,rowid,text,why) values('delete',old.rowid,old.text,old.why);
            insert into hit_fts(rowid,text,why) values(new.rowid,new.text,new.why);
        end;
        create trigger if not exists cand_fts_ai after insert on cand begin
            insert into cand_fts(rowid,text,why) values(new.rowid,new.text,new.why);
        end;
        create trigger if not exists cand_fts_ad after delete on cand begin
            insert into cand_fts(cand_fts,rowid,text,why) values('delete',old.rowid,old.text,old.why);
        end;
        create trigger if not exists cand_fts_au after update on cand begin
            insert into cand_fts(cand_fts,rowid,text,why) values('delete',old.rowid,old.text,old.why);
            insert into cand_fts(rowid,text,why) values(new.rowid,new.text,new.why);
        end;
        """)
        if not had_fts or fts_broken:
            conn.execute("insert into hit_fts(hit_fts) values('rebuild')")
            conn.execute("insert into cand_fts(cand_fts) values('rebuild')")
    except sqlite3.OperationalError:
        # FTS5 不可用时保留普通 LIKE 搜索，主功能不受影响。
        pass
    _ensure_hit_notify(conn)
    conn.commit()


def _fts_broken_update_triggers(conn):
    rows = conn.execute(
        "select name, coalesce(sql,'') from sqlite_master where type='trigger' "
        "and name in ('hit_fts_au','cand_fts_au')").fetchall()
    for _name, sql in rows:
        low = " ".join(str(sql).lower().split())
        if "update hit_fts set" in low or "update cand_fts set" in low:
            return True
    return False


def _ensure_hit_notify(conn):
    had = conn.execute(
        "select 1 from sqlite_master where type='table' and name='hit_notify'").fetchone()
    conn.execute("""create table if not exists hit_notify(
        seq integer primary key autoincrement,
        hit_rowid integer not null unique,
        created integer not null default 0)""")
    if not conn.execute(
            "select 1 from sqlite_master where type='table' and name='hit'").fetchone():
        return
    conn.execute("""create trigger if not exists hit_notify_ai after insert on hit begin
        insert or ignore into hit_notify(hit_rowid, created) values(new.rowid, new.ts);
    end""")
    if not had:
        conn.execute("insert or ignore into hit_notify(hit_rowid, created) "
                     "select rowid, coalesce(ts, 0) from hit order by rowid")


def attach_state(conn, rows):
    if not rows:
        return rows
    ids = [int(r["rowid"]) for r in rows]
    marks = ",".join("?" for _ in ids)
    states = {r["rowid"]: r for r in conn.execute(
        f"select * from user_msg_state where rowid in ({marks})", ids).fetchall()}
    for row in rows:
        state = states.get(int(row["rowid"]))
        row.update({
            "is_read": int(state["is_read"]) if state else 0,
            "manual_unread": int(state["manual_unread"]) if state else 0,
            "starred": int(state["starred"]) if state else 0,
            "tags": state["tags"] if state else "",
            "note": state["note"] if state else "",
            "feedback": int(state["feedback"]) if state else 0,
            "feedback_reason": state["feedback_reason"] if state else "",
            "rowid": str(row["rowid"]),
        })
    return rows


def update_state(conn, rowid, payload):
    rowid = int(rowid)
    if not conn.execute("select 1 from msg where rowid=?", (rowid,)).fetchone():
        raise ValueError("消息不存在")
    clean = {}
    for key, value in payload.items():
        if key not in STATE_FIELDS:
            continue
        if key in ("is_read", "starred"):
            clean[key] = 1 if bool(value) else 0
        elif key == "feedback":
            try:
                clean[key] = max(-1, min(1, int(value)))
            except (TypeError, ValueError):
                clean[key] = 0
        else:
            clean[key] = str(value or "")[:4000]
    if not clean:
        raise ValueError("没有可更新的字段")
    if "is_read" in clean:
        clean["manual_unread"] = 0 if clean["is_read"] else 1
    cols = list(clean)
    now = int(time.time())
    conn.execute(f"""insert into user_msg_state(rowid,{','.join(cols)},updated)
        values(?,{','.join('?' for _ in cols)},?)
        on conflict(rowid) do update set
        {','.join(f'{c}=excluded.{c}' for c in cols)},updated=excluded.updated""",
        [rowid] + [clean[c] for c in cols] + [now])
    conn.commit()
    row = conn.execute("select * from user_msg_state where rowid=?", (rowid,)).fetchone()
    out = dict(row)
    out["rowid"] = str(out["rowid"])
    return out


def _split_tags(value):
    if isinstance(value, (list, tuple)):
        parts = [str(x) for x in value]
    else:
        parts = re.split(r"[,，;；\n]+", str(value or ""))
    return [p.strip()[:40] for p in parts if p.strip()]


def batch_update_state(conn, rowids, payload):
    """批量改收藏/已读/标签/反馈；单次最多 500 条，返回逐条新状态。"""
    ids = []
    for value in rowids or []:
        try:
            rowid = int(value)
        except (TypeError, ValueError):
            continue
        if rowid > 0 and rowid not in ids:
            ids.append(rowid)
    if not ids:
        raise ValueError("没有选中消息")
    if len(ids) > 500:
        raise ValueError("一次最多批量处理 500 条")
    if not isinstance(payload, dict):
        raise ValueError("参数必须是对象")
    clean = {}
    for key, value in payload.items():
        if key not in STATE_FIELDS:
            continue
        if key in ("is_read", "starred"):
            clean[key] = 1 if bool(value) else 0
        elif key == "feedback":
            try:
                clean[key] = max(-1, min(1, int(value)))
            except (TypeError, ValueError):
                clean[key] = 0
        else:
            clean[key] = str(value or "")[:4000]
    tags_add = _split_tags(payload.get("tags_add"))
    tags_remove = _split_tags(payload.get("tags_remove"))
    if not clean and not tags_add and not tags_remove:
        raise ValueError("没有可更新的字段")
    has_msg = bool(conn.execute(
        "select 1 from sqlite_master where type='table' and name='msg'").fetchone())
    now = int(time.time())
    states = []
    for rowid in ids:
        if has_msg and not conn.execute("select 1 from msg where rowid=?", (rowid,)).fetchone():
            continue
        row = conn.execute("select * from user_msg_state where rowid=?", (rowid,)).fetchone()
        changes = dict(clean)
        if tags_add or tags_remove:
            current = _split_tags(row["tags"] if row else "")
            merged = current[:]
            for tag in tags_add:
                if tag not in merged:
                    merged.append(tag)
            if tags_remove:
                merged = [tag for tag in merged if tag not in tags_remove]
            changes["tags"] = ",".join(merged)[:4000]
        if "is_read" in changes:
            changes["manual_unread"] = 0 if changes["is_read"] else 1
        if not changes:
            continue
        cols = list(changes)
        conn.execute(f"""insert into user_msg_state(rowid,{','.join(cols)},updated)
            values(?,{','.join('?' for _ in cols)},?)
            on conflict(rowid) do update set
            {','.join(f'{c}=excluded.{c}' for c in cols)},updated=excluded.updated""",
            [rowid] + [changes[c] for c in cols] + [now])
        state = dict(conn.execute(
            "select * from user_msg_state where rowid=?", (rowid,)).fetchone())
        state["rowid"] = str(state["rowid"])
        states.append(state)
    conn.commit()
    return states


def mark_read(conn, rowids):
    ids = []
    for value in rowids:
        try:
            rowid = int(value)
        except (TypeError, ValueError):
            continue
        if rowid > 0 and rowid not in ids:
            ids.append(rowid)
    if not ids:
        return []
    marks = ",".join("?" for _ in ids)
    pending = [r[0] for r in conn.execute(
        f"""select h.rowid from hit h
            left join user_msg_state s on s.rowid=h.rowid
            where h.rowid in ({marks}) and coalesce(s.is_read,0)=0
              and coalesce(s.manual_unread,0)=0""", ids)]
    if not pending:
        return []
    now = int(time.time())
    conn.executemany("""insert into user_msg_state(rowid,is_read,manual_unread,updated)
        values(?,1,0,?) on conflict(rowid) do update set
        is_read=1,updated=excluded.updated
        where user_msg_state.manual_unread=0""", [(rowid, now) for rowid in pending])
    conn.commit()
    marks = ",".join("?" for _ in pending)
    return [r[0] for r in conn.execute(
        f"""select h.rowid from hit h join user_msg_state s on s.rowid=h.rowid
            where h.rowid in ({marks}) and s.is_read=1 and s.manual_unread=0""", pending)]


def unread_stats(conn):
    rows = conn.execute("""select h.code,count(*) n from hit h
        left join user_msg_state s on s.rowid=h.rowid
        where coalesce(s.is_read,0)=0 group by h.code""").fetchall()
    by_code = {int(r["code"]): int(r["n"]) for r in rows}
    return {"unread": sum(by_code.values()), "by_code": by_code}


def feedback_stats(conn):
    rows = conn.execute("""select coalesce(feedback,0) feedback, count(*) n
        from user_msg_state group by coalesce(feedback,0)""").fetchall()
    counts = {int(r["feedback"]): int(r["n"]) for r in rows}
    starred = conn.execute("select count(*) from user_msg_state where starred=1").fetchone()[0]
    unread = conn.execute("""select count(*) from hit h
        left join user_msg_state s on s.rowid=h.rowid where coalesce(s.is_read,0)=0""").fetchone()[0]
    return {"useful": counts.get(1, 0), "noise": counts.get(-1, 0),
            "unrated": counts.get(0, 0), "starred": int(starred), "unread": int(unread)}


def fts_query(text):
    text = str(text or "").strip()
    if not text:
        return ""
    return '"' + text.replace('"', '""') + '"'
