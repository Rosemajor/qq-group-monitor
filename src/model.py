"""本地模型复核：把粗筛出来的候选批量交给局域网 llama.cpp 打分。

key 只从环境变量 LLAMA_API_KEY 读，不打印、不落盘。
走局域网必须绕开系统代理（本机 fake-IP 会干扰内网请求）。
"""

import json
import os
import re
import threading
import urllib.request

BASE = os.environ.get("LLAMA_BASE", "http://127.0.0.1:8000/v1")
_KEY_CACHE = None
_KEY_LOCK = threading.Lock()


def api_key():
    """进程环境优先，其次直接读 Windows 用户环境变量；密钥不打印、不落盘。"""
    global _KEY_CACHE
    key = os.environ.get("LLAMA_API_KEY") or ""
    if key:
        return key
    with _KEY_LOCK:
        if _KEY_CACHE is not None:
            return _KEY_CACHE
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as handle:
                _KEY_CACHE = str(winreg.QueryValueEx(handle, "LLAMA_API_KEY")[0] or "")
        except OSError:
            _KEY_CACHE = ""
        return _KEY_CACHE


def _auth():
    return {"Authorization": "Bearer " + api_key()}
PROMPT_HEAD = """你是群消息价值判定器。给你同一群里按时间排列的若干条消息，逐条判断它是否值得被没盯群的人专门看一眼。

算有价值的（分数高）：可复用的教程/步骤、源码或配置片段、工具或项目发布、实测数据与结论、问题根因定位、明确的避坑提醒、价格或优惠的具体事实、有信息量的经验总结。
不算有价值的（分数低）：寒暄、玩梗、表情包、复读、单纯表态、追问、无结论的争论、AI 生成的凑字闲聊、广告刷屏。

按序号输出 JSON 数组，每项形如 {"i":序号,"score":0-100,"why":"不超过14字的理由"}。
只输出 JSON，不要解释，不要代码块。
"""


def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def models():
    req = urllib.request.Request(BASE + "/models", headers=_auth())
    with _opener().open(req, timeout=20) as resp:
        return [m["id"] for m in json.load(resp)["data"]]


def judge(items, timeout=180):
    """items: [(群名, 发送者, 文本)] -> [{i,score,why}]，顺序与入参一致。"""
    lines = []
    for n, (grp, who, text) in enumerate(items, 1):
        text = re.sub(r"\s+", " ", text or "")[:600]
        lines.append(f"{n}. [{grp}] {who}: {text}")
    body = {
        "model": os.environ.get("LLAMA_MODEL", "local-model"),
        "messages": [{"role": "user", "content": PROMPT_HEAD + "\n" + "\n".join(lines)}],
        "temperature": 0.0,
        "max_tokens": 60 * len(items) + 200,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    req = urllib.request.Request(
        BASE + "/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", **_auth()},
        method="POST")
    with _opener().open(req, timeout=timeout) as resp:
        data = json.load(resp)
    content = data["choices"][0]["message"]["content"]
    out = _parse(content, len(items))
    return out, data.get("timings") or data.get("usage")


def _parse(content, n):
    match = re.search(r"\[.*\]", content, re.S)
    if not match:
        return [{"i": i + 1, "score": 0, "why": "解析失败"} for i in range(n)]
    try:
        arr = json.loads(match.group())
    except json.JSONDecodeError:
        return [{"i": i + 1, "score": 0, "why": "解析失败"} for i in range(n)]
    by_i = {}
    for row in arr:
        if isinstance(row, dict) and str(row.get("i", "")).isdigit():
            by_i[int(row["i"])] = {"i": int(row["i"]),
                                   "score": max(0, min(100, int(row.get("score", 0) or 0))),
                                   "why": str(row.get("why", ""))[:40]}
    return [by_i.get(i + 1, {"i": i + 1, "score": 0, "why": "漏答"}) for i in range(n)]
