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


def digest_markdown(conn, hours=24):
    since = time.time() - hours * 3600
    total = conn.execute("select count(*) from hit where ts>=?", (since,)).fetchone()[0]
    rows = [dict(r) for r in conn.execute(
        """select rowid,code,name,ts,who,text,score,why,sig from hit
           where ts>=? order by score desc,ts desc limit 200""", (since,))]
    by_group = defaultdict(list)
    for row in rows:
        by_group[row["name"] or str(row["code"])].append(row)
    lines = [f"# QQ 群精品消息日报（近 {hours} 小时）", "",
             f"生成时间：{time.strftime('%Y-%m-%d %H:%M', time.localtime())}", "",
             f"共 {total} 条精品，涉及 {len(by_group)} 个群；下方按分数展示前 {len(rows)} 条。", "", "## 按群汇总", ""]
    for name, items in sorted(by_group.items(), key=lambda x: -len(x[1])):
        lines.append(f"- {name}：{len(items)} 条，最高 {max(r['score'] for r in items)} 分")
    lines += ["", "## 最值得看的消息", ""]
    for i, row in enumerate(rows[:10], 1):
        stamp = time.strftime("%m-%d %H:%M", time.localtime(row["ts"]))
        lines += [f"### {i}. {row['name']} · {row['who']} · {row['score']} 分", "",
                  f"{stamp}｜{row['why'] or '模型未给出理由'}", "", (row["text"] or "")[:1500], ""]
    if not rows:
        lines.append("这段时间没有达到阈值的精品消息。")
    return "\n".join(lines), rows


def export_rows(conn, days=7, min_score=0, group=0, fmt="csv"):
    since = 0 if days == 9999 else time.time() - days * 86400
    where, args = ["ts>=?", "score>=?"], [since, min_score]
    if group:
        where.append("code=?")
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
