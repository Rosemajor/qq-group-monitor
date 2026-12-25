"""精品导出、日报摘要、相似消息聚类与运行诊断。"""

import csv
import difflib
import io
import json
import os
import re
import sqlite3
import time
import urllib.request
from collections import defaultdict

import media_cache
import user_features


def _grams(text):
    text = re.sub(r"\s+", "", (text or "").lower())
    return {text[i:i + 3] for i in range(max(0, len(text) - 2))}


def similar_messages(conn, days=7, threshold=0.72, limit=20):
    since = 0 if days == 9999 else time.time() - days * 86400
    rows = [dict(r) for r in conn.execute(
        """select rowid,code,name,ts,who,text,score,why from hit
           where ts>=? and length(text)>=12 order by ts desc limit 1500""", (since,))]
    grams = {str(r["rowid"]): _grams(r["text"]) for r in rows}
    inverted = defaultdict(set)
    for rid, values in grams.items():
        for value in values:
            inverted[value].add(rid)
    pairs = set()
    for ids in inverted.values():
        if len(ids) > 120:
            continue
        ids = sorted(ids)
        for i, left in enumerate(ids):
            for right in ids[i + 1:]:
                pairs.add((left, right))
    by_id = {str(r["rowid"]): r for r in rows}
    parent = {rid: rid for rid in by_id}

    def root(rid):
        while parent[rid] != rid:
            parent[rid] = parent[parent[rid]]
            rid = parent[rid]
        return rid

    for left, right in pairs:
        a, b = grams[left], grams[right]
        union = len(a | b)
        score = len(a & b) / max(1, union)
        if score < threshold:
            continue
        # 字符 3-gram 只做候选召回，最终用序列相似度抑制误聚类。
        ratio = difflib.SequenceMatcher(None, by_id[left]["text"][:500],
                                        by_id[right]["text"][:500]).ratio()
        if ratio >= threshold:
            ra, rb = root(left), root(right)
            if ra != rb:
                parent[rb] = ra
    groups = defaultdict(list)
    for row in rows:
        groups[root(str(row["rowid"]))].append(row)
    clusters = [g for g in groups.values() if len(g) >= 2]
    clusters.sort(key=lambda g: (-len(g), -max(r["score"] for r in g)))
    out = []
    for group in clusters[:limit]:
        group.sort(key=lambda r: -r["score"])
        out.append({"count": len(group), "messages": [{**r, "rowid": str(r["rowid"])} for r in group[:8]]})
    return {"clusters": out, "scanned": len(rows), "threshold": threshold}


def topic_keywords(topic):
    raw = (topic or {}).get("keywords") or []
    if isinstance(raw, str):
        raw = re.split(r"[,，;；\n]+", raw)
    if not isinstance(raw, list):
        return []
    return [str(x).strip() for x in raw if str(x).strip()][:10]


def _hit_filter(hours, groups=None, keywords=None, min_score=0):
    since = 0 if hours == 9999 else time.time() - hours * 3600
    where = ["ts>=?", "score>=?"]
    args = [since, max(0, int(min_score or 0))]
    group_list = []
    for g in groups or []:
        try:
            group_list.append(int(g))
        except (TypeError, ValueError):
            continue
    if group_list:
        where.append(f"code in ({','.join('?' for _ in group_list)})")
        args += group_list
    kw_list = topic_keywords({"keywords": keywords})
    if kw_list:
        parts = []
        for kw in kw_list:
            parts.append("(text LIKE ? OR why LIKE ? OR coalesce(name,'') LIKE ?)")
            args += [f"%{kw}%", f"%{kw}%", f"%{kw}%"]
        where.append("(" + " OR ".join(parts) + ")")
    return " and ".join(where), args, group_list


def digest_markdown(conn, hours=24, groups=None, keywords=None, min_score=0, title=None):
    clause, args, group_list = _hit_filter(hours, groups, keywords, min_score)
    total = conn.execute(f"select count(*) from hit where {clause}", args).fetchone()[0]
    stats = [dict(r) for r in conn.execute(
        f"""select coalesce(name, cast(code as text)) gname, count(*) n, max(score) mx
            from hit where {clause} group by code, name order by n desc, mx desc""", args)]
    rows = [dict(r) for r in conn.execute(
        f"""select rowid,code,name,ts,who,text,score,why,sig from hit
            where {clause} order by score desc,ts desc limit 200""", args)]
    heading = f"# {str(title).strip()}" if str(title or "").strip() else f"# QQ 群精品消息日报（近 {hours} 小时）"
    lines = [heading, "",
             f"生成时间：{time.strftime('%Y-%m-%d %H:%M', time.localtime())}", ""]
    extra = []
    if int(min_score or 0) > 0:
        extra.append(f"最低分 {int(min_score)}")
    if group_list:
        extra.append(f"限定 {len(group_list)} 个群")
    kws = topic_keywords({"keywords": keywords})
    if kws:
        extra.append("关键词 " + " / ".join(kws))
    if extra:
        lines += ["筛选条件：" + "；".join(extra), ""]
    shown = min(len(rows), 10)
    lines += [f"共 {total} 条精品，涉及 {len(stats)} 个群；下方按分数展示前 {shown} 条。", "",
              "## 按群汇总", ""]
    for st in stats:
        lines.append(f"- {st['gname']}：{st['n']} 条，最高 {st['mx']} 分")
    lines += ["", "## 最值得看的消息", ""]
    for i, row in enumerate(rows[:10], 1):
        stamp = time.strftime("%m-%d %H:%M", time.localtime(row["ts"]))
        lines += [f"### {i}. {row['name']} · {row['who']} · {row['score']} 分", "",
                  f"{stamp}｜{row['why'] or '模型未给出理由'}", "", (row["text"] or "")[:1500], ""]
    if not rows:
        lines.append("这段时间没有达到阈值的精品消息。")
    return "\n".join(lines), rows


def write_daily_digest(conn, cfg, folder, date_stamp=None, now=None):
    now = time.time() if now is None else now
    stamp = date_stamp or time.strftime("%Y%m%d", time.localtime(now))
    os.makedirs(folder, exist_ok=True)
    written = []
    text, _rows = digest_markdown(conn, 24)
    path = os.path.join(folder, f"digest-{stamp}.md")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    written.append(path)
    for idx, topic in enumerate(cfg.get("topics") or []):
        if not isinstance(topic, dict):
            continue
        name = str(topic.get("name") or "").strip()
        if not name:
            continue
        try:
            mins = max(0, min(100, int(topic.get("min_score") or 0)))
        except (TypeError, ValueError):
            mins = 0
        ttext, _trows = digest_markdown(
            conn, 24, groups=topic.get("groups") or [], keywords=topic_keywords(topic),
            min_score=mins, title=f"专题日报 · {name}")
        slug = re.sub(r'[\\/:*?"<>|\s]+', "_", name).strip("_")[:30] or f"topic{idx + 1}"
        tpath = os.path.join(folder, f"topic-{slug}-{stamp}.md")
        with open(tpath, "w", encoding="utf-8") as handle:
            handle.write(ttext)
        written.append(tpath)
    try:
        files = sorted(f for f in os.listdir(folder) if f.endswith(".md"))
        for name in files[:-120]:
            try:
                os.remove(os.path.join(folder, name))
            except OSError:
                pass
    except OSError:
        pass
    return written


def export_rows(conn, days=7, min_score=0, group=0, fmt="csv", rowids=None):
    ids = []
    for value in rowids or []:
        try:
            rid = int(value)
        except (TypeError, ValueError):
            continue
        if rid > 0 and rid not in ids:
            ids.append(rid)
    if ids:
        where = [f"h.rowid in ({','.join('?' for _ in ids)})"]
        args = ids
    else:
        since = 0 if days == 9999 else time.time() - days * 86400
        where, args = ["h.ts>=?", "h.score>=?"], [since, min_score]
        if group:
            where.append("h.code=?")
            args.append(group)
    rows = [dict(r) for r in conn.execute(
        f"""select h.rowid,h.code,h.name,h.ts,h.who,h.text,h.score,h.why,h.sig,
                   coalesce(s.starred,0) starred,coalesce(s.is_read,0) is_read,
                   coalesce(s.tags,'') tags,coalesce(s.note,'') note,coalesce(s.feedback,0) feedback
            from hit h left join user_msg_state s on s.rowid=h.rowid
            where {' and '.join(where)} order by h.ts desc limit 20000""", args)]
    for row in rows:
        row["rowid"] = str(row["rowid"])
        row["time"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(row["ts"]))
    if fmt not in ("csv", "json", "md"):
        raise ValueError("导出格式只支持 csv/json/md")
    if fmt == "json":
        return json.dumps(rows, ensure_ascii=False, indent=2), "application/json; charset=utf-8", "json"
    if fmt == "md":
        lines = ["# QQ 精品消息导出", "", f"共 {len(rows)} 条", ""]
        for row in rows:
            lines += [f"## {row['time']} · {row['name']} · {row['who']} · {row['score']} 分", "",
                      row["text"] or "", "", f"> {row['why'] or ''}", ""]
            if row["note"]:
                lines += [f"备注：{row['note']}", ""]
        return "\n".join(lines), "text/markdown; charset=utf-8", "md"
    buf = io.StringIO()
    fields = ["rowid", "time", "code", "name", "who", "score", "text", "why", "sig",
              "starred", "is_read", "tags", "note", "feedback"]
    writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    # 防止聊天内容在 Excel 中被当成公式执行；数值字段保持原样。
    safe_rows = []
    for row in rows:
        safe = dict(row)
        for key in fields:
            value = safe.get(key)
            if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
                safe[key] = "'" + value
        safe_rows.append(safe)
    writer.writerows(safe_rows)
    return buf.getvalue(), "text/csv; charset=utf-8", "csv"


def backup_state(conn):
    """只备份用户整理结果与配置，不复制数 GB 的 QQ 明文消息库。"""
    states = [dict(r) for r in conn.execute("select * from user_msg_state order by rowid")]
    voices = [dict(r) for r in conn.execute(
        """select rowid,md5,duration,status,text,error,updated from msg_voice
           where status='done' order by updated""")]
    for row in states:
        row["rowid"] = str(row["rowid"])
    for row in voices:
        row["rowid"] = str(row["rowid"])
    return {"version": 1, "exported": int(time.time()), "message_state": states,
            "voice_transcripts": voices}


def build_backup(conn, cfg=None, providers=None, active_provider=None):
    data = backup_state(conn)
    data["version"] = 2
    if cfg is not None:
        data["config"] = cfg
    if providers is not None:
        data["providers"] = providers
    if active_provider is not None:
        data["active_provider"] = active_provider
    return data


STATE_COMPARE_FIELDS = ("is_read", "manual_unread", "starred", "tags", "note",
                        "feedback", "feedback_reason")


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _clean_state_row(raw):
    if not isinstance(raw, dict):
        return None
    rowid = _int_or_none(raw.get("rowid"))
    if not rowid or rowid <= 0:
        return None
    clean = {"rowid": rowid}
    for key in ("is_read", "manual_unread", "starred"):
        clean[key] = 1 if bool(_int_or_none(raw.get(key)) or 0) else 0
    clean["feedback"] = max(-1, min(1, _int_or_none(raw.get("feedback")) or 0))
    for key in ("tags", "note", "feedback_reason"):
        clean[key] = str(raw.get(key) or "")[:4000]
    clean["updated"] = int(_int_or_none(raw.get("updated")) or 0)
    return clean


def _clean_voice_row(raw):
    if not isinstance(raw, dict):
        return None
    rowid = _int_or_none(raw.get("rowid"))
    if not rowid or rowid <= 0:
        return None
    status = str(raw.get("status") or "done")[:20]
    return {"rowid": rowid,
            "md5": str(raw.get("md5") or "")[:64],
            "duration": int(_int_or_none(raw.get("duration")) or 0),
            "status": status,
            "text": str(raw.get("text") or "")[:20000],
            "error": str(raw.get("error") or "")[:1000],
            "updated": int(_int_or_none(raw.get("updated")) or 0)}


def _table_names(conn):
    return {r[0] for r in conn.execute("select name from sqlite_master where type='table'")}


def preview_restore(conn, data):
    if not isinstance(data, dict):
        raise ValueError("备份文件内容不是对象")
    if not isinstance(data.get("message_state", []), list) or not isinstance(
            data.get("voice_transcripts", []), list):
        raise ValueError("备份文件缺少 message_state / voice_transcripts 列表")
    tables = _table_names(conn)
    states = [s for s in (_clean_state_row(r) for r in data.get("message_state") or []) if s]
    voices = [v for v in (_clean_voice_row(r) for r in data.get("voice_transcripts") or []) if v]
    current_state = {}
    if "user_msg_state" in tables:
        ids = [s["rowid"] for s in states]
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            marks = ",".join("?" for _ in chunk)
            for r in conn.execute(f"select * from user_msg_state where rowid in ({marks})", chunk):
                current_state[int(r["rowid"])] = dict(r)
    state_counts = {"total": len(states), "new": 0, "changed": 0, "same": 0}
    for s in states:
        old = current_state.get(s["rowid"])
        if not old:
            state_counts["new"] += 1
            continue
        diff = any(str(old.get(k) if old.get(k) is not None else "") != str(s[k])
                   for k in STATE_COMPARE_FIELDS)
        state_counts["changed" if diff else "same"] += 1
    current_voice = {}
    if "msg_voice" in tables:
        ids = [v["rowid"] for v in voices]
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            marks = ",".join("?" for _ in chunk)
            for r in conn.execute(
                    f"select rowid,md5,status,text from msg_voice where rowid in ({marks})", chunk):
                current_voice[int(r["rowid"])] = dict(r)
    voice_counts = {"total": len(voices), "new": 0, "changed": 0, "same": 0}
    for v in voices:
        old = current_voice.get(v["rowid"])
        if not old:
            voice_counts["new"] += 1
            continue
        diff = any(str(old.get(k) or "") != str(v[k] or "") for k in ("md5", "status", "text"))
        voice_counts["changed" if diff else "same"] += 1
    orphan = 0
    if "msg" in tables and states:
        found = set()
        ids = [s["rowid"] for s in states]
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            marks = ",".join("?" for _ in chunk)
            for r in conn.execute(f"select rowid from msg where rowid in ({marks})", chunk):
                found.add(int(r[0]))
        orphan = sum(1 for s in states if s["rowid"] not in found)
    cfg = data.get("config")
    return {"version": data.get("version"), "exported": _int_or_none(data.get("exported")) or 0,
            "state": state_counts, "voice": voice_counts, "orphan": orphan,
            "config": {"present": isinstance(cfg, dict),
                       "keys": len(cfg) if isinstance(cfg, dict) else 0}}


def restore_state(conn, data, mode="overwrite"):
    if mode not in ("overwrite", "missing"):
        raise ValueError("恢复模式只支持 overwrite / missing")
    if not isinstance(data, dict):
        raise ValueError("备份文件内容不是对象")
    tables = _table_names(conn)
    if "user_msg_state" not in tables:
        conn.execute("""create table if not exists user_msg_state(
            rowid integer primary key, is_read integer not null default 0,
            manual_unread integer not null default 0, starred integer not null default 0,
            tags text not null default '', note text not null default '',
            feedback integer not null default 0, feedback_reason text not null default '',
            updated integer not null default 0)""")
    state_cols = {r[1] for r in conn.execute("pragma table_info(user_msg_state)")}
    if "manual_unread" not in state_cols:
        conn.execute("alter table user_msg_state add column manual_unread integer not null default 0")
    if "msg_voice" not in tables:
        conn.execute("""create table if not exists msg_voice(
            rowid integer primary key, md5 text, path text, sha256 text,
            duration integer default 0, status text not null default 'pending',
            text text not null default '', error text not null default '',
            updated integer not null default 0)""")
    states = [s for s in (_clean_state_row(r) for r in data.get("message_state") or []) if s]
    voices = [v for v in (_clean_voice_row(r) for r in data.get("voice_transcripts") or []) if v]
    existing_state = {int(r[0]) for r in conn.execute("select rowid from user_msg_state")}
    msg_ids = None
    if "msg" in tables:
        msg_ids = set()
        wanted = sorted({s["rowid"] for s in states})
        for start in range(0, len(wanted), 400):
            chunk = wanted[start:start + 400]
            marks = ",".join("?" * len(chunk))
            msg_ids.update(int(r[0]) for r in conn.execute(
                f"select rowid from msg where rowid in ({marks})", chunk))
    now = int(time.time())
    stats = {"state": 0, "state_skipped": 0, "voice": 0, "voice_skipped": 0}
    for s in states:
        if msg_ids is not None and s["rowid"] not in msg_ids:
            stats["state_skipped"] += 1
            continue
        if mode == "missing" and s["rowid"] in existing_state:
            stats["state_skipped"] += 1
            continue
        updated = s["updated"] or now
        conn.execute(
            """insert into user_msg_state
                   (rowid,is_read,manual_unread,starred,tags,note,feedback,feedback_reason,updated)
               values(?,?,?,?,?,?,?,?,?)
               on conflict(rowid) do update set
                 is_read=excluded.is_read, manual_unread=excluded.manual_unread,
                 starred=excluded.starred, tags=excluded.tags, note=excluded.note,
                 feedback=excluded.feedback, feedback_reason=excluded.feedback_reason,
                 updated=excluded.updated""",
            (s["rowid"], s["is_read"], s["manual_unread"], s["starred"], s["tags"],
             s["note"], s["feedback"], s["feedback_reason"], updated))
        stats["state"] += 1
        existing_state.add(s["rowid"])
    existing_voice = {int(r[0]) for r in conn.execute("select rowid from msg_voice")}
    for v in voices:
        if mode == "missing" and v["rowid"] in existing_voice:
            stats["voice_skipped"] += 1
            continue
        conn.execute(
            """insert into msg_voice(rowid,md5,duration,status,text,error,updated)
               values(?,?,?,?,?,?,?)
               on conflict(rowid) do update set
                 md5=excluded.md5, duration=excluded.duration, status=excluded.status,
                 text=excluded.text, error=excluded.error, updated=excluded.updated""",
            (v["rowid"], v["md5"], v["duration"], v["status"], v["text"], v["error"],
             v["updated"] or now))
        stats["voice"] += 1
        existing_voice.add(v["rowid"])
    conn.commit()
    return stats


def health(conn, cfg):
    checks = []
    def add(name, ok, detail, hint=""):
        checks.append({"name": name, "ok": bool(ok), "detail": str(detail), "hint": hint})

    try:
        db_path = conn.execute("pragma database_list").fetchone()[2]
        add("工作数据库", True, f"{db_path}（{os.path.getsize(db_path) / 2**20:.0f} MB）")
        tables = {r[0] for r in conn.execute("select name from sqlite_master where type='table'")}
        add("消息结构", {"msg", "grp", "person", "cand", "hit"}.issubset(tables),
            "核心表齐全" if {"msg", "grp", "person", "cand", "hit"}.issubset(tables) else "核心表缺失")
        add("全文索引", "hit_fts" in tables and "cand_fts" in tables,
            "hit/cand FTS 已建立" if "hit_fts" in tables else "FTS 不可用，产品搜索仍走 LIKE")
        add("用户状态表", "user_msg_state" in tables, "收藏/已读/反馈结构已就绪")
        try:
            import ocr_search
            ocr = ocr_search.stats(conn)
            add("图片文字索引", ocr["failed"] == 0,
                f"已识别 {ocr['done']} / {ocr['total']} 张"
                + (f"，失败 {ocr['failed']} 张" if ocr["failed"] else ""),
                "图片墙里点「识别新图文字」可按需补齐")
        except Exception:
            pass
        pending = conn.execute("select count(*) from cand where judged=0").fetchone()[0]
        add("待打分队列", pending < cfg.get("max_batches", 40) * cfg.get("batch", 20) * 3,
            f"{pending} 条待打分", "持续增长时调大 max_batches 或检查模型服务")
    except sqlite3.Error as exc:
        add("工作数据库", False, exc, "检查 work/qqchat.sqlite 是否被占用或损坏")
    status = {}
    try:
        import panel
        status = panel.q_status()
        add("监控进程", status.get("running"),
            f"最后轮询 {status.get('last_poll')}，落后 {status.get('lag')} 秒",
            "监控未运行时启动 run_monitor.bat")
        add("模型密钥", status.get("key_present"), "已读取（不显示内容）" if status.get("key_present") else "未读取",
            "密钥缺失时重新运行 scan_key.py / try_key.py")
    except Exception as exc:
        add("监控状态", False, exc)
    model_ok = False
    model_detail = "未探测"
    try:
        import panel
        prov = panel.active_provider()
        if str(prov.get("base") or "").startswith(("http://127.0.0.1", "http://192.168.", "http://10.")):
            req = urllib.request.Request(prov["base"].rstrip("/") + "/models",
                                         headers={"Authorization": "Bearer " + (prov.get("key") or "")})
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=4) as resp:
                data = json.load(resp)
            ids = {str(x.get("id")) for x in data.get("data") or [] if isinstance(x, dict)}
            model_ok = not ids or prov.get("model") in ids
            model_detail = f"{prov.get('base')} / {prov.get('model')}"
        else:
            model_detail = "外部供应商已跳过自动探测"
            model_ok = True
    except Exception as exc:
        model_detail = f"{type(exc).__name__}: {exc}"
    add("打分模型", model_ok, model_detail, "本地模型不可用时检查设置-AI接入里的打分模型地址")
    cache = media_cache.stats()
    add("缩略图缓存", cache["bytes"] <= cache["limit_bytes"],
        f"{cache['files']} 张 / {cache['bytes'] / 2**20:.1f} MB，上限 {cache['limit_bytes'] / 2**20:.0f} MB")
    import voice_asr
    voice_dir = os.path.join(voice_asr.MODEL_DIR, "faster-whisper-" + voice_asr.MODEL)
    add("语音模型", os.path.isfile(os.path.join(voice_dir, "model.bin")), voice_dir,
        "缺少模型时转写会自报错，不会联网下载")
    return {"checks": checks, "ok": all(c["ok"] for c in checks),
            "checked": int(time.time()), "monitor": status}
