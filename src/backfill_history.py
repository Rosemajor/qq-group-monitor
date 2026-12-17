"""一次性往回补历史媒体消息：QQ 的文本索引不存纯图片/视频/语音消息，只能从原始库补进消息流。

用法（在项目根目录）：
    .venv\\Scripts\\python.exe src\\backfill_history.py            # 默认跑 30 分钟
    .venv\\Scripts\\python.exe src\\backfill_history.py 120        # 跑 120 分钟

游标存在 media_cursor（raw_hist_<群号> / raw_new_<群号>），随时中断都能续跑。
不维护原始库快照（那是常驻监控的活），避免两个进程抢着替换快照文件。
"""

import json
import os
import sqlite3
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import msg_media  # noqa: E402
import snapshot  # noqa: E402

WORK = os.path.join(os.path.dirname(msg_media.HERE), "work")
DB = os.path.join(WORK, "qqchat.sqlite")


def remaining(conn, groups):
    """用群内序号的最小/最大值估算剩余行数——count(*) 会撞上 QQ 自己的损坏页。"""
    raw = snapshot.open_enc(msg_media.RAW_DB, readonly=True)
    raw.execute("pragma query_only=on")
    total = 0
    try:
        for code in groups:
            state = conn.execute("select seq from media_cursor where source=?",
                                 (f"raw_hist_{code}",)).fetchone()
            try:
                lo, hi = raw.execute('select min("40003"), max("40003") from group_msg_table '
                                     'where "40027"=?', (code,)).fetchone()
            except msg_media.RAW_DB_ERRORS:
                continue
            if lo is None or hi is None:
                continue
            mark = state[0] if state and state[0] else hi + 1
            total += max(0, mark - lo)
    finally:
        raw.close()
    return total


def main():
    minutes = float(sys.argv[1]) if len(sys.argv) > 1 else 30.0
    cfg = json.load(open(os.path.join(WORK, "config.json"), encoding="utf-8"))
    groups = [int(g) for g in cfg.get("groups", [])]
    if not groups:
        print("work/config.json 里没有 groups，先添加监控群")
        return 1
    if not os.path.exists(msg_media.RAW_DB):
        print("还没有原始库快照，先让监控跑一轮或执行 .venv\\Scripts\\python.exe src\\snapshot.py")
        return 1
    conn = sqlite3.connect(DB, timeout=180)
    conn.execute("PRAGMA synchronous=NORMAL")
    msg_media.ensure_schema(conn)
    started = time.time()
    total = {"scanned": 0, "inserted": 0, "media": 0, "resolved": 0}
    rounds = 0
    print(f"回补 {len(groups)} 个群，预算 {minutes:.1f} 分钟；剩余待扫行数见每轮报告", flush=True)
    try:
        while time.time() - started < minutes * 60:
            stats = msg_media.sync_raw_history(conn, groups, per_group=8000,
                                               budget=8.0, history=True, refresh=False)
            rounds += 1
            for key in total:
                total[key] += stats[key]
            left = remaining(conn, groups)
            print(f"[{time.strftime('%H:%M:%S')}] 第{rounds}轮 扫描 {stats['scanned']} "
                  f"补入 {stats['inserted']} 媒体项 {stats['media']} 有图 {stats['resolved']} "
                  f"| 累计补入 {total['inserted']} | 待扫 {left}", flush=True)
            if stats["scanned"] == 0 and left == 0:
                print("全部监控群历史已补完", flush=True)
                break
            time.sleep(6)
    except KeyboardInterrupt:
        print("已中断，游标已落盘，可重新运行续跑", flush=True)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
