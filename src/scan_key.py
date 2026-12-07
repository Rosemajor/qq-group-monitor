"""只读扫描 QQ 进程内存，收集 16 位可打印字符串作为数据库密钥候选。

不注入、不写目标进程，只用 VirtualQueryEx + ReadProcessMemory。
"""

import ctypes
import json
import re
import sys
import time
from collections import Counter
from ctypes import wintypes

import psutil

kernel32 = ctypes.windll.kernel32
PROCESS_VM_READ = 0x0010
PROCESS_QUERY_INFORMATION = 0x0400
MEM_COMMIT = 0x1000
PAGE_NOACCESS = 0x01
PAGE_GUARD = 0x100
CHUNK = 4 << 20
RUN = re.compile(rb"(?<![\x21-\x7e])[\x21-\x7e]{16}(?![\x21-\x7e])")
RUN16 = re.compile(rb"(?<!([\x21-\x7e]\x00))([\x21-\x7e]\x00){16}(?![\x21-\x7e]\x00)")
RUNHEX = re.compile(rb"(?<![\x21-\x7e])([0-9a-fA-F]{32})(?![\x21-\x7e])")
# 被引号/冒号等包裹在长可打印串里的 16 位 token（例如 "db_key":"xxxxxxxx"）
RUNWIDE = re.compile(rb"[\x21-\x7e]{17,400}")
SEPARATORS = re.compile(rb"""["':,;|`\[\]{}()<>=\\]""")


class MBI(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p),
        ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", wintypes.DWORD),
        ("RegionSize", ctypes.c_size_t),
        ("State", wintypes.DWORD),
        ("Protect", wintypes.DWORD),
        ("Type", wintypes.DWORD),
    ]


def scan_pid(pid):
    handle = kernel32.OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION, False, pid)
    if not handle:
        return Counter(), f"OpenProcess 失败 err={ctypes.GetLastError()}"
    found = Counter()
    addr = 0
    mbi = MBI()
    buf = ctypes.create_string_buffer(CHUNK)
    read = ctypes.c_size_t(0)
    info = psutil.Process(pid).memory_info()
    limit = 0x7FFFFFFF0000
    while addr < limit:
        if kernel32.VirtualQueryEx(handle, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)) == 0:
            break
        size = mbi.RegionSize
        protect = mbi.Protect
        if mbi.State != MEM_COMMIT or protect == PAGE_NOACCESS or protect & PAGE_GUARD:
            addr += size
            continue
        pos = 0
        while pos < size:
            want = min(CHUNK, size - pos)
            if kernel32.ReadProcessMemory(
                handle, ctypes.c_void_p(addr + pos), buf, want, ctypes.byref(read)
            ):
                data = buf.raw[: read.value]
                for m in RUN.finditer(data):
                    tail = data[m.end()] if m.end() < len(data) else -1
                    found[m.group()] += 1
                    if tail == 0:
                        found[m.group() + b"\x00NULL"] += 0
                for m in RUN16.finditer(data):
                    found[m.group().replace(b"\x00", b"") + b"\x01U16"] += 1
                for m in RUNHEX.finditer(data):
                    found[m.group() + b"\x02HEX"] += 1
                for w in RUNWIDE.finditer(data):
                    for tok in SEPARATORS.split(w.group()):
                        if len(tok) == 16:
                            found[tok + b"\x03TOK"] += 1
            pos += want - 32 if want > 32 else want
        addr += size
    kernel32.CloseHandle(handle)
    return found, f"扫描区域至 {addr:#x}, 驻留 {info.rss >> 20} MB"


def main():
    target = sys.argv[1] if len(sys.argv) > 1 else "QQ.exe"
    pids = []
    for proc in psutil.process_iter(["name", "pid"]):
        try:
            name = (proc.info["name"] or "").lower()
            if name == target.lower():
                pids.append(proc.info["pid"])
        except psutil.Error:
            continue
    if not pids:
        print(f"没找到 {target} 进程，QQ 需要先登录运行", file=sys.stderr)
        return 2

    all_found = Counter()
    for pid in sorted(pids, key=lambda p: psutil.Process(p).memory_info().rss, reverse=True):
        t0 = time.time()
        found, note = scan_pid(pid)
        all_found.update(found)
        print(f"[pid {pid}] 候选 {len(found)} 种 / 耗时 {time.time() - t0:.1f}s / {note}", flush=True)

    null_tagged = {k[:-5] for k in all_found if k.endswith(b"\x00NULL")}
    u16 = {k[:-4] for k in all_found if k.endswith(b"\x01U16")}
    hex32 = {k[:-4] for k in all_found if k.endswith(b"\x02HEX")}
    tok = {k[:-4] for k in all_found if k.endswith(b"\x03TOK")}
    phrase = {k for k in all_found if len(k) == 16} | u16 | tok
    strict = {k for k in tok
              if any(c.isdigit() for c in k) and any(c.islower() for c in k)
              and any(c.isupper() for c in k)}
    ranked = sorted(phrase, key=lambda k: (k not in strict, k not in null_tagged, -all_found[k]))
    out = {
        "stats": {
            "passphrase": len(phrase),
            "utf16": len(u16),
            "raw_hex": len(hex32),
            "null_terminated": len(null_tagged),
            "token": len(tok),
            "token_strict": len(strict),
        },
        "passphrase_candidates": [k.decode("ascii") for k in ranked],
        "head_first": [k.decode("ascii") for k in sorted(strict)],
        "raw_hex_keys": [k.decode("ascii") for k in sorted(hex32)],
    }
    with open("work/key_candidates.json", "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False)
    print(f"口令候选 {len(phrase)}（utf16 {len(u16)} / token {len(tok)} / 高优先 {len(strict)}），"
          f"32位hex候选 {len(hex32)}，已写 work/key_candidates.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
