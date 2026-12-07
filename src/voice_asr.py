"""本机 QQ 语音转写：只读已缓存 AMR，faster-whisper 后台单队列，SHA-256 去重。"""

import hashlib
import os
import queue
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid

import msg_media
import rules

WORK = msg_media.WORK
DB = msg_media.DB
MODEL_DIR = os.path.join(WORK, "voice_models")
FFMPEG = shutil.which("ffmpeg") or os.environ.get("QQ_FFMPEG", "")
MODEL = os.environ.get("QQ_VOICE_MODEL", "small")
COMPUTE_TYPE = os.environ.get("QQ_VOICE_COMPUTE", "int8")
MAX_WAV_BYTES = 200 * 2**20
_JOBS = {}
_LOCK = threading.Lock()
_QUEUE = queue.Queue()
_MODEL_OBJ = None
_MODEL_LOCK = threading.Lock()
_THREAD = None


def cache_dir():
    return rules.cache_paths()["voice_wav"]


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def ensure_schema(conn=None):
    own = conn is None
    conn = conn or sqlite3.connect(DB, timeout=30)
    try:
        msg_media.ensure_schema(conn)
    finally:
        if own:
            conn.close()


def ensure_worker():
    global _THREAD
    if _THREAD and _THREAD.is_alive():
        return
    _THREAD = threading.Thread(target=_worker, name="qq-voice-asr", daemon=True)
    _THREAD.start()


def _get_model():
    global _MODEL_OBJ
    with _MODEL_LOCK:
        if _MODEL_OBJ is None:
            from faster_whisper import WhisperModel
            path = os.path.join(MODEL_DIR, "faster-whisper-" + MODEL)
            if not os.path.isfile(os.path.join(path, "model.bin")):
                raise RuntimeError("本地语音模型不存在，请把 faster-whisper-small 放到 work/voice_models；本工具不会联网下载")
            _MODEL_OBJ = WhisperModel(path, device="cpu", compute_type=COMPUTE_TYPE,
                                      local_files_only=True,
                                      cpu_threads=max(2, min(8, os.cpu_count() or 4)))
        return _MODEL_OBJ


def _decode_amr(path, sha):
    if not FFMPEG:
        raise RuntimeError("本机没有 ffmpeg：装到 PATH，或设环境变量 QQ_FFMPEG 指向 ffmpeg.exe")
    folder = cache_dir()
    os.makedirs(folder, exist_ok=True)
    wav = os.path.join(folder, sha + ".wav")
    if not os.path.exists(wav):
        tmp = wav + f".{uuid.uuid4().hex}.wav"
        subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", path,
                        "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", tmp],
                       check=True, timeout=120, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        os.replace(tmp, wav)
    _trim_wav_cache()
    return wav


def _trim_wav_cache():
    folder = cache_dir()
    if not os.path.isdir(folder):
        return
    files = []
    for name in os.listdir(folder):
        if not name.endswith(".wav"):
            continue
        path = os.path.join(folder, name)
        try:
            st = os.stat(path)
            files.append((st.st_mtime, st.st_size, path))
        except OSError:
            continue
    total = sum(x[1] for x in files)
    for _mtime, size, path in sorted(files):
        if total <= MAX_WAV_BYTES:
            break
        try:
            os.remove(path)
            total -= size
        except OSError:
            pass


def _update(rowid, **fields):
    fields["updated"] = int(time.time())
    db = sqlite3.connect(DB, timeout=30)
    try:
        names = ",".join(f"{key}=?" for key in fields)
        db.execute(f"update msg_voice set {names} where rowid=?", (*fields.values(), rowid))
        db.commit()
    finally:
        db.close()


def _transcribe(rowid, force=False):
    db = sqlite3.connect(DB, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        row = db.execute("select * from msg_voice where rowid=?", (rowid,)).fetchone()
        if not row or not row["path"] or not os.path.isfile(row["path"]):
            raise ValueError("本机没有这份语音的 AMR 缓存")
        sha = _sha256(row["path"])
        db.execute("update msg_voice set sha256=?,status='running' where rowid=?", (sha, rowid))
        cached = db.execute("""select text from msg_voice where sha256=? and status='done'
                               and text<>'' order by updated desc limit 1""", (sha,)).fetchone()
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
    if cached and not force:
        _update(rowid, status="done", text=cached["text"], error="")
        return
    wav = _decode_amr(row["path"], sha)
    segments, _info = _get_model().transcribe(wav, language="zh", beam_size=5,
                                             vad_filter=True, condition_on_previous_text=False)
    text = "".join(s.text.strip() for s in segments).strip()
    _update(rowid, status="done", text=text, error="")


def _worker():
    while True:
        rowid, force = _QUEUE.get()
        try:
            _transcribe(rowid, force)
        except Exception as exc:
            try:
                _update(rowid, status="error", error=f"{type(exc).__name__}: {exc}"[:800])
            except Exception as state_exc:
                print(f"语音状态写入失败：{type(state_exc).__name__}: {state_exc}", file=sys.stderr, flush=True)
        finally:
            with _LOCK:
                job = _JOBS.pop(rowid, None)
                if job:
                    job["status"] = "done"
            _QUEUE.task_done()


def transcribe(rowid, force=False):
    rowid = int(rowid)
    db = sqlite3.connect(DB, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        row = db.execute("select * from msg_voice where rowid=?", (rowid,)).fetchone()
        if not row:
            raise KeyError("消息没有关联到本机语音")
        if row["path"] and not os.path.isfile(row["path"]):
            found = msg_media.find_qq_voice(row["md5"], int(time.time()))
            if found:
                db.execute("update msg_voice set path=?,status='pending' where rowid=?", (found, rowid))
                db.commit()
                row = db.execute("select * from msg_voice where rowid=?", (rowid,)).fetchone()
        if not row["path"]:
            return {"status": "missing", "error": "本机没有可用的 AMR 缓存；不会访问 QQ 网络补下载"}
        if row["status"] == "done" and row["text"] and not force:
            return {"status": "done", "text": row["text"]}
    finally:
        db.close()
    ensure_worker()
    with _LOCK:
        if rowid not in _JOBS:
            db = sqlite3.connect(DB, timeout=30)
            try:
                db.execute("update msg_voice set status='pending',error='' where rowid=?", (rowid,))
                db.commit()
            finally:
                db.close()
            _JOBS[rowid] = {"status": "queued", "force": bool(force)}
            _QUEUE.put((rowid, bool(force)))
        job = dict(_JOBS[rowid])
    job["queued"] = _QUEUE.qsize()
    return job


def status(rowid):
    db = sqlite3.connect(DB, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        row = db.execute("select * from msg_voice where rowid=?", (int(rowid),)).fetchone()
    finally:
        db.close()
    if not row:
        return {"status": "missing", "text": "", "error": "没有这条语音记录"}
    out = dict(row)
    out["rowid"] = str(out["rowid"])
    return out


def stats():
    db = sqlite3.connect(DB, timeout=30)
    try:
        rows = db.execute("select status,count(*) from msg_voice group by status").fetchall()
        counts = {r[0]: r[1] for r in rows}
        with _LOCK:
            running = sum(1 for j in _JOBS.values() if j["status"] != "done")
        wav_bytes = 0
        folder = cache_dir()
        try:
            names = os.listdir(folder)
        except OSError:
            names = []
        for name in names:
            if not name.endswith(".wav"):
                continue
            try:
                wav_bytes += os.path.getsize(os.path.join(folder, name))
            except OSError:
                continue
        return {"total": sum(counts.values()), **counts, "active": running,
                "queued": _QUEUE.qsize(), "model": MODEL, "model_ready": _MODEL_OBJ is not None,
                "wav_cache_mb": round(wav_bytes / 2**20, 1)}
    finally:
        db.close()


def import_file(path):
    """供用户手动导入本机语音做验证/补转写，不关联 QQ 原始消息。"""
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise ValueError("语音文件不存在")
    rowid = -uuid.uuid4().int % (2**63)
    sha = _sha256(path)
    db = sqlite3.connect(DB, timeout=30)
    try:
        db.execute("""insert or replace into msg_voice(rowid,md5,path,sha256,duration,status,text,error,updated)
                      values(?,?,?,?,0,'pending','','',?)""", (rowid, "", path, sha, int(time.time())))
        db.commit()
    finally:
        db.close()
    return transcribe(rowid)


def audio_path(rowid):
    row = status(rowid)
    if row.get("status") == "missing":
        raise KeyError("语音记录不存在")
    return row.get("path") or ""


def playback_path(rowid):
    """优先返回浏览器可播放的 WAV；只做本机 ffmpeg 转码，不访问网络。"""
    row = status(rowid)
    path = row.get("path") or ""
    if not path or not os.path.isfile(path):
        raise KeyError("本机没有这份语音的音频缓存")
    if os.path.splitext(path)[1].lower() == ".amr":
        return _decode_amr(path, _sha256(path))
    return path


def attach_rows(conn, rows):
    if not rows:
        return
    ids = [int(r["rowid"]) for r in rows]
    marks = ",".join("?" for _ in ids)
    found = {}
    for r in conn.execute(f"select * from msg_voice where rowid in ({marks})", ids):
        found[str(r["rowid"])] = r
    for row in rows:
        item = found.get(str(row["rowid"]))
        row["voice"] = ({"id": str(item["rowid"]), "duration": item["duration"], "status": item["status"],
                         "text": item["text"], "error": item["error"],
                         "playable": bool(item["path"] and os.path.isfile(item["path"]))} if item else None)
