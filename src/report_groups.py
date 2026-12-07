"""从明文工作库产出「群清单 + 消息量」报告，供圈定要监控的群。

用法：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe src/report_groups.py [最近N天]
"""

import os
import sqlite3
import sys
import time

WORK = "work"
DAYS = int(sys.argv[1]) if len(sys.argv) > 1 else 90


def main():
    db = sqlite3.connect(os.path.join(WORK, "qqchat.sqlite"))
    db.row_factory = sqlite3.Row
    now = time.time()
    since = now - DAYS * 86400
    rows = db.execute("""
        select g.name, m.code,
               count(*) as total,
               sum(case when m.ts > ? then 1 else 0 end) as recent,
               count(distinct case when m.ts > ? then (m.ts+28800)/86400 end) as active_days,
               max(m.ts) as last_ts
        from msg m left join grp g on g.code = m.code
        group by m.code
        having recent > 0
        order by recent desc""", (since, since)).fetchall()

    out = []
    out.append(f"# QQ 群消息量清单（近 {DAYS} 天有发言的群）\n")
    out.append(f"生成时间：{time.strftime('%Y-%m-%d %H:%M')}  "
               f"总消息 {db.execute('select count(*) from msg').fetchone()[0]} 条，"
               f"时间跨度 {time.strftime('%Y-%m-%d', time.localtime(db.execute('select min(ts) from msg').fetchone()[0]))} 起\n")
    out.append("| # | 群名 | 群号 | 近%d天条数 | 全部条数 | 活跃天 | 日均 | 最后发言 |" % DAYS)
    out.append("|---:|---|---|---:|---:|---:|---:|---|")
    for i, r in enumerate(rows, 1):
        adays = max(1, r["active_days"] or 1)
        last = time.strftime("%m-%d %H:%M", time.localtime(r["last_ts"])) if r["last_ts"] else "-"
        name = (r["name"] or "（已退群/无名称）").replace("|", "｜").replace("\n", " ")[:34]
        out.append(f"| {i} | {name} | {r['code']} | {r['recent']} | {r['total']} "
                   f"| {r['active_days']} | {r['recent']/adays:.1f} | {last} |")
    text = "\n".join(out) + "\n"
    path = os.path.join(WORK, f"群消息量清单_近{DAYS}天.md")
    open(path, "w", encoding="utf-8").write(text)
    print(f"活跃群 {len(rows)} 个，报告已写 {path}")


if __name__ == "__main__":
    main()
