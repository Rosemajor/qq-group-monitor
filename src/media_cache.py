"""消息流缩略图缓存： ffmpeg 按需生成，磁盘超限自动淘汰最旧文件。"""

import os
import shutil
import subprocess
import threading

import rules

MAX_BYTES = 64 * 2**20
MAX_FILES = 600
FFMPEG = shutil.which("ffmpeg") or os.environ.get("QQ_FFMPEG", "")
_LOCK = threading.Lock()
_TRIM_LOCK = threading.Lock()
_SLOTS = threading.Semaphore(2)
_KEY_LOCKS = {}


def cache_dir():
    return rules.cache_paths()["thumbs"]


def thumb_path(key):
    return os.path.join(cache_dir(), key + ".jpg")


def trim():
    with _TRIM_LOCK:
        _trim_unlocked()


def _trim_unlocked():
    folder = cache_dir()
    if not os.path.isdir(folder):
        return
    files = []
    for name in os.listdir(folder):
        if not name.endswith(".jpg"):
            continue
        path = os.path.join(folder, name)
        try:
            st = os.stat(path)
            files.append((st.st_mtime_ns, st.st_size, path))
        except OSError:
            continue
    total = sum(x[1] for x in files)
    remaining = len(files)
    for _, size, path in sorted(files):
        if total <= MAX_BYTES and remaining <= MAX_FILES:
            break
        try:
            os.remove(path)
            total -= size
            remaining -= 1
        except OSError:
            continue


def stats():
    count = total = 0
    folder = cache_dir()
    if os.path.isdir(folder):
        for name in os.listdir(folder):
            try:
                st = os.stat(os.path.join(folder, name))
                count += 1
                total += st.st_size
            except OSError:
                continue
    return {"files": count, "bytes": total, "limit_bytes": MAX_BYTES, "path": folder}


def ensure_thumb(key, source):
    if not FFMPEG:
        return None
    with _LOCK:
        entry = _KEY_LOCKS.setdefault(key, [threading.Lock(), 0])
        entry[1] += 1
        key_lock = entry[0]
    tmp = ""
    try:
        with key_lock:
            dst = thumb_path(key)
            if os.path.isfile(dst) and os.path.getsize(dst) > 0:
                os.utime(dst, None)
                return dst
            os.makedirs(cache_dir(), exist_ok=True)
            trim()
            tmp = dst + f".{os.getpid()}.{threading.get_ident()}.tmp.jpg"
            cmd = [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                   "-i", source, "-frames:v", "1", "-vf",
                   "scale=360:360:force_original_aspect_ratio=decrease", "-q:v", "5", tmp]
            with _SLOTS:
                subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                               timeout=20, check=False,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if not os.path.isfile(tmp) or os.path.getsize(tmp) == 0:
                return None
            os.replace(tmp, dst)
            trim()
            return dst
    except (OSError, subprocess.TimeoutExpired):
        return None
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
        with _LOCK:
            entry = _KEY_LOCKS.get(key)
            if entry:
                entry[1] -= 1
                if entry[1] == 0:
                    _KEY_LOCKS.pop(key, None)
