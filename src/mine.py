"""从已导出的历史里挖候选关键词，供制定监控规则。

排序不看纯词频（那样只会挖出「这个/不是」），而是看：
  1) 词覆盖多少个群；
  2) 含该词的消息平均长度相对全局的倍数——长消息更可能有内容；
  3) 含该词的消息里带链接/文件的比例。

用法：
  PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe src/mine.py all 30
  PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe src/mine.py 123456789,987654321 30
"""

import os
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict

WORK = "work"
# 纯虚词字：整个 n-gram 都由这些字组成就丢掉
BLACK = set("的了是我你他她它们这就都还也很不有什么怎么可以一个一下种那呢吧啊呀哦嗯哈啦嘛咯呗咋啥"
            "要会说看知道时候现在在为与或如果被把给让得地着起来回很多更少最再只别怎样上下大小多空")
SPLIT = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff]+")
LINK = re.compile(r"https?://|www\.|share\.|qun\.qq|pan\.", re.I)


def grams(text):
    out = set()
    for seg in SPLIT.split(text or ""):
        if not seg:
            continue
        if re.fullmatch(r"[0-9A-Za-z]+", seg):
            if 3 <= len(seg) <= 16 and not seg.isdigit() and not re.fullmatch(r"[a-z]+\d+", seg):
                out.add(seg.lower())
            continue
        for n in (2, 3, 4):
            for i in range(len(seg) - n + 1):
                g = seg[i:i + n]
                if not all(ch in BLACK for ch in g):
                    out.add(g)
    return out


def main():
    scope = sys.argv[1] if len(sys.argv) > 1 else "all"
    days = int(sys.argv[2]) if len(sys.argv) > 2 else 30
    since = time.time() - days * 86400
    db = sqlite3.connect(os.path.join(WORK, "qqchat.sqlite"))
    codes = None if scope == "all" else {int(x) for x in scope.split(",")}
    where = "ts > ? and text is not null and length(text) > 3"
    args = [since]
    rows = db.execute(f"select code, text from msg where {where}", args) if not codes else \
        db.execute(f"select code, text from msg where {where} and code in ({','.join('?'*len(codes))})",
                   args + sorted(codes))

    freq = Counter()
    groups = defaultdict(set)
    length_sum = Counter()
    link_cnt = Counter()
    sample = {}
    total = 0
    all_len = 0
    for code, text in rows:
        total += 1
        n = len(text)
        all_len += n
        has_link = bool(LINK.search(text))
        for g in grams(text):
            freq[g] += 1
            groups[g].add(code)
            length_sum[g] += n
            link_cnt[g] += 1 if has_link else 0
            keep = sample.get(g)
            if keep is None or 40 < n < 160 and len(keep) < 40:
                sample[g] = text
        if total % 100000 == 0:
            print(f"  已读 {total} 条", flush=True)

    base = all_len / max(1, total)
    scored = []
    for g, n in freq.items():
        gc = len(groups[g])
        if n < 20 or gc < 2 or gc > len(groups[g]) * 2:
            continue
        avg = length_sum[g] / n
        ratio = avg / base
        link_rate = link_cnt[g] / n
        score = gc * (1 + 3 * max(0.0, ratio - 1)) * (1 + 4 * link_rate) * (n ** 0.35)
        scored.append((score, g, n, gc, ratio, link_rate))
    scored.sort(reverse=True)

    lines = [f"# 关键词候选（{'全部群' if not codes else '指定群'}，近 {days} 天，{total:,} 条消息）\n",
             f"全局平均消息长度 {base:.1f} 字。",
             "",
             "`长度比` = 含该词消息的平均长度 / 全局平均；`带链接` = 含该词消息里带链接的比例。",
             "评分把「覆盖群多 + 内容长 + 常附链接」三项合起来，越高越值得进监控词表。\n",
             "| 词 | 次数 | 覆盖群 | 长度比 | 带链接 | 示例 |",
             "|---|---:|---:|---:|---:|---|"]
    for score, g, n, gc, ratio, lr in scored[:260]:
        ex = (sample[g] or "").replace("|", "｜").replace("\n", " ")[:60]
        lines.append(f"| {g} | {n} | {gc} | {ratio:.2f} | {lr:.0%} | {ex} |")
    path = os.path.join(WORK, "关键词候选.md")
    open(path, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    print(f"已写 {path}，候选 {len(scored)} 个（平均长度 {base:.1f} 字）")


if __name__ == "__main__":
    main()
