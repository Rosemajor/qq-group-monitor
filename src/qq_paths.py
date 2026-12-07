"""QQ NT 本地数据目录定位。

优先级：环境变量 QQ_NT_QQ_DIR → work/config.json 的 qq_root → 自动探测常见安装位置。
这里只负责「路径在哪」，不读取任何内容；所有实际读取都在别处按只读方式执行。
"""

import glob
import os
import string
import time

import rules

# 账号目录下的 nt_qq 里同时有 nt_db（加密库）与 nt_data（图片/语音缓存）
_SUBDIRS = ("nt_db", "nt_data")
_CACHE = {"value": "", "at": 0.0}


def _looks_like_nt_qq(path):
    return bool(path) and os.path.isdir(path) and any(
        os.path.isdir(os.path.join(path, sub)) for sub in _SUBDIRS)


def _candidate_roots():
    roots = []
    for drive in string.ascii_uppercase:
        top = drive + ":\\"
        if not os.path.isdir(top):
            continue
        roots.append(os.path.join(top, "QQ_file"))
        roots.append(os.path.join(top, "Tencent Files"))
        roots.append(os.path.join(top, "Documents", "Tencent Files"))
        roots.append(os.path.join(top, "Program Files", "Tencent Files"))
    documents = os.path.join(os.path.expanduser("~"), "Documents")
    roots.append(os.path.join(documents, "Tencent Files"))
    return roots


def detect():
    """在常见位置里找最近写入过的 nt_qq 目录；找不到返回空串。"""
    best, best_mtime = "", 0.0
    for root in _candidate_roots():
        for hit in glob.glob(os.path.join(root, "*", "nt_qq")):
            if not _looks_like_nt_qq(hit):
                continue
            try:
                mtime = max(os.stat(os.path.join(hit, sub)).st_mtime
                            for sub in _SUBDIRS if os.path.isdir(os.path.join(hit, sub)))
            except OSError:
                mtime = 0.0
            if mtime > best_mtime:
                best, best_mtime = hit, mtime
    return best


def configured_root():
    raw = str(rules.load().get("qq_root") or "").strip()
    if not raw:
        return ""
    path = os.path.normpath(os.path.expandvars(os.path.expanduser(raw)))
    return path if _looks_like_nt_qq(path) else ""


def nt_qq_dir(use_cache=True):
    if use_cache and _CACHE["value"] and time.time() - _CACHE["at"] < 300:
        return _CACHE["value"]
    env = str(os.environ.get("QQ_NT_QQ_DIR") or "").strip()
    value = ""
    if env:
        path = os.path.normpath(os.path.expandvars(os.path.expanduser(env)))
        value = path if _looks_like_nt_qq(path) else ""
    value = value or configured_root() or detect()
    _CACHE.update(value=value, at=time.time())
    return value


def reset_cache():
    _CACHE.update(value="", at=0.0)


def db_dir():
    return os.path.join(nt_qq_dir(), "nt_db") if nt_qq_dir() else ""


def data_dir():
    return os.path.join(nt_qq_dir(), "nt_data") if nt_qq_dir() else ""


def pic_dir():
    return os.path.join(data_dir(), "Pic") if data_dir() else ""


def emoji_pic_dir():
    return os.path.join(data_dir(), "Emoji", "emoji-recv") if data_dir() else ""


def ptt_dir():
    return os.path.join(data_dir(), "Ptt") if data_dir() else ""


def storage_root():
    """QQ 里相对路径的基准目录（nt_qq 上两级，例如某个自定义数据盘的账号根上层）。"""
    path = nt_qq_dir()
    return os.path.dirname(os.path.dirname(path)) if path else ""


def status():
    effective = nt_qq_dir()
    return {
        "configured": bool(rules.load().get("qq_root")),
        "env": str(os.environ.get("QQ_NT_QQ_DIR") or "").strip(),
        "config": str(rules.load().get("qq_root") or "").strip(),
        "detected": detect(),
        "effective": effective,
        "db_dir": os.path.join(effective, "nt_db") if effective else "",
        "data_dir": os.path.join(effective, "nt_data") if effective else "",
        "db_exists": bool(effective and os.path.isdir(os.path.join(effective, "nt_db"))),
        "fts_exists": bool(effective and os.path.isfile(
            os.path.join(effective, "nt_db", "group_msg_fts.db"))),
    }
