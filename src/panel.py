"""QQ 消息台本地路由：静态页 + 只读数据接口 + 配置读写。

界面完全复用 CipherTalk 的语言：ct-kit.css 是从宿主 pluginUiKit.ts 原样抽出的 .ct-* 组件库，
app.css 的令牌值取自 HeroUI 默认主题与宿主 main.css。

这里不监听任何端口：桌面壳 src/desktop.py 把 WebEngine 的 qqmon:// 请求在进程内交给
local_request() 处理。
"""

import io
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.request
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
WEB = os.path.join(HERE, "webui")
WORK = os.path.join(os.path.dirname(HERE), "work")
DB = os.path.join(WORK, "qqchat.sqlite")
CFG = os.path.join(WORK, "config.json")
STATUS = os.path.join(WORK, "monitor_status.json")
FUNNEL_TOTALS_FILE = os.path.join(WORK, "funnel_totals.json")
ACCESS_LOG = os.path.join(WORK, "panel_access.log")
FUNNEL_TOTALS_TTL = 6 * 3600
FUNNEL_TOTALS_STALE = 24 * 3600
DAYS = {"1": 1, "3": 3, "7": 7, "30": 30, "9999": 9999}

import comfy  # noqa: E402
import media_cache  # noqa: E402
import model  # noqa: E402
import msg_media  # noqa: E402
import ocr_search  # noqa: E402
import qq_paths  # noqa: E402
import report_features  # noqa: E402
import rules  # noqa: E402
import snapshot  # noqa: E402
import user_features  # noqa: E402
import voice_asr  # noqa: E402


def voice_status(vid):
    return voice_asr.status(vid)


def voice_stats():
    return voice_asr.stats()


def voice_transcribe(vid):
    return voice_asr.transcribe(vid, force=True)


def voice_audio_path(vid):
    return voice_asr.playback_path(vid)


def voice_attach_rows(conn, rows):
    voice_asr.attach_rows(conn, rows)


def ro_db():
    if not os.path.exists(DB):
        raise RuntimeError("还没有明文库：先双击 export_history.bat 做首次导出（步骤见 docs/快速开始.md）")
    conn = sqlite3.connect(f"file:{DB.replace(chr(92), '/')}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def own_uin():
    return int(load_cfg().get("own_uin") or 0)


def load_cfg():
    """读绝对路径的配置，不依赖启动时的工作目录。"""
    return rules.load()


def atomic_json(path, payload):
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def esc(text):
    return str(text or "")


def as_rows(cur):
    uin = own_uin()
    out = []
    for r in cur:
        d = dict(r)
        if "rowid" in d:
            d["rowid"] = str(d["rowid"])
        d["ts"] = int(d.get("ts") or 0)
        d["mine"] = bool(uin and d.get("uin") == uin)
        d.setdefault("gname", d.get("name"))
        out.append(d)
    return out


def since_of(days):
    value = DAYS.get(str(days), 7)
    return 0 if value == 9999 else time.time() - value * 86400


def _int_param(qs, key, default=0):
    try:
        return int((qs.get(key) or [default])[0])
    except (TypeError, ValueError):
        return default


def q_hits(qs):
    db = ro_db()
    try:
        group = max(0, _int_param(qs, "group"))
        min_score = max(0, min(100, _int_param(qs, "min")))
        kw = qs.get("q", [""])[0].strip()
        offset = max(0, _int_param(qs, "offset"))
        where, args = ["h.ts >= ?", "h.score >= ?"], [since_of(qs.get("days", ["7"])[0]), min_score]
        if group:
            where.append("h.code = ?")
            args.append(group)
        if kw:
            # 当前 SQLite 的 unicode61 把中文按整句切词，无法可靠做任意子串搜索；
            # 精品/候选只有数千行，LIKE 反而快且符合“搜正文/理由/图片文字”的预期。
            if ocr_search.table_exists(db):
                where.append("(h.text LIKE ? OR h.why LIKE ? OR EXISTS ("
                             "SELECT 1 FROM msg_media mm JOIN media_ocr mo ON mo.hash = mm.hash "
                             "WHERE mm.rowid = h.rowid AND mo.status = 'ok' AND mo.text LIKE ?))")
                args += [f"%{kw}%", f"%{kw}%", f"%{kw}%"]
            else:
                where.append("(h.text LIKE ? OR h.why LIKE ?)")
                args += [f"%{kw}%", f"%{kw}%"]
        if qs.get("starred", ["0"])[0] == "1":
            where.append("coalesce(us.starred,0)=1")
        if qs.get("unread", ["0"])[0] == "1":
            where.append("coalesce(us.is_read,0)=0")
        tag = qs.get("tag", [""])[0].strip()
        if tag:
            where.append("us.tags LIKE ?")
            args.append(f"%{tag}%")
        feedback = qs.get("feedback", [""])[0]
        if feedback in ("1", "-1"):
            where.append("coalesce(us.feedback,0)=?")
            args.append(int(feedback))
        who = qs.get("who", [""])[0].strip()
        if who:
            where.append("coalesce(h.who,'') LIKE ?")
            args.append(f"%{who}%")
        note = qs.get("note", [""])[0].strip()
        if note:
            where.append("coalesce(us.note,'') LIKE ?")
            args.append(f"%{note}%")
        date_from = qs.get("date_from", [""])[0].strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_from):
            try:
                start = time.mktime(time.strptime(date_from, "%Y-%m-%d"))
            except ValueError:
                start = None
            if start is not None:
                where.append("h.ts >= ?")
                args.append(start)
        date_to = qs.get("date_to", [""])[0].strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_to):
            try:
                end = time.mktime(time.strptime(date_to, "%Y-%m-%d")) + 86400
            except ValueError:
                end = None
            if end is not None:
                where.append("h.ts < ?")
                args.append(end)
        before_ts = _int_param(qs, "before_ts", 0)
        before_rowid = _int_param(qs, "before_rowid", 0)
        if before_ts > 0:
            if before_rowid > 0:
                where.append("(h.ts < ? OR (h.ts = ? AND h.rowid < ?))")
                args += [before_ts, before_ts, before_rowid]
            else:
                where.append("h.ts < ?")
                args.append(before_ts)
            tail = " order by h.ts desc, h.rowid desc limit 50"
        else:
            args.append(offset)
            tail = " order by h.ts desc, h.rowid desc limit 50 offset ?"
        rows = as_rows(db.execute(
            f"""select h.rowid,h.code,h.name,h.ts,h.who,h.text,h.score,h.why,h.sig,p.uin
                from hit h
                left join cand c on c.rowid = h.rowid
                left join person p on p.uid = c.uid
                left join user_msg_state us on us.rowid = h.rowid
                where {' and '.join(where)}{tail}""", args))
        user_features.attach_state(db, rows)
        voice_attach_rows(db, rows)
        for row in rows:
            row["voice"] = ({**row["voice"], "id": str(row["voice"]["id"])}
                            if row.get("voice") else None)
        return rows
    finally:
        db.close()


def q_group_rules(qs=None):
    cfg = load_cfg()
    overrides = cfg.get("group_rules") or {}
    rows = []
    for code in cfg["groups"]:
        out = rules.group_options(cfg, code)
        rows.append({"code": code, "options": overrides.get(str(code), {}),
                     "effective": {k: out[k] for k in ("score_min", "long_len", "rich_len",
                                                       "repeat_window", "signal_words", "ad_words")}})
    return rows


def q_new_hits(qs):
    db = ro_db()
    try:
        after = max(0, _int_param(qs, "after"))
        min_score = max(0, min(100, _int_param(qs, "min", 85)))
        groups = [int(x) for x in qs.get("groups", [""])[0].split(",") if x.strip().isdigit()]
        has_notify = bool(db.execute(
            "select 1 from sqlite_master where type='table' and name='hit_notify'").fetchone())
        if (qs.get("baseline") or ["0"])[0] == "1":
            if has_notify:
                max_seq = int(db.execute(
                    "select coalesce(max(seq),0) from hit_notify").fetchone()[0])
            else:
                max_seq = int(db.execute(
                    "select coalesce(max(rowid),0) from hit").fetchone()[0])
            return [{"seq": max_seq, "baseline": True}]
        if has_notify:
            where, args = ["n.seq>?", "h.score>=?"], [after, min_score]
            if groups:
                where.append(f"h.code in ({','.join('?' for _ in groups)})")
                args += groups
            rows = [dict(r) for r in db.execute(
                f"""select n.seq, h.rowid,h.code,h.name,h.ts,h.who,h.text,h.score,h.why,h.sig
                    from hit_notify n join hit h on h.rowid=n.hit_rowid
                    where {' and '.join(where)} order by n.seq limit 20""", args).fetchall()]
            for row in rows:
                row["seq"] = int(row["seq"])
                row["rowid"] = str(row["rowid"])
        else:
            where, args = ["h.rowid>?", "h.score>=?"], [after, min_score]
            if groups:
                where.append(f"h.code in ({','.join('?' for _ in groups)})")
                args += groups
            rows = [dict(r) for r in db.execute(
                f"""select h.rowid,h.code,h.name,h.ts,h.who,h.text,h.score,h.why,h.sig
                    from hit h where {' and '.join(where)} order by h.rowid limit 20""", args).fetchall()]
            for row in rows:
                row["seq"] = int(row["rowid"])
                row["rowid"] = str(row["rowid"])
        user_features.attach_state(db, rows)
        voice_attach_rows(db, rows)
        return rows
    finally:
        db.close()


def q_feedback_stats(qs=None):
    db = ro_db()
    try:
        return user_features.feedback_stats(db)
    finally:
        db.close()


def q_report(qs):
    db = ro_db()
    try:
        kind = (qs.get("kind") or ["digest"])[0]
        if kind == "similar":
            return report_features.similar_messages(db, int((qs.get("days") or ["7"])[0]))
        if kind == "health":
            return report_features.health(db, load_cfg())
        text, rows = report_features.digest_markdown(db, int((qs.get("hours") or ["24"])[0]))
        return {"markdown": text, "count": len(rows)}
    finally:
        db.close()


def q_export(qs):
    db = ro_db()
    try:
        raw_ids = (qs.get("rowids") or [""])[0]
        ids = [x.strip() for x in raw_ids.split(",") if x.strip().isdigit()]
        body, ctype, ext = report_features.export_rows(
            db, _int_param(qs, "days", 7), _int_param(qs, "min", 0),
            _int_param(qs, "group", 0), (qs.get("fmt") or ["csv"])[0], rowids=ids or None)
        return body, ctype, ext
    finally:
        db.close()


def backup_provider(provider):
    """备份只保留供应商配置，绝不包含实际 API Key。"""
    return {k: v for k, v in provider.items() if k != "key"}


def q_backup(qs=None):
    db = ro_db()
    try:
        providers = load_providers()
        data = report_features.build_backup(
            db, cfg=load_cfg(),
            providers=[backup_provider(p) for p in providers["providers"]],
            active_provider=providers.get("active"))
        return json.dumps(data, ensure_ascii=False, indent=2), "application/json; charset=utf-8", "json"
    finally:
        db.close()


def _cand_columns(db):
    try:
        return {r[1] for r in db.execute("pragma table_info(cand)")}
    except sqlite3.Error:
        return set()


def _ensure_cand_columns(db):
    cols = _cand_columns(db)
    if "tries" not in cols:
        db.execute("alter table cand add column tries integer not null default 0")
    if "err" not in cols:
        db.execute("alter table cand add column err text not null default ''")


def q_workbench(qs=None):
    qs = qs or {}
    status = (qs.get("status") or ["failed"])[0]
    if status not in ("failed", "pending", "done"):
        status = "failed"
    judged = {"failed": -1, "pending": 0, "done": 1}[status]
    limit = max(1, min(200, _int_param(qs, "limit", 50)))
    offset = max(0, _int_param(qs, "offset", 0))
    db = ro_db()
    try:
        cols = _cand_columns(db)
        tries_sql = "coalesce(tries,0)" if "tries" in cols else "0"
        err_sql = "coalesce(err,'')" if "err" in cols else "''"
        counts = {
            "pending": db.execute("select count(*) from cand where judged=0").fetchone()[0],
            "failed": db.execute("select count(*) from cand where judged=-1").fetchone()[0],
            "done": db.execute("select count(*) from cand where judged=1").fetchone()[0],
            "hits": db.execute("select count(*) from hit").fetchone()[0],
        }
        raw_rows = [dict(r) for r in db.execute(
            f"""select rowid,code,name,ts,uid,who,text,sig,judged,
                       coalesce(score,0) score,coalesce(why,'') why,
                       {tries_sql} tries,{err_sql} err
                from cand where judged=? order by ts desc limit ? offset ?""",
            (judged, limit, offset)).fetchall()]
    finally:
        db.close()
    rows = []
    for row in raw_rows:
        row["rowid"] = str(row["rowid"])
        row["ts"] = int(row.get("ts") or 0)
        row["gname"] = row.get("name") or str(row.get("code") or "")
        rows.append(row)
    cfg = load_cfg()
    return {"counts": counts, "status": status, "rows": rows,
            "prompt": str(cfg.get("score_prompt") or ""),
            "default_prompt": model.PROMPT_HEAD,
            "model": {"base": model.BASE,
                      "name": os.environ.get("LLAMA_MODEL", "local-model")},
            "score_min": int(cfg.get("score_min") or 62)}


def score_requeue(payload):
    if not isinstance(payload, dict):
        raise ValueError("请求必须是对象")
    if not os.path.exists(DB):
        raise ValueError("还没有工作库，先完成首次导出")
    all_failed = bool(payload.get("all"))
    ids = []
    for value in payload.get("rowids") or []:
        try:
            rid = int(value)
        except (TypeError, ValueError):
            continue
        if rid > 0 and rid not in ids:
            ids.append(rid)
    if not all_failed and not ids:
        raise ValueError("需要 rowids 或 all=true")
    if len(ids) > 500:
        raise ValueError("一次最多重评 500 条")
    db = sqlite3.connect(DB, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        _ensure_cand_columns(db)
        requeued = 0
        if all_failed:
            cur = db.execute(
                "update cand set judged=0, score=null, why='', tries=0, err='' where judged=-1")
            requeued += cur.rowcount
        for rid in ids:
            row = db.execute("select judged from cand where rowid=?", (rid,)).fetchone()
            if not row:
                continue
            if int(row[0]) == 1:
                db.execute("delete from hit where rowid=?", (rid,))
            db.execute("update cand set judged=0, score=null, why='', tries=0, err='' where rowid=?",
                       (rid,))
            requeued += 1
        db.commit()
        pending = db.execute("select count(*) from cand where judged=0").fetchone()[0]
        failed = db.execute("select count(*) from cand where judged=-1").fetchone()[0]
        return {"ok": True, "requeued": requeued, "pending": int(pending), "failed": int(failed)}
    finally:
        db.close()


def score_preview(payload):
    if not isinstance(payload, dict):
        raise ValueError("请求必须是对象")
    prompt = str(payload.get("prompt") or "").strip() or None
    status = str(payload.get("status") or "done")
    if status not in ("failed", "pending", "done"):
        status = "done"
    judged = {"failed": -1, "pending": 0, "done": 1}[status]
    try:
        limit = max(1, min(10, int(payload.get("limit") or 5)))
    except (TypeError, ValueError):
        limit = 5
    ids = []
    for value in payload.get("rowids") or []:
        try:
            rid = int(value)
        except (TypeError, ValueError):
            continue
        if rid > 0 and rid not in ids:
            ids.append(rid)
    db = ro_db()
    try:
        if ids:
            marks = ",".join("?" for _ in ids[:10])
            rows = [dict(r) for r in db.execute(
                f"""select rowid,code,name,who,text,judged,coalesce(score,0) score,
                           coalesce(why,'') why from cand
                    where rowid in ({marks}) order by ts desc""", ids[:10]).fetchall()]
        else:
            rows = [dict(r) for r in db.execute(
                """select rowid,code,name,who,text,judged,coalesce(score,0) score,
                          coalesce(why,'') why from cand
                   where judged=? order by ts desc limit ?""", (judged, limit)).fetchall()]
    finally:
        db.close()
    if not rows:
        return {"ok": False, "error": "没有可预览的候选消息"}
    items = [(r["name"], r["who"], r["text"]) for r in rows]
    try:
        results, meta = model.judge(items, timeout=120, prompt=prompt)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    cfg = load_cfg()
    out = []
    for r, res in zip(rows, results):
        mins = int(rules.group_options(cfg, r["code"])["score_min"])
        missing = bool(res.get("missing"))
        new_score = None if missing else int(res.get("score") or 0)
        out.append({
            "rowid": str(r["rowid"]), "code": r["code"],
            "name": r["name"] or str(r["code"]), "who": r["who"] or "",
            "text": (r["text"] or "")[:300],
            "old_score": r["score"] if r["judged"] else None,
            "old_why": r["why"] or "",
            "new_score": new_score, "new_why": res.get("why") or "",
            "missing": missing, "score_min": mins,
            "old_hit": bool(r["judged"] == 1 and (r["score"] or 0) >= mins),
            "new_hit": bool(new_score is not None and new_score >= mins),
        })
    return {"ok": True, "items": out, "prompt_used": bool(prompt), "meta": meta}


def q_topic(qs):
    name = (qs.get("name") or [""])[0].strip()
    cfg = load_cfg()
    topic = next((t for t in (cfg.get("topics") or [])
                  if isinstance(t, dict) and t.get("name") == name), None)
    if not topic:
        raise ValueError("没有这个专题：" + (name or "(空)"))
    default_hours = max(1, int(topic.get("days") or 7)) * 24
    wanted = _int_param(qs, "hours", 0)
    hours = max(1, min(720, wanted if wanted > 0 else default_hours))
    kw = report_features.topic_keywords(topic)
    groups = []
    for value in topic.get("groups") or []:
        try:
            groups.append(int(value))
        except (TypeError, ValueError):
            pass
    try:
        mins = max(0, min(100, int(topic.get("min_score") or 0)))
    except (TypeError, ValueError):
        mins = 0
    db = ro_db()
    try:
        text, _rows = report_features.digest_markdown(
            db, hours, groups=groups, keywords=kw, min_score=mins, title=f"专题 · {name}")
        since = time.time() - hours * 3600
        where, args = ["h.ts >= ?", "h.score >= ?"], [since, mins]
        if groups:
            where.append(f"h.code in ({','.join('?' for _ in groups)})")
            args += groups
        if kw:
            kw_parts = []
            for keyword in kw:
                kw_parts.append("(h.text LIKE ? OR h.why LIKE ? OR coalesce(h.name,'') LIKE ?)")
                args += [f"%{keyword}%", f"%{keyword}%", f"%{keyword}%"]
            where.append("(" + " OR ".join(kw_parts) + ")")
        rows = as_rows(db.execute(
            f"""select h.rowid,h.code,h.name,h.ts,h.who,h.text,h.score,h.why,h.sig,p.uin
                from hit h left join cand c on c.rowid=h.rowid
                left join person p on p.uid=c.uid
                left join user_msg_state us on us.rowid=h.rowid
                where {' and '.join(where)} order by h.score desc, h.ts desc limit 100""", args))
        user_features.attach_state(db, rows)
        voice_attach_rows(db, rows)
        for row in rows:
            row["voice"] = ({**row["voice"], "id": str(row["voice"]["id"])}
                            if row.get("voice") else None)
        return {"topic": topic, "hours": hours, "markdown": text, "count": len(rows), "rows": rows}
    finally:
        db.close()


def q_ocr(qs=None):
    qs = qs or {}
    cfg = load_cfg()
    db = ro_db()
    try:
        info = ocr_search.stats(db)
        kw = (qs.get("q") or [""])[0].strip()
        info["items"] = (ocr_search.search(db, kw, days=_int_param(qs, "days", 30), limit=60)
                         if kw else [])
        info["url"] = ocr_search.base_url(cfg)
        if (qs.get("ping") or ["0"])[0] == "1":
            info["service"] = ocr_search.ping(cfg, timeout=2)
        return info
    finally:
        db.close()


def q_setup(qs=None):
    qs = qs or {}
    cfg = load_cfg()
    probe = (qs.get("probe") or ["1"])[0] != "0"
    db_exists = os.path.exists(DB)
    db_ok = False
    if db_exists:
        try:
            db = ro_db()
            try:
                tables = {r[0] for r in db.execute(
                    "select name from sqlite_master where type='table'")}
                need = {"msg", "grp", "person", "cand", "hit"}
                missing = sorted(need - tables)
                if missing:
                    db_detail = "工作库缺少表：" + ", ".join(missing) + "（重新运行导出）"
                else:
                    count = db.execute("select count(*) from msg").fetchone()[0]
                    db_ok = True
                    db_detail = f"工作库已就绪（明文消息 {count} 条）"
            finally:
                db.close()
        except (sqlite3.Error, RuntimeError) as exc:
            db_detail = f"工作库读取失败：{exc}"
    else:
        db_detail = "还没有工作库 work/qqchat.sqlite，先做首次导出"
    key_ok = db_key_present()
    groups = cfg.get("groups") or []
    base = model.BASE
    model_name = os.environ.get("LLAMA_MODEL", "local-model")
    model_ok = False
    if probe:
        model_detail = f"连不上 {base}"
        try:
            req = urllib.request.Request(
                base.rstrip("/") + "/models",
                headers={"Authorization": "Bearer " + (model.api_key() or "")})
            with _opener().open(req, timeout=2) as resp:
                data = json.load(resp)
            ids = [str(x.get("id")) for x in (data.get("data") or []) if isinstance(x, dict)]
            model_ok = True
            model_detail = f"已连通 {base}" + (f"（{len(ids)} 个模型）" if ids else "")
        except Exception as exc:
            model_detail = f"连不上 {base}：{type(exc).__name__}"
    else:
        model_ok = True
        model_detail = f"{base} / {model_name}（未探测）"
    cache_root = rules.cache_paths(cfg)["root"]
    qq = qq_paths.status()
    qq_dir = qq.get("effective") or ""
    steps = [
        {"id": "qq_dir", "title": "定位 QQ 数据目录", "ok": bool(qq_dir),
         "detail": f"QQ 数据目录：{qq_dir}" if qq_dir
         else "没找到 QQ 的 nt_qq 目录：设环境变量 QQ_NT_QQ_DIR，或在「设置 → 解密设置」里填 qq_root",
         "action": "settings:qq"},
        {"id": "location", "title": "目录定位与缓存位置", "ok": True,
         "detail": f"工作目录：{WORK}；缓存目录：{cache_root}",
         "action": "settings:cache"},
        {"id": "decrypt", "title": "解密 QQ 数据库", "ok": key_ok,
         "detail": "已取得解密密钥（不显示内容）" if key_ok
         else "缺少 work/db_key.json：保持 QQ 登录后运行 scan-key / try-key 提取密钥",
         "action": "settings:decrypt"},
        {"id": "export", "title": "首次导出明文消息库", "ok": db_ok, "detail": db_detail,
         "action": "export_help"},
        {"id": "groups", "title": "选择要监控的群", "ok": bool(groups),
         "detail": f"已选 {len(groups)} 个群" if groups
         else "还没勾选群：监控不会产出，去「监控规则」勾选",
         "action": "view:rules"},
        {"id": "model", "title": "打分模型", "ok": model_ok, "detail": model_detail,
         "action": "settings:ai"},
    ]
    return {"steps": steps, "ok": all(s["ok"] for s in steps), "db_exists": db_exists,
            "work": WORK, "key_present": key_ok, "groups": len(groups)}


def backup_dir():
    return os.path.join(WORK, "backups")


def q_backups(qs=None):
    folder = backup_dir()
    items = []
    if os.path.isdir(folder):
        for name in sorted(os.listdir(folder), reverse=True):
            if not re.fullmatch(r"qq_monitor_backup_\d{8}\.json", name):
                continue
            try:
                st = os.stat(os.path.join(folder, name))
            except OSError:
                continue
            items.append({"name": name, "bytes": st.st_size, "mtime": int(st.st_mtime)})
    return {"dir": folder, "items": items}


def load_backup_payload(payload):
    if not isinstance(payload, dict):
        raise ValueError("请求必须是对象")
    if isinstance(payload.get("data"), dict):
        return payload["data"]
    name = str(payload.get("file") or "").strip()
    if name:
        if not re.fullmatch(r"qq_monitor_backup_\d{8}\.json", name):
            raise ValueError("备份文件名不合法")
        path = os.path.join(backup_dir(), name)
        if not os.path.isfile(path):
            raise ValueError("找不到这个本地备份文件")
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)
    raise ValueError("缺少备份内容：请上传备份 JSON 或选择本地自动备份")


def q_restore_preview(payload):
    if not os.path.exists(DB):
        return {"ok": False, "error": "还没有工作库，先完成首次导出再恢复备份"}
    data = load_backup_payload(payload)
    db = sqlite3.connect(DB, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        info = report_features.preview_restore(db, data)
        info["ok"] = True
        return info
    finally:
        db.close()


def q_restore(payload):
    if not os.path.exists(DB):
        return {"ok": False, "error": "还没有工作库，先完成首次导出再恢复备份"}
    if not isinstance(payload, dict):
        raise ValueError("请求必须是对象")
    data = load_backup_payload(payload)
    mode = str(payload.get("mode") or "overwrite")
    restore_config = bool(payload.get("restore_config"))
    db = sqlite3.connect(DB, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        user_features.ensure_schema(db)
        stats = report_features.restore_state(db, data, mode)
    finally:
        db.close()
    config_done = False
    config_note = ""
    if restore_config and isinstance(data.get("config"), dict):
        allowed = set(rules.DEFAULT) | set(load_cfg())
        filtered = {k: v for k, v in data["config"].items() if k in allowed}
        result = save_cfg(filtered)
        if result.get("ok"):
            config_done = True
        else:
            config_note = result.get("error") or "配置恢复失败"
    return {"ok": True, "state": stats["state"], "state_skipped": stats["state_skipped"],
            "voice": stats["voice"], "voice_skipped": stats["voice_skipped"],
            "config_restored": config_done, "config_note": config_note}


def q_digest_run(payload=None):
    if not os.path.exists(DB):
        return {"ok": False, "error": "还没有工作库，先完成首次导出"}
    folder = os.path.join(WORK, "digests")
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        files = report_features.write_daily_digest(conn, load_cfg(), folder)
    finally:
        conn.close()
    return {"ok": True, "dir": folder, "files": [os.path.basename(f) for f in files]}


def q_stream(qs):
    db = ro_db()
    try:
        group = int(qs.get("group", ["0"])[0])
        if not group:
            return []
        offset = int(qs.get("offset", ["0"])[0])
        only_hits = qs.get("onlyHits", ["0"])[0] == "1"
        sql = f"""select m.rowid,m.code,m.ts,m.uid,m.text,m.extra,
                         coalesce(p.nick,'') who, p.uin, coalesce(g.name,'') name,
                         case when c.rowid is null then 0 else 1 end cand,
                         case when h.rowid is null then 0 else 1 end hit,
                         c.score, c.why, c.sig
                  from msg m
                  left join person p on p.uid = m.uid
                  left join grp g on g.code = m.code
                  left join cand c on c.rowid = m.rowid
                  left join hit h on h.rowid = m.rowid
                  where m.code = ? and m.ts >= ?"""
        args = [group, since_of(qs.get("days", ["7"])[0])]
        if only_hits:
            sql += " and h.rowid is not null"
        after = int(qs.get("after", ["0"])[0])
        if after > 0:
            sql += " and m.ts >= ?"
            args.append(after)
        sql += " order by m.ts desc limit 200 offset ?"
        args.append(offset)
        rows = as_rows(db.execute(sql, args))
        user_features.attach_state(db, rows)
        msg_media.attach_to_rows(db, rows)
        voice_attach_rows(db, rows)
        for row in rows:
            row["voice"] = ({**row["voice"], "id": str(row["voice"]["id"])}
                            if row.get("voice") else None)
        return rows
    finally:
        db.close()


def q_context(qs):
    db = ro_db()
    code = int(qs.get("code", ["0"])[0])
    ts = int(qs.get("ts", ["0"])[0])
    if not code or not ts:
        return []
    rows = db.execute("""select m.ts, coalesce(p.nick,'') who, p.uin, m.text,
                               case when h.rowid is null then 0 else 1 end hit
                        from msg m left join person p on p.uid = m.uid
                        left join hit h on h.rowid = m.rowid
                        where m.code = ? and m.ts between ? and ?
                        order by m.ts limit 60""", (code, ts - 1200, ts + 300)).fetchall()
    uin = own_uin()
    return [{"ts": r["ts"], "who": r["who"], "text": esc(r["text"])[:400],
             "hit": bool(r["hit"]), "mine": bool(uin and r["uin"] == uin)} for r in rows]


GROUP_REPORT = os.path.join(WORK, "群消息量清单_近90天.md")
_GROUP_STATS = {"ts": 0.0, "rows": {}}
_GROUP_BASELINE = {"mtime": 0.0, "ts": 0.0, "rows": {}}
_GROUP_STATS_LOCK = threading.Lock()


def load_group_baseline():
    try:
        st = os.stat(GROUP_REPORT)
    except OSError:
        return {"ts": time.time() - 86400, "rows": {}}
    if st.st_mtime == _GROUP_BASELINE["mtime"]:
        return _GROUP_BASELINE
    text = open(GROUP_REPORT, encoding="utf-8").read()
    match = re.search(r"生成时间：(\d{4}-\d{2}-\d{2} \d{2}:\d{2})", text)
    baseline_ts = time.mktime(time.strptime(match.group(1), "%Y-%m-%d %H:%M")) if match else st.st_mtime
    year = time.localtime(baseline_ts).tm_year
    rows = {}
    pattern = re.compile(r"^\|\s*\d+\s*\|.*?\|\s*(\d+)\s*\|\s*(\d+)\s*\|.*?\|\s*(\d{2}-\d{2} \d{2}:\d{2})\s*\|$")
    for line in text.splitlines():
        row = pattern.match(line)
        if not row:
            continue
        code, recent, last = int(row.group(1)), int(row.group(2)), row.group(3)
        last_year = year - (1 if time.strptime(f"{year}-{last}", "%Y-%m-%d %H:%M") > time.localtime(baseline_ts + 3600) else 0)
        last_ts = time.mktime(time.strptime(f"{last_year}-{last}", "%Y-%m-%d %H:%M"))
        rows[code] = {"recent": recent, "last": last_ts}
    _GROUP_BASELINE.update(mtime=st.st_mtime, ts=baseline_ts, rows=rows)
    return _GROUP_BASELINE


def group_recent_stats():
    now = time.time()
    with _GROUP_STATS_LOCK:
        if now - _GROUP_STATS["ts"] < 120:
            return dict(_GROUP_STATS["rows"])
        baseline = load_group_baseline()
        db = ro_db()
        try:
            delta = db.execute("""select code, count(*) recent, max(ts) last
                from msg where ts>=? group by code""", (baseline["ts"],)).fetchall()
        finally:
            db.close()
        stats = {code: dict(value) for code, value in baseline["rows"].items()}
        for row in delta:
            current = stats.setdefault(row["code"], {"recent": 0, "last": 0})
            current["recent"] += row["recent"]
            current["last"] = max(current["last"], row["last"] or 0)
        _GROUP_STATS.update(ts=now, rows=stats)
        return dict(stats)


def q_groups(qs=None):
    recent = group_recent_stats()
    today = time.time() - 86400
    db = ro_db()
    try:
        groups = db.execute("select code, name from grp").fetchall()
        hits = db.execute("select code, count(*) n from hit where ts>=? group by code", (today,)).fetchall()
        unread = user_features.unread_stats(db)["by_code"]
    finally:
        db.close()
    today_map = {r["code"]: r["n"] for r in hits}
    out = [{"code": r["code"], "name": r["name"],
            "today": today_map.get(r["code"], 0),
            "unread": unread.get(r["code"], 0),
            "last": recent.get(r["code"], {}).get("last", 0)} for r in groups]
    out.sort(key=lambda r: (r["unread"], r["last"]), reverse=True)
    return out[:400]


def q_groups_all(qs=None):
    recent = group_recent_stats()
    db = ro_db()
    try:
        groups = db.execute("select code, name from grp").fetchall()
    finally:
        db.close()
    out = [{"code": r["code"], "name": r["name"],
            "recent": recent.get(r["code"], {}).get("recent", 0)} for r in groups]
    out.sort(key=lambda r: r["recent"], reverse=True)
    return out[:400]


def q_logs(qs=None):
    db = ro_db()
    try:
        return [dict(r) for r in db.execute("select * from runlog order by ts desc limit 60")]
    finally:
        db.close()


_FUNNEL_TOTALS = {"ts": 0.0, "groups": (), "total_all": 0, "total_watch": 0, "loading": False}
_FUNNEL_TOTALS_LOCK = threading.Lock()


def _read_funnel_cache(groups, now):
    try:
        with open(FUNNEL_TOTALS_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
        if tuple(data.get("groups") or ()) != groups:
            return None
        age = now - float(data["ts"])
        if age < 0 or age > FUNNEL_TOTALS_STALE:
            return None
        return {"ts": float(data["ts"]), "groups": groups,
                "total_all": int(data["total_all"]), "total_watch": int(data["total_watch"]),
                "loading": age > FUNNEL_TOTALS_TTL}
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return None


def funnel_totals(db, groups):
    """只读缓存：消息总数要全表扫（1.5G 库实测 65 秒），放进面板进程会把同期所有接口拖到超时。

    刷新由常驻监控负责（`poll_once.refresh_funnel_totals`），这里只取结果。
    """
    global _FUNNEL_TOTALS
    groups = tuple(groups)
    now = time.time()
    with _FUNNEL_TOTALS_LOCK:
        if _FUNNEL_TOTALS["groups"] == groups and now - _FUNNEL_TOTALS["ts"] <= FUNNEL_TOTALS_TTL:
            return dict(_FUNNEL_TOTALS)
        cached = _read_funnel_cache(groups, now)
        if cached:
            _FUNNEL_TOTALS.update(cached)
            return dict(_FUNNEL_TOTALS)
        if _FUNNEL_TOTALS["groups"] == groups:
            stale = dict(_FUNNEL_TOTALS)
            stale["loading"] = True
            return stale
        return {"ts": 0.0, "groups": groups, "total_all": 0, "total_watch": 0, "loading": True}


def q_funnel():
    db = ro_db()
    cfg = load_cfg()
    groups = cfg["groups"]
    marks = ",".join(["?"] * len(groups))
    totals = funnel_totals(db, groups)
    total_all = totals["total_all"]
    total_watch = totals["total_watch"]
    cand = db.execute("select count(*) from cand").fetchone()[0]
    hit = db.execute("select count(*) from hit").fetchone()[0]
    # 候选队列只装监控器启动以后进来的消息，所以比率必须用同一段时间做分母，
    # 否则拿「全部历史」当分母会算出 0.03% 这种没意义的数。
    t0 = db.execute("select coalesce(min(ts),0) from cand").fetchone()[0]
    watch_window = db.execute(f"select count(*) from msg where ts>=? and code in ({marks})",
                              [t0] + groups).fetchone()[0] if t0 else 0
    hours = []
    now = int(time.time())
    for i in range(23, -1, -1):
        a = now - (i + 1) * 3600
        b = now - i * 3600
        n = db.execute("select count(*) from hit where ts>=? and ts<?", (a, b)).fetchone()[0]
        hours.append({"label": time.strftime("%H", time.localtime(a)), "n": n})
    day = time.time() - 86400
    group_hits = [{"code": r["code"], "name": r["name"], "n": r["n"]} for r in db.execute(
        f"""select h.code,coalesce(g.name,'') name,count(*) n from hit h
            left join grp g on g.code=h.code where h.ts>=? group by h.code order by n desc limit 12""", (day,))]
    contributors = [{"who": r["who"], "n": r["n"], "avg": round(r["avg"], 1)} for r in db.execute(
        """select coalesce(nullif(h.who,''),'(未知)') who,count(*) n,avg(h.score) avg
           from hit h where h.ts>=? group by h.who order by n desc limit 10""", (day,))]
    feedback = user_features.feedback_stats(db)
    db.close()
    import model
    st = {}
    if os.path.exists(STATUS):
        st = json.load(open(STATUS, encoding="utf-8"))
    return {
        "total_all": total_all, "total_watch": total_watch, "cand": cand, "hit": hit,
        "totals_loading": totals.get("loading", False), "totals_cached_at": totals.get("ts", 0),
        "window_hours": round((time.time() - t0) / 3600, 1) if t0 else 0,
        "watch_window": watch_window,
        "cand_rate": round(cand / max(1, watch_window) * 100, 1),
        "hit_rate": round(hit / max(1, cand) * 100, 1),
        "hours": hours,
        "group_hits": group_hits,
        "contributors": contributors,
        "feedback": feedback,
        "voice": voice_asr.stats(),
        "model_base": model.BASE,
        "model_name": os.environ.get("LLAMA_MODEL", "local-model"),
        "key_present": key_present(),
        "db_path": DB, "db_mb": round(os.path.getsize(DB) / 2**20) if os.path.exists(DB) else 0,
        "copy_secs": st.get("copy_secs"), "poll_seconds": cfg.get("poll_seconds"),
        "collector": st.get("collector"), "watch_mode": st.get("watch_mode"),
        "watch_events": st.get("watch_events"), "watch_error": st.get("watch_error"),
        "watch_ready": st.get("watch_ready"), "cycle_secs": st.get("cycle_secs"),
    }


_KEY_STATE = {"ts": 0.0, "ok": None}


def key_present():
    """api_key() 缺失时会起 powershell 查用户级变量，状态页 20 秒轮询一次，结果缓存 5 分钟。"""
    if time.time() - _KEY_STATE["ts"] > 300:
        import model
        _KEY_STATE.update(ts=time.time(), ok=bool(model.api_key()))
    return _KEY_STATE["ok"]


def db_key_present():
    path = os.path.join(WORK, "db_key.json")
    try:
        with open(path, encoding="utf-8") as handle:
            info = json.load(handle)
        return bool(info.get("key_expr"))
    except (OSError, json.JSONDecodeError):
        return False


def q_status():
    st = json.load(open(STATUS, encoding="utf-8")) if os.path.exists(STATUS) else {}
    try:
        db = ro_db()
        st["hits_today"] = db.execute(
            "select count(*) from hit where ts>=?", (time.time() - 86400,)).fetchone()[0]
        st["unread_hits"] = user_features.unread_stats(db)["unread"]
        st["pending"] = db.execute("select count(*) from cand where judged=0").fetchone()[0]
        st["failed"] = db.execute("select count(*) from cand where judged=-1").fetchone()[0]
        st.setdefault("score_min", load_cfg()["score_min"])
        db.close()
    except (sqlite3.Error, RuntimeError) as exc:
        st["db_error"] = str(exc)
    st["last_poll"] = (time.strftime("%H:%M:%S", time.localtime(st["updated"]))
                       if st.get("updated") else "还没跑过")
    st["snapshot"] = snapshot.read_progress()
    st["running"] = bool(st.get("updated") and time.time() - st["updated"] < 300)
    st["account"] = str(load_cfg().get("own_uin") or "") or None
    st["account_nick"] = None
    uin = own_uin()
    if uin:
        try:
            db = ro_db()
            row = db.execute("select nick from person where uin = ?", (uin,)).fetchone()
            db.close()
            st["account_nick"] = (row["nick"] or None) if row else None
        except sqlite3.Error:
            pass
    import model
    st["model_base"] = model.BASE
    st["model_name"] = os.environ.get("LLAMA_MODEL", "local-model")
    st["key_present"] = key_present()
    st["db_key_present"] = db_key_present()
    cfg = load_cfg()
    auto = {"enabled": bool(cfg.get("auto_fetch_images")),
            "interval": max(1, int(cfg.get("auto_fetch_interval") or 3)),
            "since": int(cfg.get("auto_fetch_since") or 0),
            "today_total": 0, "today_ok": 0}
    try:
        day0 = int(time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1)))
        db = ro_db()
        try:
            row = db.execute("select count(*), coalesce(sum(ok), 0) "
                             "from auto_fetch_attempt where ts >= ?", (day0,)).fetchone()
            auto["today_total"], auto["today_ok"] = int(row[0]), int(row[1])
        finally:
            db.close()
    except (sqlite3.Error, RuntimeError):
        pass
    st["auto_fetch"] = auto
    return st


def save_cfg(payload):
    old = load_cfg()
    merged = dict(old)
    # 白名单直接跟着 rules.DEFAULT 走，避免以后加配置项又漏在这里报错；
    # 已经存在的老字段也放行（前端整份回传时不该被当成陌生字段）。
    allowed = set(rules.DEFAULT) | set(old)
    bad = [k for k in payload if k not in allowed]
    if bad:
        return {"ok": False, "error": "不认识的字段：" + ", ".join(bad)}
    if "cache_dir" in payload:
        try:
            root = rules.normalize_cache_dir(payload["cache_dir"])
            if os.path.exists(root) and not os.path.isdir(root):
                return {"ok": False, "error": "缓存路径已存在但不是文件夹：" + root}
            os.makedirs(root, exist_ok=True)
            with tempfile.TemporaryFile(dir=root):
                pass
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        except OSError as exc:
            return {"ok": False, "error": f"缓存目录不可写：{type(exc).__name__}: {exc}"}
        merged["cache_dir"] = "" if os.path.normcase(root) == os.path.normcase(rules.WORK) else root
    if "qq_root" in payload:
        raw = str(payload["qq_root"] or "").strip()
        if raw:
            path = os.path.normpath(os.path.expandvars(os.path.expanduser(raw)))
            if not os.path.isdir(path):
                return {"ok": False, "error": f"这个文件夹不存在：{path}"}
            if not any(os.path.isdir(os.path.join(path, sub)) for sub in ("nt_db", "nt_data")):
                return {"ok": False, "error": "这里不是 QQ 的 nt_qq 目录（里面应能看到 nt_db 或 nt_data）"}
            merged["qq_root"] = path
        else:
            merged["qq_root"] = ""
        qq_paths.reset_cache()
        msg_media.refresh_paths()
    for key in ("score_min", "batch", "max_batches", "poll_seconds", "long_len",
                "rich_len", "repeat_window", "keep_days", "own_uin"):
        if key in payload:
            try:
                merged[key] = int(payload[key])
            except (TypeError, ValueError):
                return {"ok": False, "error": f"{key} 必须是整数"}
    for key in ("signal_words", "ad_words", "media_marks"):
        if key in payload:
            if not isinstance(payload[key], list):
                return {"ok": False, "error": f"{key} 必须是列表"}
            merged[key] = [str(x).strip() for x in payload[key] if str(x).strip()]
    if "groups" in payload:
        try:
            merged["groups"] = sorted({int(x) for x in payload["groups"]})
        except (TypeError, ValueError):
            return {"ok": False, "error": "groups 必须是群号列表"}
        if not merged["groups"]:
            return {"ok": False, "error": "至少得选一个群，否则什么都不会监控"}
    if not merged["signal_words"]:
        return {"ok": False, "error": "主题词表不能全空"}
    if "group_rules" in payload:
        raw_rules = payload["group_rules"]
        if not isinstance(raw_rules, dict):
            return {"ok": False, "error": "group_rules 必须是对象"}
        clean_rules = {}
        for code, options in raw_rules.items():
            if not str(code).isdigit() or not isinstance(options, dict):
                return {"ok": False, "error": "分群规则格式不正确"}
            clean = {}
            for key in ("score_min", "long_len", "rich_len", "repeat_window"):
                if key not in options:
                    continue
                try:
                    clean[key] = int(options[key])
                except (TypeError, ValueError):
                    return {"ok": False, "error": f"群 {code} 的 {key} 必须是整数"}
            for key in ("signal_words", "ad_words"):
                if key in options:
                    if not isinstance(options[key], list):
                        return {"ok": False, "error": f"群 {code} 的 {key} 必须是列表"}
                    clean[key] = [str(x).strip() for x in options[key] if str(x).strip()]
            if clean:
                clean_rules[str(code)] = clean
        merged["group_rules"] = clean_rules
    if "notifications" in payload:
        raw_notice = payload["notifications"]
        if not isinstance(raw_notice, dict):
            return {"ok": False, "error": "notifications 必须是对象"}
        notice = dict(rules.DEFAULT["notifications"])
        notice.update(raw_notice)
        try:
            notice["min_score"] = max(0, min(100, int(notice["min_score"])))
            notice["quiet_start"] = max(0, min(23, int(notice["quiet_start"])))
            notice["quiet_end"] = max(0, min(23, int(notice["quiet_end"])))
            notice["groups"] = sorted({int(x) for x in notice.get("groups") or []})
        except (TypeError, ValueError):
            return {"ok": False, "error": "通知配置格式不正确"}
        notice["enabled"] = bool(notice["enabled"])
        merged["notifications"] = notice
    if "comfy_server" in payload:
        raw = payload["comfy_server"]
        if not isinstance(raw, str):
            return {"ok": False, "error": "comfy_server 必须是字符串"}
        url = raw.strip().rstrip("/")
        if url and not re.match(r"^https?://[^\s/]+", url):
            return {"ok": False, "error": "comfy_server 要填 http:// 或 https:// 开头的地址，例如 http://127.0.0.1:8188"}
        merged["comfy_server"] = url
    if "auto_fetch_images" in payload:
        merged["auto_fetch_images"] = bool(payload["auto_fetch_images"])
    if "auto_fetch_interval" in payload:
        try:
            merged["auto_fetch_interval"] = max(1, min(300, int(payload["auto_fetch_interval"])))
        except (TypeError, ValueError):
            return {"ok": False, "error": "auto_fetch_interval 必须是整数"}
    if merged.get("auto_fetch_images"):
        if not old.get("auto_fetch_images") or not int(old.get("auto_fetch_since") or 0):
            merged["auto_fetch_since"] = int(time.time())
        else:
            merged["auto_fetch_since"] = int(old.get("auto_fetch_since") or 0)
    else:
        merged["auto_fetch_since"] = 0
    if "score_prompt" in payload:
        raw = payload["score_prompt"]
        if not isinstance(raw, str):
            return {"ok": False, "error": "score_prompt 必须是字符串"}
        text = raw.strip()
        if len(text) > 8000:
            return {"ok": False, "error": "score_prompt 过长（最多 8000 字）"}
        if text and ("{" not in text or "score" not in text or "why" not in text):
            return {"ok": False, "error": "打分提示词需要包含 JSON 输出要求（至少出现 {、score、why）"}
        merged["score_prompt"] = text
    if "topics" in payload:
        raw_topics = payload["topics"]
        if not isinstance(raw_topics, list):
            return {"ok": False, "error": "topics 必须是列表"}
        if len(raw_topics) > 20:
            return {"ok": False, "error": "专题最多 20 个"}
        clean_topics = []
        seen_names = set()
        for item in raw_topics:
            if not isinstance(item, dict):
                return {"ok": False, "error": "专题格式不正确"}
            name = str(item.get("name") or "").strip()
            if not name or len(name) > 40:
                return {"ok": False, "error": "专题名称必填且不超过 40 字"}
            if name in seen_names:
                return {"ok": False, "error": f"专题名称重复：{name}"}
            kws = []
            raw_kw = item.get("keywords")
            if isinstance(raw_kw, (list, tuple)):
                parts = [str(x) for x in raw_kw]
            elif isinstance(raw_kw, str):
                parts = re.split(r"[,，;；\n]+", raw_kw)
            elif raw_kw is None:
                parts = []
            else:
                return {"ok": False, "error": f"专题 {name} 的关键词格式不正确"}
            for part in parts:
                word = part.strip()
                if word and word not in kws:
                    kws.append(word)
            if len(kws) > 10:
                return {"ok": False, "error": f"专题 {name} 的关键词最多 10 个"}
            if any(len(w) > 40 for w in kws):
                return {"ok": False, "error": f"专题 {name} 的关键词过长（最多 40 字）"}
            try:
                groups = sorted({int(x) for x in (item.get("groups") or [])})
            except (TypeError, ValueError):
                return {"ok": False, "error": f"专题 {name} 的群号必须是数字"}
            try:
                min_score = int(item.get("min_score") or 0)
            except (TypeError, ValueError):
                return {"ok": False, "error": f"专题 {name} 的最低分必须是整数"}
            if not 0 <= min_score <= 100:
                return {"ok": False, "error": f"专题 {name} 的最低分需在 0-100 之间"}
            try:
                days = int(item.get("days") or 7)
            except (TypeError, ValueError):
                return {"ok": False, "error": f"专题 {name} 的天数必须是整数"}
            if not 1 <= days <= 30:
                return {"ok": False, "error": f"专题 {name} 的天数需在 1-30 之间"}
            if not kws and not groups and not min_score:
                return {"ok": False, "error": f"专题 {name} 至少需要关键词、监控群或最低分条件之一"}
            seen_names.add(name)
            clean_topics.append({"name": name, "keywords": kws, "groups": groups,
                                 "min_score": min_score, "days": days})
        merged["topics"] = clean_topics
    for key in ("backup_auto", "digest_auto"):
        if key in payload:
            merged[key] = bool(payload[key])
    if "backup_keep" in payload:
        try:
            merged["backup_keep"] = max(1, min(60, int(payload["backup_keep"])))
        except (TypeError, ValueError):
            return {"ok": False, "error": "backup_keep 必须是整数"}
    if "digest_hour" in payload:
        try:
            merged["digest_hour"] = max(0, min(23, int(payload["digest_hour"])))
        except (TypeError, ValueError):
            return {"ok": False, "error": "digest_hour 必须是整数"}
    if "ocr_url" in payload:
        raw = payload["ocr_url"]
        if not isinstance(raw, str):
            return {"ok": False, "error": "ocr_url 必须是字符串"}
        url = raw.strip().rstrip("/")
        if url and not re.match(r"^https?://[^\s/]+", url):
            return {"ok": False, "error": "ocr_url 要填 http:// 或 https:// 开头的地址，例如 http://127.0.0.1:1224"}
        merged["ocr_url"] = url
    stamp = time.strftime("%Y%m%d_%H%M%S")
    if os.path.exists(CFG):
        with open(CFG, "rb") as f:
            data = f.read()
        with open(f"{CFG}.bak-{stamp}", "wb") as f:
            f.write(data)
    atomic_json(CFG, merged)
    return {"ok": True, "cfg": merged, "backup": f"config.json.bak-{stamp}"}


AGENT_SYSTEM = """你是「QQ 消息台」里的 CT-Agent，帮主人复盘他监控的 QQ 群。
回答用中文，直接给结论与要点，不堆客套。
引用群消息时带上群名与时间；上下文里没有的事不要编造，拿不准就说拿不准。"""


def agent_context(text):
    """从监控库捞近 3 天与问题相关的记录，作为 Agent 的参考上下文。"""
    kws = re.findall(r"[一-鿿]{2,}|[A-Za-z0-9]{3,}", text or "")
    seen, out = set(), []
    db = ro_db()
    since = time.time() - 3 * 86400
    for kw in kws[:3]:
        rows = db.execute(
            """select m.ts, coalesce(p.nick,'') who, coalesce(g.name,'') gname, m.text
               from msg m left join person p on p.uid = m.uid left join grp g on g.code = m.code
               where m.ts >= ? and m.text like ? order by m.ts desc limit 8""",
            (since, f"%{kw}%")).fetchall()
        for r in rows:
            key = (r["ts"], (r["text"] or "")[:40])
            if key not in seen:
                seen.add(key)
                out.append(dict(r))
    db.close()
    out.sort(key=lambda r: r["ts"])
    return [{"ts": r["ts"], "who": r["who"], "group": r["gname"],
             "text": (r["text"] or "")[:300]} for r in out[:24]]


AGENT_APPROVAL_POLICIES = {
    "on-request": "请求批准：文件与会话操作由用户逐项确认。",
    "risk-based": "替我审批：普通文本操作自动放行，敏感文件、清空或删除会话仍需用户批准。",
    "full-access": "完全访问：本界面内的文件与会话操作不再询问，但仍不授予任意代码执行能力。",
}


def agent_read_tool(name, args):
    """Agent 只允许调用这四张白名单工具，参数与面板/MCP 共用同一份查询函数。"""
    known = {t["name"] for t in MCP_TOOLS}
    if name not in known:
        raise ValueError(f"不允许的工具：{name}")
    return mcp_tool(name, args)


def agent_tools_openai():
    return [{"type": "function", "function": t} for t in MCP_TOOLS]


def agent_tools_anthropic():
    return [{"name": t["name"], "description": t["description"], "input_schema": t["inputSchema"]}
            for t in MCP_TOOLS]


def _agent_tool_status(name, args, status, result=None):
    return ("data: " + json.dumps({"tool": {"name": name, "args": args, "status": status,
                                            "result": result}}, ensure_ascii=False) + "\n\n").encode("utf-8")


def agent_stream(history, use_ctx, opts=None, sid=None, approval="on-request"):
    """把对话转给当前选中的供应商，逐行透传上游 SSE（yield bytes 行）。"""
    import model
    opts = opts or {}
    policy = approval if isinstance(approval, str) and approval in AGENT_APPROVAL_POLICIES else "on-request"
    system = (AGENT_SYSTEM
              + f"\n\n当前审批策略：{AGENT_APPROVAL_POLICIES[policy]}"
              + "\n你只能读取已经注入的群消息、附件文本和目录清单，并给出分析或操作建议。"
              + "\n你不能直接发送消息、导出、清空或删除会话、修改文件、运行代码或访问 QQ 网络；"
              + "这些操作只能由用户在本界面确认后执行。不要声称自己已经执行，也不要编造工具调用结果。"
              + "\n需要查监控状态、精品搜索、近期群消息或漏斗统计时，请调用提供的只读工具；"
              + "工具结果返回后再回答，不要猜测数据。")
    msgs = [{"role": "system", "content": system}]
    last_user = next((m.get("content") or "" for m in reversed(history)
                      if m.get("role") == "user"), "")
    if use_ctx:
        ctx = agent_context(last_user)
        if ctx:
            lines = "\n".join(f"- {time.strftime('%m-%d %H:%M', time.localtime(c['ts']))} "
                              f"{c['group']} / {c['who']}：{c['text']}" for c in ctx)
            msgs.append({"role": "system",
                         "content": f"监控群近 3 天与问题相关的记录（只作参考）：\n{lines}"})
    msgs += [{"role": m.get("role"), "content": m.get("content") or ""} for m in history][-12:]
    msgs = msgs[:1] + agent_files_context(sid) + msgs[1:] if len(msgs) > 1 else msgs
    prov = active_provider()
    try:
        temp = max(0.0, min(1.5, float(opts.get("temperature", prov.get("temperature", 0.4)))))
    except (TypeError, ValueError):
        temp = 0.4
    try:
        max_tok = max(64, min(8000, int(opts.get("max_tokens", prov.get("max_tokens", 1500)))))
    except (TypeError, ValueError):
        max_tok = 1500
    # 上下文窗口预算：粗略按 2 字符/token，超了先丢最旧的非 system 消息
    budget = max(4000, int(prov.get("ctx_window") or 128000) * 2)
    total = sum(len(m.get("content") or "") for m in msgs)
    i = 0
    while total > budget and i < len(msgs) - 2:
        if msgs[i].get("role") == "system":
            i += 1
            continue
        total -= len(msgs[i].get("content") or "")
        del msgs[i]
    req, proto = provider_request(prov, msgs, True, temp, max_tok,
                                  agent_tools_anthropic() if str(prov.get("protocol") or "openai") == "anthropic"
                                  else agent_tools_openai())
    with _opener().open(req, timeout=int(prov.get("timeout") or 300)) as resp:
        if proto == "anthropic":
            yield from anthropic_to_openai_sse(resp)
        else:
            for line in resp:
                if line.strip():
                    yield line


def agent_stream_tools(history, use_ctx, opts=None, sid=None, approval="on-request"):
    """工具轮走非流式（兼容性更稳），最终回答仍按 SSE 吐给前端。"""
    prov = active_provider()
    proto = str(prov.get("protocol") or "openai").lower()
    system = (AGENT_SYSTEM
              + "\n你可以调用提供的只读工具查询本机监控数据；需要数据时先调工具，再根据结果回答。"
              + "\n不得执行写操作、运行代码、发送消息或访问 QQ 网络。"
              + "\n当前审批策略只约束本界面文件与会话操作，不扩大你的工具权限。")
    msgs = [{"role": "system", "content": system}]
    if use_ctx:
        ctx = agent_context(next((m.get("content") or "" for m in reversed(history)
                                  if m.get("role") == "user"), ""))
        if ctx:
            msgs.append({"role": "system", "content": "参考记录：\n" + "\n".join(
                f"- {c['group']} {c['who']}：{c['text']}" for c in ctx)})
    msgs += [{"role": m.get("role"), "content": m.get("content") or ""} for m in history][-12:]
    if sid:
        msgs = msgs[:1] + agent_files_context(sid) + msgs[1:]
    tools = agent_tools_anthropic() if proto == "anthropic" else agent_tools_openai()
    try:
        temp = float((opts or {}).get("temperature") or prov.get("temperature") or 0.4)
    except (TypeError, ValueError):
        temp = 0.4
    try:
        max_tokens = int((opts or {}).get("max_tokens") or prov.get("max_tokens") or 1500)
    except (TypeError, ValueError):
        max_tokens = 1500
    for _ in range(4):
        req, _proto = provider_request(prov, msgs, False, max(0, min(1.5, temp)),
                                      max(64, min(8000, max_tokens)), tools)
        with _opener().open(req, timeout=int(prov.get("timeout") or 300)) as resp:
            data = json.load(resp)
        message = ((data.get("choices") or [{}])[0].get("message") or {})
        calls = data.get("tool_calls") or message.get("tool_calls") or []
        if proto == "anthropic":
            calls = [{"id": b.get("id"), "type": "function",
                      "function": {"name": b.get("name"), "arguments": json.dumps(b.get("input") or {}, ensure_ascii=False)}}
                     for b in data.get("content") or [] if b.get("type") == "tool_use"]
        if not calls:
            text = provider_reply_text(data, proto)
            if text:
                yield ("data: " + json.dumps({"choices": [{"delta": {"content": text}}]},
                                             ensure_ascii=False) + "\n\n").encode("utf-8")
            yield b"data: [DONE]\n\n"
            return
        msgs.append({"role": "assistant", "content": provider_reply_text(data, proto) or "",
                     **({"tool_calls": calls} if proto == "openai" else {"anthropic_content": data.get("content") or []})})
        for call in calls:
            name = (call.get("function") or {}).get("name")
            raw = (call.get("function") or {}).get("arguments") or "{}"
            yield _agent_tool_status(name, raw, "running")
            try:
                args = json.loads(raw) if isinstance(raw, str) else raw
                if not isinstance(args, dict):
                    raise ValueError("工具参数必须是对象")
                result = agent_read_tool(name, args)
                out = json.dumps(result, ensure_ascii=False)
            except Exception as exc:
                args = {}
                result = {"error": str(exc)}
                out = json.dumps(result, ensure_ascii=False)
            yield _agent_tool_status(name, args, "done", result)
            if proto == "anthropic":
                msgs.append({"role": "user", "content": [{"type": "tool_result",
                             "tool_use_id": call.get("id"), "content": out}]})
            else:
                msgs.append({"role": "tool", "tool_call_id": call.get("id"), "content": out})
    yield b"data: [DONE]\n\n"


SKILLS = [
    {"id": "daily_digest", "name": "今日精品速览",
     "desc": "按群汇总今天的精品消息，挑信息量最大的展开讲。",
     "prompt": "总结今天的精品消息：先按群列出条数，再挑信息量最大的 5 条展开说明，"
               "最后给一句「今天值不值得爬楼」的结论。"},
    {"id": "group_pulse", "name": "群讨论脉络",
     "desc": "梳理上下文里那个群近几天的讨论主线、主导者与分歧点。",
     "prompt": "结合上下文里的群消息，梳理这个群近三天的讨论主线：谁在主导、共识是什么、"
               "分歧在哪，各用一段话说明。"},
    {"id": "noise_scan", "name": "广告与废话扫描",
     "desc": "从候选里归纳广告/灌水模式，给出 ad_words 增补建议。",
     "prompt": "看上下文里被判为候选但没到线的消息，归纳广告或灌水的共同模式，"
               "给出建议加入 ad_words 的词（每行一个）并说明理由；没有明显模式就直说。"},
    {"id": "tune_advice", "name": "阈值调优建议",
     "desc": "依据漏斗数据判断 score_min 与词表是否需要调整。",
     "prompt": "结合运行状态里的漏斗数据（候选率、精品率、24 小时产出），判断 score_min 与主题词表"
               "是否需要调整，给出具体数值与理由；不需要调整就直说。"},
]

MCP_TOOLS = [
    {"name": "monitor_status",
     "description": "监控器运行状态：最后轮询时间、数据落后秒数、今日精品数、待打分队列、模型地址。",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "search_hits",
     "description": "搜索精品命中消息。参数：group(群号,0=全部)、days(1/3/7/30/9999)、min(最低分)、q(关键词)、offset。",
     "inputSchema": {"type": "object", "properties": {
         "group": {"type": "integer"}, "days": {"type": "integer"},
         "min": {"type": "integer"}, "q": {"type": "string"},
         "offset": {"type": "integer"}}}},
    {"name": "recent_messages",
     "description": "取某个群近期的完整消息流（含是否进过候选与打分）。参数：code(群号,必填)、days、onlyHits(0/1)、offset。",
     "inputSchema": {"type": "object", "properties": {
         "code": {"type": "integer"}, "days": {"type": "integer"},
         "onlyHits": {"type": "integer"}, "offset": {"type": "integer"}},
         "required": ["code"]}},
    {"name": "funnel_stats",
     "description": "监控漏斗统计：总量、候选率、精品率、最近 24 小时逐小时精品数。",
     "inputSchema": {"type": "object", "properties": {}}},
]


def mcp_tool(name, args):
    args = args or {}
    if name == "monitor_status":
        return q_status()
    if name == "search_hits":
        args = dict(args)
        args.setdefault("days", 7)
        args.setdefault("min", 0)
        args.setdefault("offset", 0)
        return q_hits({k: [str(x)] for k, x in args.items()})
    if name == "recent_messages":
        if not args.get("code"):
            raise ValueError("recent_messages 需要群号 code")
        args = dict(args)
        args.setdefault("days", 7)
        args.setdefault("onlyHits", 0)
        args.setdefault("offset", 0)
        return q_stream({k: [str(x)] for k, x in args.items()})
    if name == "funnel_stats":
        return q_funnel()
    raise ValueError(f"未知工具 {name}")


DISK_DIR_HINT = {"snap": "WAL 快照目录（导出历史时的中间产物）",
                 "cache": "缩略图缓存（会自动淘汰，也可手动清空）"}


def q_disk():
    """可清理的中间件清单：只认加密库副本与快照目录，别的文件一律不列。"""
    out = []
    for name in sorted(os.listdir(WORK)):
        path = os.path.join(WORK, name)
        if name in DISK_DIR_HINT and os.path.isdir(path):
            size = sum(os.path.getsize(os.path.join(dp, f))
                       for dp, _, fs in os.walk(path) for f in fs)
            out.append({"name": name + "/", "mb": round(size / 2**20),
                        "kind": DISK_DIR_HINT[name]})
        elif name.startswith("enc_") and name.endswith(".db") and os.path.isfile(path):
            out.append({"name": name, "mb": round(os.path.getsize(path) / 2**20),
                        "kind": "QQ 加密库副本（历史导出；nt_msg 供素材关联）"})
    return out


def disk_delete(names):
    allowed = {d["name"].rstrip("/") for d in q_disk()}
    wanted = [n.rstrip("/") for n in names]
    bad = [n for n in wanted if n not in allowed]
    if bad:
        return {"ok": False, "error": "不在可删清单里：" + ", ".join(bad)}
    for n in wanted:
        path = os.path.join(WORK, n)
        if os.path.isdir(path):
            shutil.rmtree(path)
        else:
            os.remove(path)
    return {"ok": True, "deleted": wanted}


PLUGINS = os.path.join(os.path.dirname(HERE), "plugins")
PLUGIN_STATE = os.path.join(WORK, "plugins.json")
PLUGIN_MIME = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
               ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png"}
# 桥方法 -> manifest 里必须声明的权限
BRIDGE_PERM = {"status": "status", "hits": "hits", "stream": "stream", "groups": "groups",
               "funnel": "funnel", "skills": "skills",
               "config.get": "config.read", "config.set": "config.write"}


def plugin_state():
    if os.path.exists(PLUGIN_STATE):
        try:
            return json.load(open(PLUGIN_STATE, encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def load_plugins():
    """扫 plugins/<目录>/manifest.json；plugins.json 里记启用状态，默认启用。"""
    state = plugin_state()
    out = []
    if not os.path.isdir(PLUGINS):
        return out
    for name in sorted(os.listdir(PLUGINS)):
        mpath = os.path.join(PLUGINS, name, "manifest.json")
        if not os.path.isfile(mpath):
            continue
        try:
            man = json.load(open(mpath, encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        pid = str(man.get("id") or name)
        out.append({"id": pid, "dir": name, "name": man.get("name") or pid,
                    "version": str(man.get("version") or "0.0.0"),
                    "description": str(man.get("description") or ""),
                    "permissions": [str(p) for p in man.get("permissions") or []],
                    "views": man.get("contributes", {}).get("views") or [],
                    "enabled": bool(plugin_state().get(pid, {}).get("enabled", True))})
    return out


def set_plugin_enabled(pid, enabled):
    state = plugin_state()
    state[pid] = {"enabled": bool(enabled)}
    atomic_json(PLUGIN_STATE, state)
    return {"ok": True, "state": state}


def bridge_call(pid, method, params):
    man = next((p for p in load_plugins() if p["id"] == pid), None)
    if not man:
        raise ValueError(f"插件不存在：{pid}")
    if not man["enabled"]:
        raise ValueError("插件已停用")
    perm = BRIDGE_PERM.get(method)
    if not perm or perm not in man["permissions"]:
        raise PermissionError(f"插件 {pid} 未声明 {perm or method} 权限")
    qs = {k: [str(v)] for k, v in (params or {}).items()}
    if method == "status":
        return q_status()
    if method == "hits":
        return q_hits(qs)
    if method == "stream":
        return q_stream(qs)
    if method == "groups":
        return q_groups(qs)
    if method == "funnel":
        return q_funnel()
    if method == "skills":
        return SKILLS
    if method == "config.get":
        return load_cfg()
    return save_cfg(params or {})


AI_PROVIDERS = os.path.join(WORK, "ai_providers.json")

DEFAULT_PROVIDERS = [
    {"id": "local", "label": "本地 llama.cpp", "base": "http://127.0.0.1:8000/v1",
     "model": "local-model", "key": "", "local_key": True},
    {"id": "openai", "label": "ChatGPT（OpenAI）", "base": "https://api.openai.com/v1",
     "model": "gpt-4o-mini", "key": ""},
    {"id": "qwen", "label": "通义千问（DashScope 兼容模式）",
     "base": "https://dashscope.aliyuncs.com/compatible-mode/v1", "model": "qwen-plus", "key": ""},
    {"id": "deepseek", "label": "DeepSeek", "base": "https://api.deepseek.com/v1",
     "model": "deepseek-chat", "key": ""},
]


def load_providers():
    if os.path.exists(AI_PROVIDERS):
        try:
            with open(AI_PROVIDERS, encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict) and isinstance(data.get("providers"), list) and data["providers"]:
                return data
        except json.JSONDecodeError:
            pass
    return {"active": "local", "providers": [dict(p) for p in DEFAULT_PROVIDERS]}


def save_providers(payload):
    providers = payload.get("providers")
    if not isinstance(providers, list) or not providers:
        return {"ok": False, "error": "providers 必须是非空列表"}
    clean, seen = [], set()
    old = {p["id"]: p.get("key") or "" for p in load_providers()["providers"]}
    for p in providers:
        if not isinstance(p, dict):
            return {"ok": False, "error": "provider 必须是对象"}
        pid = str(p.get("id") or "").strip()
        base = str(p.get("base") or "").strip().rstrip("/")
        if not pid or pid in seen or not base.startswith("http"):
            return {"ok": False, "error": f"provider 不合法：{pid or '(无id)'}（base 要以 http 开头且 id 不重复）"}
        seen.add(pid)
        key = str(p.get("key") or "")
        if key == "__keep__":
            key = old.get(pid, "")
        row = {"id": pid, "label": str(p.get("label") or pid), "base": base,
               "model": str(p.get("model") or "").strip(),
               "key": key, "local_key": bool(p.get("local_key"))}
        proto = str(p.get("protocol") or "openai").lower()
        if proto not in ("openai", "anthropic"):
            return {"ok": False, "error": f"协议只支持 openai/anthropic，收到 {proto}"}
        row["protocol"] = proto
        for k in ("ctx_window", "temperature", "max_tokens", "timeout"):
            if p.get(k) in (None, ""):
                continue
            try:
                row[k] = float(p[k]) if k == "temperature" else int(p[k])
            except (TypeError, ValueError):
                return {"ok": False, "error": f"{k} 必须是数字"}
        clean.append(row)
    active = str(payload.get("active") or clean[0]["id"])
    if active not in seen:
        return {"ok": False, "error": f"active 指向不存在的 provider：{active}"}
    atomic_json(AI_PROVIDERS, {"active": active, "providers": clean})
    return {"ok": True, "active": active}


def mask_providers():
    data = load_providers()
    out = []
    for p in data["providers"]:
        key = p.get("key") or ""
        if not key and p.get("local_key"):
            import model
            key = model.api_key() or ""
        out.append({**p, "key": "", "key_set": bool(key),
                    "key_tail": ("••••" + key[-4:]) if key else ""})
    return {"active": data.get("active"), "providers": out}


def active_provider():
    data = load_providers()
    prov = next((p for p in data["providers"] if p["id"] == data.get("active")), None) \
        or data["providers"][0]
    key = prov.get("key") or ""
    if not key and prov.get("local_key"):
        import model
        key = model.api_key() or ""
    return {**prov, "key": key}


def provider_request(prov, messages, stream, temperature, max_tokens, tools=None):
    """按协议拼请求，返回 (Request, 协议名)。"""
    proto = str(prov.get("protocol") or "openai").lower()
    base = (prov.get("base") or "").rstrip("/")
    if proto == "anthropic":
        sys_txt = "\n\n".join(str(m.get("content") or "") for m in messages if m.get("role") == "system")
        rest = []
        for msg in messages:
            if msg.get("role") == "system":
                continue
            if "anthropic_content" in msg:
                rest.append({"role": "assistant", "content": msg["anthropic_content"]})
            elif isinstance(msg.get("content"), list):
                rest.append(msg)
            else:
                rest.append({"role": msg.get("role"), "content": msg.get("content") or ""})
        body = {"model": prov.get("model"), "messages": rest, "stream": stream,
                "max_tokens": max_tokens, "temperature": temperature}
        if sys_txt:
            body["system"] = sys_txt
        if tools:
            body["tools"] = tools
        req = urllib.request.Request(
            base + "/messages", data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-api-key": prov.get("key") or "",
                     "anthropic-version": "2023-06-01"}, method="POST")
        return req, "anthropic"
    body = {"model": prov.get("model"), "messages": messages, "stream": stream,
            "temperature": temperature, "max_tokens": max_tokens}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    if prov.get("id") == "local":
        body["chat_template_kwargs"] = {"enable_thinking": False}
    req = urllib.request.Request(
        base + "/chat/completions", data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + (prov.get("key") or "")},
        method="POST")
    return req, "openai"


def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def anthropic_to_openai_sse(resp):
    """把 Anthropic 的 SSE 归一成 OpenAI 风格行，前端解析器不用改。"""
    for line in resp:
        s = line.decode("utf-8", "replace").strip()
        if not s.startswith("data:"):
            continue
        try:
            obj = json.loads(s[5:].strip())
        except json.JSONDecodeError:
            continue
        t = obj.get("type")
        if t == "content_block_delta":
            text = (obj.get("delta") or {}).get("text") or ""
            if text:
                yield ("data: " + json.dumps({"choices": [{"delta": {"content": text}}]},
                                             ensure_ascii=False) + "\n\n").encode("utf-8")
        elif t == "message_stop":
            yield b"data: [DONE]\n\n"
        elif t == "error":
            msg = ((obj.get("error") or {}).get("message")) or "Anthropic 返回错误"
            yield ("data: " + json.dumps({"error": msg}, ensure_ascii=False) + "\n\n").encode("utf-8")


def provider_chat(prov, messages, stream=False, timeout=300, temperature=0.4, max_tokens=1500):
    req, _proto = provider_request(prov, messages, stream, temperature, max_tokens)
    return _opener().open(req, timeout=timeout)


def provider_reply_text(data, proto):
    if proto == "anthropic":
        return "".join(b.get("text") or "" for b in data.get("content") or [])
    return ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""


def provider_models(pid):
    prov = next((p for p in load_providers()["providers"] if p["id"] == pid), None)
    if not prov:
        return {"ok": False, "error": f"没有这个 provider：{pid}"}
    key = prov.get("key") or ""
    if not key and prov.get("local_key"):
        import model
        key = model.api_key() or ""
    proto = str(prov.get("protocol") or "openai").lower()
    headers = ({"x-api-key": key, "anthropic-version": "2023-06-01"} if proto == "anthropic"
               else {"Authorization": "Bearer " + key})
    req = urllib.request.Request((prov.get("base") or "").rstrip("/") + "/models", headers=headers)
    try:
        with _opener().open(req, timeout=25) as resp:
            data = json.load(resp)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    items = data.get("data") or data.get("models") or []
    ids = [str(x.get("id") or x.get("name") or "") for x in items if isinstance(x, dict)]
    return {"ok": True, "models": [i for i in ids if i][:200]}


def score_test(text, prompt=None):
    """打分链路自检：直接跑监控用的那条 judge，确认模型可用与耗时。"""
    import model
    sample = str(text or "这个教程有 12 步，含具体配置片段，实测可用")[:600]
    t0 = time.time()
    head = str(prompt or "").strip()
    kwargs = {"timeout": 90}
    if head:
        kwargs["prompt"] = head
    try:
        out, meta = model.judge([("自检群", "某人", sample)], **kwargs)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "base": model.BASE}
    first = out[0]
    return {"ok": True, "score": first["score"], "why": first["why"],
            "missing": bool(first.get("missing")),
            "secs": round(time.time() - t0, 2), "prompt_used": bool(head),
            "base": model.BASE, "model": os.environ.get("LLAMA_MODEL", "local-model"),
            "meta": meta, "sample": sample}


def test_provider(pid):
    prov = next((p for p in load_providers()["providers"] if p["id"] == pid), None)
    if not prov:
        return {"ok": False, "error": f"没有这个 provider：{pid}"}
    key = prov.get("key") or ""
    if not key and prov.get("local_key"):
        import model
        key = model.api_key() or ""
    if not key:
        return {"ok": False, "error": "没填 key（本地项依赖环境变量 LLAMA_API_KEY）"}
    t0 = time.time()
    try:
        req, proto = provider_request({**prov, "key": key},
                                      [{"role": "user", "content": "回复两个字：在的"}],
                                      False, 0.3, 64)
        with _opener().open(req, timeout=60) as resp:
            text = provider_reply_text(json.load(resp), proto)
        return {"ok": True, "ms": int((time.time() - t0) * 1000),
                "reply": text[:60], "protocol": proto}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def directory_usage(path):
    files = total = 0
    try:
        for root, _dirs, names in os.walk(path):
            for name in names:
                try:
                    st = os.stat(os.path.join(root, name))
                    files += 1
                    total += st.st_size
                except OSError:
                    continue
    except OSError:
        pass
    return {"files": files, "bytes": total}


def q_cache():
    cfg = load_cfg()
    paths = rules.cache_paths(cfg)
    db = ro_db()
    try:
        if os.path.normcase(paths["media"]) == os.path.normcase(msg_media.LEGACY_MEDIA_DIR):
            media_files, media_bytes = db.execute(
                "select count(*),coalesce(sum(bytes),0) from media").fetchone()
        else:
            media_files, media_bytes = db.execute(
                "select count(*),coalesce(sum(bytes),0) from media where instr(path,?)=1",
                (paths["media"] + os.sep,)).fetchone()
    finally:
        db.close()
    thumbs = media_cache.stats()
    usage = {
        "media": {"files": media_files, "bytes": media_bytes},
        "thumbs": {"files": thumbs["files"], "bytes": thumbs["bytes"]},
        "voice_wav": directory_usage(paths["voice_wav"]),
        "uploads": directory_usage(paths["uploads"]),
    }
    try:
        disk = shutil.disk_usage(paths["root"])
        free, total = disk.free, disk.total
    except OSError:
        free = total = 0
    return {
        "configured": bool(cfg.get("cache_dir")),
        "root": paths["root"],
        "default_root": rules.WORK,
        "paths": paths,
        "usage": usage,
        "free_bytes": free,
        "total_bytes": total,
        "legacy_media_dir": msg_media.LEGACY_MEDIA_DIR,
    }


def q_media(qs):
    days = int(qs.get("days", ["30"])[0])
    db = ro_db()
    try:
        rows = db.execute("""select hash, ext, bytes, copies, mtime from media
                             where mtime >= ? order by mtime desc limit ?""",
                          (time.time() - days * 86400, min(500, max(12, int(qs.get("limit", ["120"])[0]))))).fetchall()
        tot = db.execute("select count(*), coalesce(sum(copies),0), coalesce(sum(bytes),0) from media").fetchone()
    finally:
        db.close()
    cache = media_cache.stats()
    return {"items": [dict(r) for r in rows], "unique": tot[0], "files": tot[1], "bytes": tot[2],
            "thumb_files": cache["files"], "thumb_bytes": cache["bytes"],
            "thumb_limit": cache["limit_bytes"], "media_dir": msg_media.media_dir(),
            "thumb_dir": cache["path"]}


def media_path(row):
    return msg_media.media_file_path(row["hash"], row["ext"], row["path"] if "path" in row.keys() else "")


def media_type(path, ext):
    with open(path, "rb") as f:
        head = f.read(16)
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"BM"):
        return "image/bmp"
    return {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
            "gif": "image/gif", "webp": "image/webp",
            "bmp": "image/bmp"}.get(ext.lstrip("."), "application/octet-stream")


SESSIONS = os.path.join(WORK, "agent_sessions.json")


def load_sessions():
    if os.path.exists(SESSIONS):
        try:
            data = json.load(open(SESSIONS, encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("sessions"), list):
                return data
        except json.JSONDecodeError:
            pass
    return {"active": None, "sessions": []}


def save_sessions(data):
    tmp = SESSIONS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, SESSIONS)


def sessions_brief(data):
    return {"active": data.get("active"),
            "sessions": [{"id": s["id"], "title": s.get("title") or "新对话",
                          "updated": int(s.get("updated") or 0),
                          "count": len(s.get("messages") or [])}
                         for s in data["sessions"]]}


def session_action(payload):
    """会话增删改查，全部落 work/agent_sessions.json，重启不丢。"""
    data = load_sessions()
    act = str(payload.get("action") or "")
    sid = str(payload.get("id") or "")
    found = next((s for s in data["sessions"] if s["id"] == sid), None)

    def touch(s):
        s["updated"] = int(time.time())

    if act == "list":
        return {"ok": True, "brief": sessions_brief(data)}
    if act == "new":
        sid = sid or ("s%d" % int(time.time() * 1000))
        if found:
            data["active"] = sid
            save_sessions(data)
            return {"ok": True, "id": sid, "brief": sessions_brief(data)}
        data["sessions"].insert(0, {"id": sid, "title": "新对话", "created": int(time.time()),
                                    "updated": int(time.time()), "messages": []})
        data["active"] = sid
        save_sessions(data)
        return {"ok": True, "id": sid, "brief": sessions_brief(data)}
    if not found:
        return {"ok": False, "error": "会话不存在：" + (sid or "(空 id)")}
    if act == "open":
        return {"ok": True, "session": found}
    if act == "activate":
        data["active"] = sid
        save_sessions(data)
        return {"ok": True, "active": sid}
    if act == "save":
        msgs = payload.get("messages")
        if not isinstance(msgs, list):
            return {"ok": False, "error": "messages 必须是列表"}
        clean = []
        for m in msgs[-80:]:
            if (isinstance(m, dict) and m.get("role") in ("user", "assistant")
                    and isinstance(m.get("content"), str)):
                clean.append({"role": m["role"], "content": m["content"][:8000],
                              "ts": int(m.get("ts") or time.time()),
                              "files": m.get("files") if isinstance(m.get("files"), list) else None})
        found["messages"] = clean
        touch(found)
        if not found.get("title") or found["title"] == "新对话":
            first = next((m["content"] for m in clean if m["role"] == "user"), "")
            found["title"] = first[:24] or "新对话"
        save_sessions(data)
        return {"ok": True, "title": found["title"], "brief": sessions_brief(data)}
    if act == "rename":
        found["title"] = str(payload.get("title") or "新对话")[:40]
        touch(found)
        save_sessions(data)
        return {"ok": True, "brief": sessions_brief(data)}
    if act == "clear":
        found["messages"] = []
        found["title"] = "新对话"
        touch(found)
        save_sessions(data)
        return {"ok": True, "brief": sessions_brief(data)}
    if act == "delete":
        data["sessions"] = [x for x in data["sessions"] if x["id"] != sid]
        if data.get("active") == sid:
            data["active"] = data["sessions"][0]["id"] if data["sessions"] else None
        save_sessions(data)
        return {"ok": True, "brief": sessions_brief(data)}
    return {"ok": False, "error": f"未知 action：{act}"}


def upload_dir():
    return rules.cache_paths()["uploads"]


IMG_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
TEXT_EXT = {".txt", ".md", ".py", ".js", ".ts", ".json", ".csv", ".log", ".yaml", ".yml",
            ".ini", ".cfg", ".conf", ".html", ".css", ".go", ".java", ".c", ".h", ".cpp",
            ".sh", ".bat", ".ps1", ".xml", ".sql", ".toml", ".srt", ".ass"}
# 可能含密钥的后缀一律不当文本读进上下文
SECRET_EXT = {".env", ".key", ".pem", ".p12", ".pfx", ".crt", ".kdbx", ".sqlite", ".db"}


def decode_text(data):
    for enc in ("utf-8", "gbk"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def media_add_bytes(data, ext):
    """上传的图片也走内容哈希去重：同一张图重复粘贴只存一份。"""
    import hashlib
    h = hashlib.sha256(data).hexdigest()
    db = sqlite3.connect(DB)
    row = db.execute("select hash,path,ext from media where hash = ?", (h,)).fetchone()
    if not row or not os.path.isfile(msg_media.media_file_path(h, row[2], row[1])):
        d = os.path.join(msg_media.media_dir(), h[:2])
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, h + ext)
        with open(path, "wb") as f:
            f.write(data)
        db.execute("""insert or replace into media(hash,ext,bytes,copies,mtime,src,path)
            values (?,?,?,?,?,?,?)""", (h, ext, len(data), 1, int(time.time()), "对话上传", path))
    else:
        db.execute("update media set copies = copies + 1, mtime = max(mtime, ?) where hash = ?",
                   (int(time.time()), h))
    db.commit()
    db.close()
    return h


def q_dir(qs):
    """只列目录内容，不读文件；给「从文件夹引入」的浏览器用。"""
    raw = (qs.get("path") or [""])[0]
    path = os.path.abspath(raw or os.path.expanduser("~"))
    if not os.path.isdir(path):
        return {"ok": False, "error": "目录不存在：" + path}
    items = []
    try:
        for name in sorted(os.listdir(path))[:400]:
            p = os.path.join(path, name)
            try:
                is_dir = os.path.isdir(p)
                items.append({"name": name, "dir": is_dir,
                              "bytes": 0 if is_dir else os.path.getsize(p)})
            except OSError:
                continue
    except PermissionError:
        return {"ok": False, "error": "没有权限读这个目录"}
    parent = os.path.dirname(path)
    return {"ok": True, "path": path, "parent": "" if parent == path else parent, "items": items}


def session_file_attach(sid, info):
    data = load_sessions()
    s = next((x for x in data["sessions"] if x["id"] == sid), None)
    if not s:
        return {"ok": False, "error": "会话不存在，先新建会话"}
    files = s.setdefault("files", [])
    for f in files:
        if f.get("name") == info["name"] and f.get("path") == info.get("path"):
            return {"ok": True, "session": s, "dedup": True}
    files.append(info)
    s["updated"] = int(time.time())
    save_sessions(data)
    return {"ok": True, "session": s}


def session_action_extra(payload):
    """会话的工作目录、附件、目录引入：与 session_action 同一份存储。"""
    data = load_sessions()
    act = str(payload.get("action") or "")
    sid = str(payload.get("id") or "")
    s = next((x for x in data["sessions"] if x["id"] == sid), None)
    if act == "upload_dir":
        return {"ok": True, "dir": upload_dir()}
    if not s:
        return {"ok": False, "error": "会话不存在：" + (sid or "(空 id)")}
    if act == "setdir":
        path = str(payload.get("workdir") or "").strip()
        if path and not os.path.isdir(path):
            return {"ok": False, "error": "目录不存在：" + path}
        s["workdir"] = path or None
        s["updated"] = int(time.time())
        save_sessions(data)
        return {"ok": True, "workdir": s["workdir"]}
    if act == "attach":
        info = payload.get("file")
        if not isinstance(info, dict) or not info.get("name"):
            return {"ok": False, "error": "file 需要 name"}
        return session_file_attach(sid, {
            "name": str(info["name"])[:80], "path": str(info.get("path") or ""),
            "kind": str(info.get("kind") or "binary"), "bytes": int(info.get("bytes") or 0),
            "hash": info.get("hash") or None, "text": (info.get("text") or "")[:20000] or None})
    if act == "detach":
        name = str(payload.get("name") or "")
        s["files"] = [f for f in (s.get("files") or []) if f.get("name") != name]
        s["updated"] = int(time.time())
        save_sessions(data)
        return {"ok": True, "session": s}
    return {"ok": False, "error": f"未知 action：{act}"}


def agent_files_context(sid):
    """把会话附件与工作目录清单拼成 system 上下文（图片只报元信息）。"""
    if not sid:
        return []
    s = next((x for x in load_sessions()["sessions"] if x["id"] == sid), None)
    if not s:
        return []
    out = []
    files = s.get("files") or []
    if files:
        lines, budget = [], 24000
        for f in files:
            if f.get("kind") == "image":
                lines.append(f"- 图片 {f['name']}（{f.get('bytes', 0)} 字节，界面可预览；模型看不到像素内容）")
                continue
            text = f.get("text") or ""
            if not text and f.get("path") and os.path.isfile(f["path"]):
                try:
                    text = decode_text(open(f["path"], "rb").read())
                except OSError:
                    text = ""
            take = text[:max(0, min(budget, 6000))]
            budget -= len(take)
            lines.append(f"- 文件 {f['name']}：\n{take}")
            if budget <= 0:
                lines.append("-（后续文件因长度上限未展开）")
                break
        out.append({"role": "system", "content": "本次会话附带的文件：\n" + "\n".join(lines)})
    wd = s.get("workdir")
    if wd and os.path.isdir(wd):
        try:
            names = [n + ("/" if os.path.isdir(os.path.join(wd, n)) else "")
                     for n in sorted(os.listdir(wd))[:80]]
        except (OSError, PermissionError):
            names = []
        if names:
            out.append({"role": "system",
                        "content": f"会话工作目录 {wd} 顶层清单（只列名，没读内容）：\n" + " ".join(names)})
    return out


MIME = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8", ".json": "application/json; charset=utf-8",
        ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon"}


CSS_LINK = re.compile(r'<link rel="stylesheet" href="/([^"?]+)[^>]*>\n?')


def inline_css(html):
    """样式直接内联进文档：这台机器上浏览器取 app.css / ct-kit.css 会被反复重置，
    而文档本身每次都成功，砍掉这两条连接页面就不会再出现「有数据但没样式」。"""
    def repl(match):
        name = match.group(1)
        try:
            with open(os.path.join(WEB, name), encoding="utf-8") as handle:
                text = handle.read()
        except OSError:
            return match.group(0)
        if "</style" in text:
            return match.group(0)
        return f'<style>\n{text}\n</style>\n'
    return CSS_LINK.sub(repl, html)


def comfy_server():
    try:
        return (load_cfg().get("comfy_server") or comfy.DEFAULT_SERVER).strip()
    except Exception:
        return comfy.DEFAULT_SERVER


def q_comfy(qs=None):
    db = ro_db()
    try:
        return {"server": comfy_server(), "workflows": comfy.list_workflows(db),
                "jobs": comfy.list_jobs()}
    finally:
        db.close()


class Router:
    """全部路由逻辑，不关心传输层。

    请求方提供 path / headers / rfile / wfile 与 send_response / send_header /
    end_headers，具体实现见下方的 LocalRequest。"""

    def _access(self, line):
        """服务端自记访问日志：外部探测在这台机器上不可信，只能看服务端收到过什么。"""
        try:
            if os.path.exists(ACCESS_LOG) and os.path.getsize(ACCESS_LOG) > 2 << 20:
                os.replace(ACCESS_LOG, ACCESS_LOG + ".1")
            with open(ACCESS_LOG, "a", encoding="utf-8") as handle:
                handle.write(f"{time.strftime('%H:%M:%S')} pid{os.getpid() % 10000} {line}\n")
        except OSError:
            pass

    def _send(self, body, ctype, code=200):
        self._access(f"<- {code} {len(body)}B {self.path}")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload, code=200):
        self._send(json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8", code)

    def _file(self, path, ctype, cache):
        st = os.stat(path)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(st.st_size))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Accept-Ranges", "none")
        self.end_headers()
        with open(path, "rb") as f:
            shutil.copyfileobj(f, self.wfile, 64 << 10)

    def _static(self, name):
        path = os.path.normpath(os.path.join(WEB, name))
        if not path.startswith(WEB) or not os.path.isfile(path):
            return self._send(b"not found", "text/plain; charset=utf-8", 404)
        with open(path, "rb") as f:
            body = f.read()
        if name == "index.html":
            # 浏览器会复用缓存里的旧 app.js，改了就白改；用资源 mtime 当版本戳强制取新
            stamp = "".join(str(int(os.stat(os.path.join(WEB, a)).st_mtime))
                            for a in ("app.js", "app.css", "ct-kit.css"))
            body = inline_css(body.decode("utf-8")).replace("__V__", stamp).encode("utf-8")
        return self._send(body, MIME.get(os.path.splitext(path)[1], "application/octet-stream"))

    def _plugin_static(self, pid, rel):
        man = next((p for p in load_plugins() if p["id"] == pid), None)
        if not man:
            return self._send(b"not found", "text/plain; charset=utf-8", 404)
        root = os.path.join(PLUGINS, man["dir"])
        path = os.path.normpath(os.path.join(root, rel or "index.html"))
        if not path.startswith(root + os.sep) or not os.path.isfile(path):
            return self._send(b"not found", "text/plain; charset=utf-8", 404)
        with open(path, "rb") as f:
            self._send(f.read(), PLUGIN_MIME.get(os.path.splitext(path)[1],
                                                 "application/octet-stream"))

    def do_GET(self):
        url = urlparse(self.path)
        qs = parse_qs(url.query)
        self._access(f"-> GET {self.path}")
        if url.path.startswith("/plugin/"):
            parts = url.path[len("/plugin/"):].split("/", 1)
            return self._plugin_static(parts[0], parts[1] if len(parts) > 1 else "")
        if url.path.startswith("/api/media/"):
            h = url.path[len("/api/media/"):]
            if not re.fullmatch(r"[0-9a-f]{32}(?:[0-9a-f]{32})?", h):
                return self._send(b"not found", "text/plain; charset=utf-8", 404)
            db = ro_db()
            row = db.execute("select * from media where hash = ?", (h,)).fetchone()
            db.close()
            if not row:
                return self._send(b"not found", "text/plain; charset=utf-8", 404)
            path = media_path(row)
            if not os.path.isfile(path):
                return self._send(b"gone", "text/plain; charset=utf-8", 410)
            if qs.get("thumb", ["0"])[0] == "1" and row["ext"].lower() in IMG_EXT:
                thumb = media_cache.ensure_thumb(h, path)
                if thumb:
                    return self._file(thumb, "image/jpeg", "public, max-age=604800, immutable")
            ctype = media_type(path, row["ext"])
            return self._file(path, ctype, "no-store")
        if url.path.startswith("/api/voice/audio/"):
            vid = url.path[len("/api/voice/audio/"):]
            try:
                path = voice_audio_path(vid)
            except (ValueError, KeyError):
                return self._send(b"not found", "text/plain; charset=utf-8", 404)
            except Exception as exc:
                return self._json({"error": f"语音转码失败：{type(exc).__name__}: {exc}"}, 500)
            if not path or not os.path.isfile(path):
                return self._send(b"gone", "text/plain; charset=utf-8", 410)
            ext = os.path.splitext(path)[1].lower()
            ctype = "audio/amr" if ext == ".amr" else "audio/mpeg" if ext == ".mp3" else "audio/mp4" if ext == ".m4a" else "audio/wav"
            return self._file(path, ctype, "no-store")
        if url.path == "/api/comfy/view":
            fn = (qs.get("filename") or [""])[0].strip()
            sub = (qs.get("subfolder") or [""])[0]
            kind = (qs.get("type") or ["output"])[0] or "output"
            if not fn or kind not in ("output", "temp"):
                return self._send(b"bad request", "text/plain; charset=utf-8", 400)
            try:
                data, ctype = comfy.fetch_image(comfy_server(), fn, sub, kind)
            except Exception as exc:
                return self._send(f"取图失败：{exc}".encode("utf-8"),
                                  "text/plain; charset=utf-8", 502)
            return self._send(data, ctype)
        if url.path == "/api/export":
            try:
                body, ctype, ext = q_export(qs)
            except Exception as exc:
                return self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)
            name = "qq_hits_" + time.strftime("%Y%m%d_%H%M%S") + "." + ext
            raw = body.encode("utf-8-sig") if ext == "csv" else body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)
            return
        if url.path == "/api/backup":
            body, ctype, _ext = q_backup(qs)
            raw = body.encode("utf-8")
            name = "qq_monitor_backup_" + time.strftime("%Y%m%d_%H%M%S") + ".json"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)
            return
        if url.path in ("/", "/index.html"):
            return self._static("index.html")
        if url.path in ("/app.css", "/app.js", "/ct-kit.css", "/app-icon.svg", "/app-icon.png"):
            return self._static(url.path.lstrip("/"))
        api = {"status": q_status, "config": load_cfg, "funnel": q_funnel,
               "groups": q_groups, "groups_all": q_groups_all, "hits": q_hits,
               "new_hits": q_new_hits, "feedback_stats": q_feedback_stats,
               "group_rules": q_group_rules,
               "report": q_report,
               "voice_status": lambda qs: voice_status((qs.get("id") or [""])[0]),
               "voice_stats": lambda qs: voice_stats(),
               "stream": q_stream, "context": q_context, "logs": q_logs,
               "skills": lambda qs: SKILLS, "disk": lambda qs: q_disk(),
               "cache": lambda qs: q_cache(), "plugins": lambda qs: load_plugins(), "media": q_media,
               "qq_dir": lambda qs: qq_paths.status(),
               "providers": lambda qs: mask_providers(), "dir": q_dir,
               "comfy": q_comfy, "workbench": q_workbench, "ocr": q_ocr,
               "topic": q_topic, "setup": q_setup, "backups": q_backups}
        key = url.path.strip("/")
        if key.startswith("api/") and key[4:] in api:
            fn = api[key[4:]]
            try:
                return self._json(fn() if fn in (q_status, load_cfg, q_funnel) else fn(qs))
            except Exception as exc:
                # RuntimeError 都是给使用者看的中文提示，不再加类型前缀
                detail = str(exc) if isinstance(exc, RuntimeError) else f"{type(exc).__name__}: {exc}"
                return self._json({"error": detail}, 500)
        return self._send(b"not found", "text/plain; charset=utf-8", 404)

    def _upload(self, n):
        """对话里粘贴/拖入/选择的文件：原始字节上传，按扩展名分类，图片走哈希去重。"""
        qs = parse_qs(urlparse(self.path).query)
        sid = (qs.get("sid") or [""])[0]
        name = os.path.basename((qs.get("name") or ["file"])[0]) or "file"
        if n <= 0:
            return self._json({"ok": False, "error": "空文件"}, 400)
        if n > 30 * 2**20:
            return self._json({"ok": False, "error": "单文件上限 30MB"}, 413)
        data = self.rfile.read(n)
        safe = re.sub(r"[^\w.\-一-鿿]", "_", name)[:80]
        up_dir = os.path.join(upload_dir(), re.sub(r"[^\w\-]", "_", sid) or "default")
        os.makedirs(up_dir, exist_ok=True)
        path = os.path.join(up_dir, safe)
        with open(path, "wb") as f:
            f.write(data)
        ext = os.path.splitext(safe)[1].lower()
        kind = ("image" if ext in IMG_EXT
                else "binary" if ext in SECRET_EXT
                else "text" if ext in TEXT_EXT else "binary")
        info = {"name": safe, "path": path, "kind": kind, "bytes": n}
        if kind == "image":
            info["hash"] = media_add_bytes(data, ext)
        elif kind == "text":
            info["text"] = decode_text(data)[:20000]
        elif ext in SECRET_EXT:
            info["note"] = "疑似含密钥的后缀，只登记不读内容"
        return self._json({"ok": True, "file": info})

    def _agent_sse(self, payload):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        try:
            for line in agent_stream_tools(payload.get("history") or [],
                                           bool(payload.get("context", True)),
                                           payload.get("opts"), payload.get("sid"),
                                           payload.get("approval", "on-request")):
                self.wfile.write(line)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            err = json.dumps({"error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False)
            self.wfile.write(f"data: {err}\n\ndata: [DONE]\n\n".encode("utf-8"))

    def _mcp(self, req):
        """最小 MCP streamable-HTTP：initialize / tools/list / tools/call。"""
        method, rid, params = req.get("method"), req.get("id"), req.get("params") or {}
        if method == "notifications/initialized":
            return self._send(b"", "text/plain; charset=utf-8", 202)
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion") or "2025-06-18",
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "qq-monitor", "version": "1.0.0"}}
        elif method == "tools/list":
            result = {"tools": MCP_TOOLS}
        elif method == "tools/call":
            try:
                data = mcp_tool(params.get("name"), params.get("arguments"))
                result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                          "isError": False}
            except Exception as exc:
                result = {"content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                          "isError": True}
        else:
            return self._json({"jsonrpc": "2.0", "id": rid,
                               "error": {"code": -32601, "message": f"不支持的方法 {method}"}}, 404)
        self._json({"jsonrpc": "2.0", "id": rid, "result": result})

    def do_POST(self):
        path = urlparse(self.path).path
        self._access(f"-> POST {self.path}")
        n = int(self.headers.get("Content-Length") or 0)
        if path == "/api/upload":
            return self._upload(n)
        body_limit = 30 * 2**20 if path in ("/api/backup/restore/preview", "/api/backup/restore") else 400000
        if n > body_limit:
            return self._json({"ok": False, "error": "请求体太大"}, 413)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return self._json({"ok": False, "error": f"不是合法 JSON：{exc}"}, 400)
        if path == "/api/msg_state/batch":
            if not isinstance(payload, dict):
                return self._json({"ok": False, "error": "请求必须是对象"}, 400)
            if not os.path.exists(DB):
                return self._json({"ok": False, "error": "还没有工作库，先完成首次导出"}, 400)
            db = sqlite3.connect(DB, timeout=30)
            db.row_factory = sqlite3.Row
            try:
                user_features.ensure_schema(db)
                states = user_features.batch_update_state(db, payload.get("rowids"), payload)
                return self._json({"ok": True, "updated": len(states), "states": states})
            except (TypeError, ValueError) as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            finally:
                db.close()
        if path == "/api/msg_state":
            if not isinstance(payload, dict) or not payload.get("rowid"):
                return self._json({"ok": False, "error": "需要 rowid"}, 400)
            db = sqlite3.connect(DB, timeout=30)
            db.row_factory = sqlite3.Row
            try:
                user_features.ensure_schema(db)
                state = user_features.update_state(db, int(payload["rowid"]), payload)
                return self._json({"ok": True, "state": state})
            except (TypeError, ValueError) as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            finally:
                db.close()
        if path == "/api/read":
            rowids = payload.get("rowids") if isinstance(payload, dict) else None
            if not isinstance(rowids, list) or not rowids or len(rowids) > 200:
                return self._json({"ok": False, "error": "rowids 需要 1–200 条消息"}, 400)
            db = sqlite3.connect(DB, timeout=30)
            db.row_factory = sqlite3.Row
            try:
                user_features.ensure_schema(db)
                marked = user_features.mark_read(db, rowids)
                return self._json({"ok": True, "marked": len(marked),
                                   "rowids": [str(x) for x in marked]})
            except (TypeError, ValueError) as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            finally:
                db.close()
        if path == "/api/config":
            if not isinstance(payload, dict):
                return self._json({"ok": False, "error": "配置必须是对象"}, 400)
            return self._json(save_cfg(payload))
        if path == "/api/agent":
            if not isinstance(payload, dict):
                return self._json({"ok": False, "error": "必须是对象"}, 400)
            return self._agent_sse(payload)
        if path == "/api/disk":
            names = payload.get("delete") if isinstance(payload, dict) else None
            if not isinstance(names, list) or not names:
                return self._json({"ok": False, "error": "delete 必须是非空列表"}, 400)
            return self._json(disk_delete([str(x) for x in names]))
        if path == "/api/plugins":
            pid = payload.get("id") if isinstance(payload, dict) else None
            if not pid or "enabled" not in payload:
                return self._json({"ok": False, "error": "需要 id 与 enabled"}, 400)
            return self._json(set_plugin_enabled(str(pid), bool(payload["enabled"])))
        if path == "/api/session":
            return self._json(session_action_extra(payload if isinstance(payload, dict) else {}))
        if path == "/api/sessions":
            if not isinstance(payload, dict):
                return self._json({"ok": False, "error": "必须是对象"}, 400)
            try:
                return self._json(session_action(payload))
            except Exception as exc:
                return self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)
        if path == "/api/providers/models":
            return self._json(provider_models(str((payload or {}).get("id"))))
        if path.startswith("/api/comfy/"):
            action = path[len("/api/comfy/"):]
            server = comfy_server()
            if action == "ping":
                return self._json({"ok": True, **comfy.ping(server)})
            if action == "jobs_clear":
                comfy.clear_jobs()
                return self._json({"ok": True, "jobs": []})
            conn = sqlite3.connect(DB, timeout=30)
            try:
                if action == "add":
                    source = str(payload.get("path") or "").strip()
                    raw = str(payload.get("json") or "").strip()
                    if not source and raw:
                        source = raw
                    wid = comfy.add_workflow(conn, source, str(payload.get("name") or ""),
                                             str(payload.get("prompt_node") or ""))
                    return self._json({"ok": True, "id": wid, "workflows": comfy.list_workflows(conn)})
                if action == "del":
                    return self._json({"ok": comfy.remove_workflow(conn, int(payload.get("id") or 0)),
                                       "workflows": comfy.list_workflows(conn)})
                if action == "node":
                    conn.execute("update comfy_wf set prompt_node=? where id=?",
                                 (str(payload.get("prompt_node") or ""), int(payload.get("id") or 0)))
                    conn.commit()
                    return self._json({"ok": True, "workflows": comfy.list_workflows(conn)})
                if action == "check":
                    graph, _name, _node, _seed = comfy.build_prompt(conn, int(payload.get("id") or 0), "")
                    missing, err = comfy.missing_nodes(server, graph)
                    return self._json({"ok": not err, "server": server, "missing": missing or [],
                                       "error": err, "nodes": len(graph)})
                if action == "status":
                    return self._json({"ok": True, **comfy.status(server, str(payload.get("prompt_id") or ""))})
                if action == "send":
                    text = str(payload.get("text") or "").strip()
                    if not text:
                        return self._json({"ok": False, "error": "没有可发送的文本"}, 400)
                    seed = payload.get("seed")
                    seed = str(seed).strip() if seed is not None else ""
                    graph, name, node, seed_used = comfy.build_prompt(
                        conn, int(payload.get("id") or 0), text,
                        payload.get("overrides"), int(seed) if seed.lstrip("-").isdigit() else None)
                    reply = comfy.send(server, graph)
                    job = comfy.remember_job({"prompt_id": reply.get("prompt_id"), "server": server,
                                              "workflow": name, "wf_id": int(payload.get("id") or 0),
                                              "seed": seed_used, "text": text[:80]})
                    return self._json({"ok": True, "prompt_id": reply.get("prompt_id"),
                                       "workflow": name, "node": node, "number": reply.get("number"),
                                       "seed": seed_used, "job": job,
                                       "node_errors": reply.get("node_errors") or {}})
                return self._json({"ok": False, "error": f"未知的 ComfyUI 操作 {action}"}, 404)
            except Exception as exc:
                return self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)
            finally:
                conn.close()
        if path == "/api/media/fetch":
            if not isinstance(payload, dict):
                return self._json({"ok": False, "reason": "bad_request", "error": "必须是对象"}, 400)
            try:
                rowid = int(payload.get("rowid") or 0)
                idx = int(payload.get("idx") or 0)
            except (TypeError, ValueError):
                rowid = idx = 0
            if rowid <= 0 or idx < 0:
                return self._json({"ok": False, "reason": "bad_request",
                                   "error": "需要 rowid 与 idx"}, 400)
            conn = sqlite3.connect(DB, timeout=30)
            try:
                result = msg_media.fetch_original(conn, rowid, idx)
            except Exception as exc:
                result = {"ok": False, "reason": "error",
                          "error": f"{type(exc).__name__}: {exc}"}
            finally:
                conn.close()
            return self._json(result)
        if path == "/api/media/resolve":
            conn = sqlite3.connect(DB, timeout=30)
            try:
                synced = msg_media.sync_missing_media(conn, 1000)
                resolved = msg_media.resolve_pending(conn)
                relinked = msg_media.relink_media(conn, limit=30000, budget=240, force=True)
                return self._json({"ok": True, **synced, "resolved": synced["resolved"] + resolved["resolved"],
                                   "pending": resolved["pending"], "relinked": relinked["relinked"]})
            except Exception as exc:
                return self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)
            finally:
                conn.close()
        if path == "/api/voice/transcribe":
            vid = str(payload.get("id") or "")
            try:
                return self._json({"ok": True, **voice_transcribe(vid)})
            except (ValueError, KeyError) as exc:
                return self._json({"ok": False, "error": str(exc)}, 404)
            except Exception as exc:
                return self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)
        if path == "/api/voice/backfill":
            conn = sqlite3.connect(DB)
            try:
                stats = msg_media.sync_voice_rows(conn, 1000)
                return self._json({"ok": True, **stats})
            except Exception as exc:
                return self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)
            finally:
                conn.close()
        if path == "/api/voice/import":
            info = payload.get("file") if isinstance(payload, dict) else None
            if not isinstance(info, dict) or not os.path.isfile(info.get("path") or ""):
                return self._json({"ok": False, "error": "需要本机语音文件路径"}, 400)
            if os.path.splitext(info["path"])[1].lower() not in (".amr", ".silk", ".wav", ".mp3", ".m4a"):
                return self._json({"ok": False, "error": "语音格式不支持"}, 400)
            return self._json({"ok": True, **voice_asr.import_file(info["path"])})
        if path == "/api/score_test":
            return self._json(score_test((payload or {}).get("text"), (payload or {}).get("prompt")))
        if path == "/api/score/requeue":
            try:
                return self._json(score_requeue(payload))
            except ValueError as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            except Exception as exc:
                return self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)
        if path == "/api/score/preview":
            try:
                return self._json(score_preview(payload))
            except Exception as exc:
                return self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)
        if path == "/api/ocr/scan":
            if not os.path.exists(DB):
                return self._json({"ok": False, "error": "还没有工作库，先完成首次导出"}, 400)
            conn = sqlite3.connect(DB, timeout=30)
            conn.row_factory = sqlite3.Row
            try:
                ocr_search.ensure_schema(conn)
                kwargs = {}
                if isinstance(payload, dict):
                    if payload.get("limit") is not None:
                        try:
                            kwargs["limit"] = int(payload["limit"])
                        except (TypeError, ValueError):
                            pass
                    if payload.get("days") is not None:
                        try:
                            kwargs["days"] = int(payload["days"])
                        except (TypeError, ValueError):
                            pass
                    kwargs["force"] = bool(payload.get("force"))
                result = ocr_search.scan(conn, load_cfg(), **kwargs)
                conn.commit()
                return self._json(result, 200 if result.get("ok") else 502)
            except Exception as exc:
                return self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)
            finally:
                conn.close()
        if path == "/api/digest/run":
            try:
                result = q_digest_run(payload)
                return self._json(result, 200 if result.get("ok") else 400)
            except Exception as exc:
                return self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)
        if path == "/api/backup/restore/preview":
            try:
                result = q_restore_preview(payload)
                return self._json(result, 200 if result.get("ok") else 400)
            except ValueError as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            except Exception as exc:
                return self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)
        if path == "/api/backup/restore":
            try:
                result = q_restore(payload)
                return self._json(result, 200 if result.get("ok") else 400)
            except ValueError as exc:
                return self._json({"ok": False, "error": str(exc)}, 400)
            except Exception as exc:
                return self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)
        if path == "/api/providers":
            return self._json(save_providers(payload if isinstance(payload, dict) else {}))
        if path == "/api/providers/test":
            return self._json(test_provider(str((payload or {}).get("id"))))
        if path == "/api/bridge":
            try:
                return self._json({"ok": True, "data": bridge_call(
                    str(payload.get("plugin")), str(payload.get("method")),
                    payload.get("params") or {})})
            except Exception as exc:
                return self._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 403)
        if path == "/mcp":
            if not isinstance(payload, dict):
                return self._json({"jsonrpc": "2.0", "id": None,
                                   "error": {"code": -32600, "message": "请求必须是对象"}}, 400)
            return self._mcp(payload)
        return self._send(b"not found", "text/plain; charset=utf-8", 404)



class _Capture:
    """假 wfile：把路由写出的响应字节收进内存；SSE 时每写一块就回调 on_chunk。"""

    def __init__(self, on_chunk=None, cancelled=None):
        self.parts = []
        self.on_chunk = on_chunk
        self.cancelled = cancelled

    def write(self, data):
        if self.cancelled and self.cancelled():
            raise BrokenPipeError("client gone")
        if data:
            chunk = bytes(data)
            self.parts.append(chunk)
            if self.on_chunk:
                self.on_chunk(chunk)
        return len(data)

    def flush(self):
        pass


class LocalRequest(Router):
    """不经 socket，把一次请求直接喂给 Router 的路由方法。"""

    def __init__(self, method, path, body=b"", on_chunk=None, cancelled=None):
        self.command = method
        self.path = path
        self.headers = {"Content-Length": str(len(body))}
        self.rfile = io.BytesIO(body)
        self.wfile = _Capture(on_chunk, cancelled)
        self.status = 200
        self.out_headers = []
        self.close_connection = True

    def send_response(self, code, message=None):
        self.status = code

    def send_header(self, key, value):
        self.out_headers.append((key, value))

    def end_headers(self):
        pass


def local_request(method, path, body=b"", on_chunk=None, cancelled=None):
    """进程内处理一个请求，返回 (status, headers, body_bytes)。

    桌面壳（desktop.py）用它承接 WebEngine 的 qqmon:// 请求，全程不发网络请求。"""
    req = LocalRequest(method, path, body, on_chunk, cancelled)
    try:
        if method == "GET":
            req.do_GET()
        elif method == "POST":
            req.do_POST()
        else:
            req._send(b"method not allowed", "text/plain; charset=utf-8", 405)
    except (BrokenPipeError, ConnectionResetError):
        pass  # SSE 客户端断开
    except Exception as exc:
        if not req.wfile.parts:
            req._json({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)
        else:
            req.status = 500
    return req.status, dict(req.out_headers), b"".join(req.wfile.parts)


if __name__ == "__main__":
    print("QQ 消息台现在是桌面应用：双击 open-console.bat（或运行 .venv\\Scripts\\python.exe src\\desktop.py），不再监听 HTTP 端口。")
