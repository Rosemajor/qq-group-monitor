"""结构粗筛：把 4 成是废话的消息挡在模型之前。

判定顺序：先丢明显垃圾，再看是否命中任一「值得看」信号。命中信号才进候选队列。
"""

import json
import os
import re
import time
from collections import defaultdict

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORK = os.path.join(PROJECT, "work")
DEFAULT = {
    "cache_dir": "",
    "qq_root": "",
    "own_uin": 0,
    "keep_days": 20,
    "groups": [],
    "long_len": 40,
    "rich_len": 25,
    "repeat_window": 1800,
    "signal_words": [
        "教程", "步骤", "流程", "方法", "思路", "方案", "提示词", "模板", "配置", "参数", "源码",
        "开源", "项目", "仓库", "发布", "更新", "版本", "修复", "补丁", "实测", "对比", "评测",
        "跑分", "数据", "部署", "安装", "脚本", "插件", "工具", "地址", "网盘", "下载", "接口",
        "api", "报错", "崩溃", "闪退", "解决", "排查", "根因", "原因", "漏洞", "风控", "封号",
        "价格", "优惠", "降价", "折扣", "免费", "白嫖", "报销", "接单", "招聘", "内推", "团购",
        "拆解", "原理", "架构", "设计", "复盘", "总结", "清单", "合集", "汇总", "技巧", "经验",
        "踩坑", "避坑", "注意", "提醒", "公告", "规则", "政策", "上线", "下架", "封禁", "限额",
    ],
    "ad_words": ["加我", "私聊我", "帮忙点", "投票", "砍价", "拼单", "求赞", "一键三连", "代刷",
                 "上分", "招代理", "招商", "日入", "月入", "躺赚", "兼职", "招学员", "优惠券领"],
    "media_marks": ["[文件]", "[合并转发]", "[分享]", "[群公告]"],
    "score_min": 62,
    "batch": 20,
    "max_batches": 40,
    "poll_seconds": 90,
    "group_rules": {},
    "notifications": {"enabled": False, "min_score": 85, "groups": [],
                      "quiet_start": 23, "quiet_end": 8},
    "comfy_server": "",
    "auto_fetch_images": False,
    "auto_fetch_interval": 3,
    "auto_fetch_since": 0,
    "score_prompt": "",
    "topics": [],
    "backup_auto": False,
    "backup_keep": 7,
    "digest_auto": False,
    "digest_hour": 9,
    "ocr_url": "",
}


def load():
    path = os.path.join(WORK, "config.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as handle:
            cfg = json.load(handle)
        merged = dict(DEFAULT)
        merged.update(cfg)
        return merged
    return dict(DEFAULT)


def normalize_cache_dir(value):
    raw = str(value or "").strip()
    if not raw:
        return WORK
    raw = os.path.expandvars(os.path.expanduser(raw))
    if not os.path.isabs(raw):
        raise ValueError("缓存目录必须是完整路径，例如 E:\\QQ消息缓存")
    return os.path.normpath(raw)


def cache_paths(cfg=None):
    cfg = cfg or load()
    root = normalize_cache_dir(cfg.get("cache_dir"))
    return {
        "root": root,
        "media": os.path.join(root, "media"),
        "thumbs": os.path.join(root, "cache", "thumbs"),
        "voice_wav": os.path.join(root, "voice_wav"),
        "uploads": os.path.join(root, "agent_uploads"),
    }


def group_options(cfg, code):
    """全局规则 + 单群覆盖；监控打分和粗筛共用同一口径。"""
    out = dict(cfg)
    overrides = (cfg.get("group_rules") or {}).get(str(code)) or {}
    for key in ("score_min", "long_len", "rich_len", "repeat_window", "signal_words", "ad_words"):
        if key in overrides:
            out[key] = overrides[key]
    return out


LINK = re.compile(r"https?://|www\.|pan\.|share\.|gitlab|github\.com|b23\.tv|t\.cn/", re.I)
CODEY = re.compile(r"```|def |class |import |pip install|npm i |docker |curl |SELECT |INSERT |git clone")
NUMS = re.compile(r"\d+(?:\.\d+)?\s*(?:元|块|M|G|T|MB|GB|w|万|%|折|fps|tok/s|秒)")


class Filter:
    def __init__(self, cfg):
        self.cfg = cfg
        self.recent = defaultdict(list)

    def _repeat(self, code, text, ts, cfg):
        seen = self.recent[code]
        seen.append((ts, text))
        del seen[:-400]
        hits = sum(1 for t, x in seen[:-1] if x == text and ts - t < cfg["repeat_window"])
        return hits

    def pick(self, code, name, ts, who, text):
        """返回 None 表示丢掉，否则返回命中的信号列表。"""
        cfg = group_options(self.cfg, code)
        text = (text or "").strip()
        if not text:
            return None
        low = text.lower()
        if any(w in low for w in cfg["ad_words"]) and not LINK.search(text):
            return None
        if self._repeat(code, text, ts, cfg) >= 2:
            return None
        signals = []
        if LINK.search(text):
            signals.append("带链接")
        if CODEY.search(text) or "\n" in text and text.count("\n") >= 2:
            signals.append("代码或多行")
        if len(text) >= cfg["long_len"]:
            signals.append(f"长文{len(text)}字")
        elif len(text) >= cfg["rich_len"] and any(w in low for w in cfg["signal_words"]):
            signals.append("长度+主题词")
        if any(mark in text for mark in ("[文件]", "[合并转发]", "[分享]", "[群公告]")):
            signals.append("文件或转发")
        if "@全体成员" in text or "[@全体成员]" in text:
            signals.append("@全体")
        if NUMS.search(text) and len(text) >= 18:
            signals.append("含具体数字")
        hit_words = [w for w in cfg["signal_words"] if w in low]
        if len(hit_words) >= 2 and len(text) >= 14:
            signals.append("主题词×" + "/".join(hit_words[:3]))
        return signals or None


if __name__ == "__main__":
    import sqlite3
    cfg = load()
    f = Filter(cfg)
    db = sqlite3.connect(os.path.join(WORK, "qqchat.sqlite"))
    since = time.time() - 30 * 86400
    marks = ",".join(["?"] * len(cfg["groups"]))
    total = kept = 0
    why = defaultdict(int)
    for code, ts, text in db.execute(
            f"select code, ts, text from msg where ts>? and code in ({marks}) order by ts",
            [since] + cfg["groups"]):
        total += 1
        sig = f.pick(code, "", ts, "", text)
        if sig:
            kept += 1
            why[sig[0].rstrip("0123456789字")] += 1
    print(f"近30天 {total} 条，进候选 {kept} 条 = {kept/max(1,total)*100:.1f}%")
    for k, v in sorted(why.items(), key=lambda x: -x[1])[:12]:
        print(f"  {k}: {v}")
    print(f"按 {(kept/30):.0f} 条/天、每批 {cfg['batch']} 条估算：模型每天约 {kept/30/cfg['batch']:.0f} 次调用")
