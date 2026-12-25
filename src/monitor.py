"""QQ 群精品消息监控主循环。

一轮做四件事：
  1) 监听 QQ 文本索引、媒体索引与原始消息 WAL 变化，按游标增量读入本地明文库（纯本地读）；
  2) 结构粗筛，把明显没内容的直接丢掉，剩下的进候选队列 cand；
  3) 攒够一批交给局域网 llama.cpp 打分，score 过线的写进 hit；
  4) 把本轮数字落到 work/monitor_status.json，面板直接读。

用法：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe src/monitor.py [--once] [--backfill 小时数]
"""

import json
import os
import socket
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db_watch  # noqa: E402
import model  # noqa: E402
import msg_media  # noqa: E402
import report_features  # noqa: E402
import rules  # noqa: E402
import user_features  # noqa: E402
import poll_once  # noqa: E402
from poll_once import poll  # noqa: E402
from snapshot import OUT, db_dir  # noqa: E402

WORK = "work"
STATUS = os.path.join(WORK, "monitor_status.json")
LOCK_PORT = 8899


def ensure_schema(db):
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
    create table if not exists cand(
        rowid integer primary key, code integer, name text, ts integer,
        uid text, who text, text text, sig text,
        judged integer default 0, score integer, why text);
    create index if not exists cand_pending on cand(judged, ts);
    create table if not exists hit(
        rowid integer primary key, code integer, name text, ts integer,
        who text, text text, score integer, why text, sig text);
    create table if not exists runlog(
        ts integer primary key, added integer, cand integer, hits integer,
        lag integer, secs real, note text);
    """)
    cand_cols = {r[1] for r in db.execute("pragma table_info(cand)")}
    if "tries" not in cand_cols:
        db.execute("alter table cand add column tries integer not null default 0")
    if "err" not in cand_cols:
        db.execute("alter table cand add column err text not null default ''")
    user_features.ensure_schema(db)
    db.commit()


def take_lock():
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", LOCK_PORT))
        return sock
    except OSError:
        return None


def prune_expired_candidates(db, keep_days):
    try:
        db.execute("delete from cand where ts < ?", (time.time() - keep_days * 86400,))
        db.commit()
    except sqlite3.Error as exc:
        db.rollback()
        print(f"清理过期候选失败（继续启动）：{exc}", flush=True)


def lower_windows_priority():
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.windll.kernel32
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), 0x4000)


MIN_INGEST_INTERVAL = 2.0
_FUNNEL_LOCK = threading.Lock()
_FUNNEL_RUNNING = {"busy": False}


def _funnel_refresh_once(db, cfg):
    """消息总数缓存每 6 小时刷一次；全表扫要 65 秒，放后台线程，别卡住采集循环。"""
    if not os.path.exists(poll_once.FUNNEL_TOTALS_FILE):
        need = True
    else:
        try:
            with open(poll_once.FUNNEL_TOTALS_FILE, encoding="utf-8") as handle:
                need = time.time() - float(json.load(handle).get("ts") or 0) >= poll_once.FUNNEL_TOTALS_TTL
        except (OSError, ValueError, TypeError):
            need = True
    if not need:
        return
    with _FUNNEL_LOCK:
        if _FUNNEL_RUNNING["busy"]:
            return
        _FUNNEL_RUNNING["busy"] = True

    def run():
        try:
            poll_once.refresh_funnel_totals()
        except Exception as exc:
            print(f"  消息总数刷新失败：{type(exc).__name__} {exc}", flush=True)
        finally:
            with _FUNNEL_LOCK:
                _FUNNEL_RUNNING["busy"] = False

    threading.Thread(target=run, daemon=True, name="qq-funnel").start()


def ingest(db, cfg, filt, verbose=True):
    rows, stats = poll(verbose=verbose, groups=cfg["groups"])
    groups = set(cfg["groups"])
    now = time.time()
    added = 0
    for rowid, code, name, ts, uid, who, text, extra in rows:
        if groups and code not in groups:
            continue
        sig = filt.pick(code, name, ts, who, text)
        if not sig:
            continue
        db.execute("insert or ignore into cand(rowid,code,name,ts,uid,who,text,sig) "
                   "values(?,?,?,?,?,?,?,?)",
                   (rowid, code, name, ts, uid, who, text, "/".join(sig)))
        added += 1
    db.commit()
    latest = db.execute("select max(ts) from msg").fetchone()[0]
    lag = int(now - latest) if latest else None
    return len(rows), added, lag, stats


def day_start(ts=None):
    t = time.localtime(ts)
    return int(time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1)))


MAX_JUDGE_TRIES = 3


def _count_pending(db):
    return db.execute("select count(*) from cand where judged=0").fetchone()[0]


def _mark_attempt_failed(db, rowid, reason):
    db.execute(
        """update cand set tries=tries+1, err=?,
                  judged=case when tries+1>=? then -1 else 0 end
           where rowid=? and judged=0""",
        (str(reason)[:200], MAX_JUDGE_TRIES, rowid))


def judge_pending(db, cfg, max_calls=None):
    pending = _count_pending(db)
    calls = new_hits = 0
    prompt = model.prompt_for(cfg)
    while pending and (max_calls is None or calls < max_calls):
        batch = db.execute("select rowid,code,name,who,text from cand where judged=0 "
                           "order by ts desc limit ?", (cfg["batch"],)).fetchall()
        if not batch:
            break
        t0 = time.time()
        try:
            results, timings = model.judge([(b[2], b[3], b[4]) for b in batch],
                                           prompt=prompt)
        except model.ParseError as exc:
            reason = str(exc)[:120]
            for b in batch:
                _mark_attempt_failed(db, b[0], reason)
            pending = _count_pending(db)
            db.execute("insert or replace into runlog values(?,?,?,?,?,?,?)",
                       (int(time.time()), 0, pending, 0, None, round(time.time() - t0, 2),
                        "模型返回无法解析:" + reason[:40]))
            db.commit()
            print(f"  模型返回无法解析：{reason}，本批记失败待重试", flush=True)
            return calls, pending, False, new_hits
        except Exception as exc:
            db.execute("insert or replace into runlog values(?,?,?,?,?,?,?)",
                       (int(time.time()), 0, pending, 0, None, 0,
                        "模型不可用:" + str(exc)[:60]))
            db.commit()
            print(f"  模型调用失败：{type(exc).__name__} {str(exc)[:80]}，本轮先跳过", flush=True)
            return calls, pending, False, new_hits
        cost = time.time() - t0
        good = 0
        for b, r in zip(batch, results):
            if r.get("missing"):
                _mark_attempt_failed(db, b[0], "模型漏答或条目格式不对")
                continue
            db.execute("update cand set judged=1, score=?, why=?, err='' where rowid=?",
                       (r["score"], r["why"], b[0]))
            if r["score"] >= rules.group_options(cfg, b[1])["score_min"]:
                db.execute(
                    "insert into hit(rowid,code,name,ts,who,text,score,why,sig) "
                    "select rowid,code,name,ts,who,text,?,?,sig from cand where rowid=? "
                    "on conflict(rowid) do update set score=excluded.score, "
                    "why=excluded.why, text=excluded.text, sig=excluded.sig",
                    (r["score"], r["why"], b[0]))
                good += 1
        db.commit()
        new_hits += good
        calls += 1
        pending = _count_pending(db)
        print(f"  批次{calls}：{len(batch)} 条 / {cost:.1f}s / 过线 {good} 条", flush=True)
    return calls, pending, True, new_hits


def judge_pending_worker(cfg, max_calls):
    db = sqlite3.connect(OUT, timeout=30)
    try:
        return judge_pending(db, cfg, max_calls)
    finally:
        db.close()


AUTO_FETCH_IDLE_WAIT = 2.0


def auto_fetch_step(db, cfg):
    """自动下载一张到期的未缓存新图（仅监控群、仅开启后的新图），每张图最多试一次。"""
    if not cfg.get("auto_fetch_images"):
        return False
    since = int(cfg.get("auto_fetch_since") or 0)
    if not since or not cfg.get("groups"):
        return False
    rows = msg_media.auto_fetch_due(db, cfg["groups"], since, limit=1)
    if not rows:
        return False
    rowid, idx, md5 = rows[0]
    try:
        res = msg_media.fetch_original(db, rowid, idx)
    except Exception as exc:
        res = {"ok": False, "reason": "error", "error": f"{type(exc).__name__}: {exc}"}
    try:
        msg_media.record_auto_fetch(db, md5, rowid, idx, res)
    except sqlite3.Error as exc:
        print(f"[{time.strftime('%H:%M:%S')}] 自动下载记账失败：{exc}", flush=True)
    print(f"[{time.strftime('%H:%M:%S')}] 自动下载图片 rowid={rowid} idx={idx}："
          f"{'成功' if res.get('ok') else '失败'}（{res.get('source') or res.get('reason')}）",
          flush=True)
    return True


def auto_fetch_loop(stop):
    """后台常驻：单线程按 auto_fetch_interval 限速，自动下载新图片原图。"""
    db = sqlite3.connect(OUT, timeout=30)
    try:
        msg_media.ensure_schema(db)
        while not stop.is_set():
            cfg = rules.load()
            started = time.time()
            tried = False
            try:
                msg_media.refresh_paths()
                tried = auto_fetch_step(db, cfg)
            except Exception as exc:
                print(f"[{time.strftime('%H:%M:%S')}] 自动下载异常：{type(exc).__name__} {exc}",
                      flush=True)
            interval = max(1, int(cfg.get("auto_fetch_interval") or 3))
            wait = max(1.0, interval - (time.time() - started)) if tried else AUTO_FETCH_IDLE_WAIT
            stop.wait(wait)
    finally:
        db.close()


def write_status(db, cfg, data):
    if data.get("lag") is None and os.path.exists(STATUS):
        try:
            old = json.load(open(STATUS, encoding="utf-8"))
            data["lag"] = old.get("lag")
            data["since_last_msg"] = int(time.time() - old.get("updated", time.time()))
        except Exception:
            pass
    today = day_start()
    data["hits_today"] = db.execute("select count(*) from hit where ts>=?", (today,)).fetchone()[0]
    data["pending"] = db.execute("select count(*) from cand where judged=0").fetchone()[0]
    data["failed"] = db.execute("select count(*) from cand where judged=-1").fetchone()[0]
    data["queue_total"] = db.execute("select count(*) from cand").fetchone()[0]
    data["hits_total"] = db.execute("select count(*) from hit").fetchone()[0]
    data["score_min"] = cfg["score_min"]
    data["groups"] = cfg["groups"]
    data["updated"] = int(time.time())
    tmp = STATUS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=1)
    os.replace(tmp, STATUS)


def maybe_auto_backup(db, cfg, today=None):
    """每天最多写一份整理数据自动备份到 work/backups，保留最近 backup_keep 份。"""
    if not cfg.get("backup_auto"):
        return None
    stamp = today or time.strftime("%Y%m%d")
    folder = os.path.join(rules.WORK, "backups")
    path = os.path.join(folder, f"qq_monitor_backup_{stamp}.json")
    if os.path.exists(path):
        return None
    os.makedirs(folder, exist_ok=True)
    data = report_features.build_backup(db, cfg)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    try:
        keep = max(1, min(60, int(cfg.get("backup_keep") or 7)))
    except (TypeError, ValueError):
        keep = 7
    files = sorted(f for f in os.listdir(folder)
                   if f.startswith("qq_monitor_backup_") and f.endswith(".json"))
    for name in files[:-keep]:
        try:
            os.remove(os.path.join(folder, name))
        except OSError:
            pass
    return path


def maybe_auto_digest(db, cfg, now=None):
    """到达设定小时且今天还没写时，生成日报与专题日报到 work/digests。"""
    if not cfg.get("digest_auto"):
        return None
    now = time.time() if now is None else now
    t = time.localtime(now)
    try:
        hour = max(0, min(23, int(cfg.get("digest_hour") if cfg.get("digest_hour") is not None else 9)))
    except (TypeError, ValueError):
        hour = 9
    if t.tm_hour < hour:
        return None
    stamp = time.strftime("%Y%m%d", t)
    folder = os.path.join(rules.WORK, "digests")
    path = os.path.join(folder, f"digest-{stamp}.md")
    if os.path.exists(path):
        return None
    return report_features.write_daily_digest(db, cfg, folder, date_stamp=stamp, now=now)


def auto_maintenance(db, cfg):
    stamp = time.strftime("%Y%m%d")
    if _AUTO_MAINTENANCE.get("backup") != stamp:
        if maybe_auto_backup(db, cfg, stamp):
            _AUTO_MAINTENANCE["backup"] = stamp
    if _AUTO_MAINTENANCE.get("digest") != stamp:
        if maybe_auto_digest(db, cfg):
            _AUTO_MAINTENANCE["digest"] = stamp


_AUTO_MAINTENANCE = {"backup": "", "digest": ""}


def main():
    lower_windows_priority()
    once = "--once" in sys.argv
    fill_only = "--fill" in sys.argv
    backfill = 0
    for i, a in enumerate(sys.argv):
        if a in ("--backfill", "--fill"):
            backfill = int(sys.argv[i + 1])
    cfg = rules.load()
    filt = rules.Filter(cfg)
    if not cfg["groups"]:
        print("还没选监控群：在面板「监控规则」里勾选，或写 work/config.json 的 groups", flush=True)
        return 1
    try:
        watch_root = db_dir()
    except RuntimeError as exc:
        print(str(exc), flush=True)
        return 1
    lock = None if (once or fill_only) else take_lock()
    if not lock and not once and not fill_only:
        print("已有一个监控在跑（127.0.0.1:8899 被占用），本次直接退出，不算错误")
        return 0
    db = sqlite3.connect(OUT, timeout=30)
    ensure_schema(db)
    prune_expired_candidates(db, cfg.get("keep_days", 20))

    if backfill:
        since = time.time() - backfill * 3600
        marks = ",".join(["?"] * len(cfg["groups"]))
        rows = db.execute(f"select m.rowid,m.code,coalesce(g.name,'(无名)'),m.ts,m.uid,"
                          f"coalesce(p.nick,''),m.text from msg m "
                          f"left join grp g on g.code=m.code left join person p on p.uid=m.uid "
                          f"where m.ts>? and m.code in ({marks}) order by m.ts",
                          [since] + cfg["groups"]).fetchall()
        added = 0
        for rowid, code, name, ts, uid, who, text in rows:
            sig = filt.pick(code, name, ts, who, text)
            if not sig:
                continue
            db.execute("insert or ignore into cand(rowid,code,name,ts,uid,who,text,sig) "
                       "values(?,?,?,?,?,?,?,?)", (rowid, code, name, ts, uid, who, text, "/".join(sig)))
            added += 1
        db.commit()
        print(f"回灌近 {backfill} 小时：{len(rows)} 条消息 → 候选 {added} 条", flush=True)
        if fill_only:
            db.close()
            return 0

    calls, pending = db.execute("select count(*) from cand where judged=0").fetchone()[0], 0
    if once:
        added_rows, added, lag, stats = ingest(db, cfg, filt)
        calls, pending, ok, new_hits = judge_pending(db, cfg)
        write_status(db, cfg, {"cycle": "once", "added": added_rows, "cand": added, "lag": lag,
                               "model_calls": calls, "hits_added": new_hits, "ok": ok})
        db.close()
        return 0

    watcher = db_watch.DbChangeWatcher(
        watch_root, ["group_msg_fts.db", "group_msg_fts.db-wal", "group_msg_fts.db-shm",
                 "files_in_chat.db", "files_in_chat.db-wal", "files_in_chat.db-shm",
                 "nt_msg.db", "nt_msg.db-wal", "nt_msg.db-shm"]
    ).start()
    print(f"监控启动：群 {len(cfg['groups'])} 个 / 变更触发 / 兜底 {cfg['poll_seconds']}s / 过线分 {cfg['score_min']}",
          flush=True)
    first = True
    last_copy = 0.0
    last_ingest = 0.0
    last_ingest_secs = 0.0
    last_lag = None
    last_stats = {"copy": 0.0, "collector": "fts-wal+media-index+raw-wal"}
    calls = new_hits = 0
    model_ok = True
    judge_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="qq-judge")
    judge_future = None
    fetch_stop = threading.Event()
    threading.Thread(target=auto_fetch_loop, args=(fetch_stop,), daemon=True,
                     name="qq-autofetch").start()
    try:
        while True:
            t0 = time.time()
            cfg = rules.load()
            msg_media.refresh_paths()
            filt.cfg = cfg
            try:
                auto_maintenance(db, cfg)
            except Exception as exc:
                print(f"[{time.strftime('%H:%M:%S')}] 自动维护异常：{type(exc).__name__} {exc}",
                      flush=True)
            changed = watcher.consume()
            if not first and not changed:
                timeout = 1.0 if judge_future or db.execute("select 1 from cand where judged=0 limit 1").fetchone() else cfg["poll_seconds"]
                changed = watcher.wait(timeout)
            if not first and changed:
                watcher.consume()
                time.sleep(0.45)
                watcher.consume()
                wait = MIN_INGEST_INTERVAL - (time.time() - last_ingest)
                if wait > 0:
                    time.sleep(wait)
                    watcher.consume()
            due = first or changed or time.time() - t0 >= cfg["poll_seconds"]
            _funnel_refresh_once(db, cfg)
            try:
                added_rows = added = 0
                lag = None
                stats = last_stats
                if due:
                    write_status(db, cfg, {"cycle": "collecting", "added": 0, "cand": 0,
                                           "lag": last_lag, "model_calls": calls, "hits_added": 0,
                                           "collector": "fts-wal+media-index+raw-wal", "ok": model_ok})
                    ingest_started = time.time()
                    added_rows, added, lag, stats = ingest(db, cfg, filt, verbose=False)
                    last_ingest_secs = time.time() - ingest_started
                    last_copy = stats.get("copy", 0.0)
                    last_lag = lag
                    last_stats = stats
                    last_ingest = time.time()
                model_finished = bool(judge_future and judge_future.done())
                if model_finished:
                    try:
                        calls, _pending, model_ok, new_hits = judge_future.result()
                    except Exception as exc:
                        calls = new_hits = 0
                        model_ok = False
                        print(f"  模型线程异常：{type(exc).__name__} {exc}", flush=True)
                    judge_future = None
                if judge_future is None and db.execute("select 1 from cand where judged=0 limit 1").fetchone():
                    judge_future = judge_executor.submit(judge_pending_worker, dict(cfg), cfg["max_batches"])
                secs = time.time() - t0
                watch = watcher.stats()
                if due or model_finished:
                    cycle = "scoring" if judge_future else ("ok" if model_ok else "model-down")
                    write_status(db, cfg, {"cycle": cycle, "added": added_rows,
                                           "cand": added, "lag": last_lag, "model_calls": calls,
                                           "hits_added": new_hits, "collector": "fts-wal+media-index+raw-wal",
                                           "watch_mode": watch["mode"], "watch_events": watch["events"],
                                           "watch_error": watch["error"], "watch_ready": watch["ready"],
                                           "raw_error": stats.get("raw", {}).get("error", ""),
                                           "raw_skipped_groups": stats.get("raw", {}).get("skipped_groups", []),
                                           "copy_secs": last_copy,
                                           "cycle_secs": round(last_ingest_secs, 1), "ok": model_ok})
                if due or model_finished:
                    db.execute("insert or replace into runlog values(?,?,?,?,?,?,?)",
                               (int(time.time()), added_rows, added, new_hits, last_lag, secs,
                                f"模型 {calls} 批 / {watch['mode']}"))
                    db.commit()
                    now = time.strftime("%H:%M:%S")
                    print(f"[{now}] 新增 {added_rows} 候选 {added} 精品 {new_hits} 模型 {calls} 批 "
                          f"落后 {last_lag if last_lag is None else str(last_lag)+'s'} 用时 {secs:.1f}s "
                          f"监听 {watch['mode']}/{watch['events']}", flush=True)
            except Exception as exc:
                print(f"[{time.strftime('%H:%M:%S')}] 本轮异常：{type(exc).__name__} {exc}", flush=True)
                try:
                    write_status(db, cfg, {"cycle": "error", "added": added_rows, "cand": added,
                                           "lag": last_lag, "model_calls": 0, "hits_added": 0,
                                           "collector": "fts-wal+media-index+raw-wal", "ok": False,
                                           "raw_error": f"{type(exc).__name__}: {exc}"})
                except Exception:
                    pass
                time.sleep(20)
            first = False
    finally:
        fetch_stop.set()
        judge_executor.shutdown(wait=False, cancel_futures=True)
        watcher.close()
        db.close()


if __name__ == "__main__":
    sys.exit(main())
