"""图片墙索引：把 QQ 原图目录按内容哈希去重入库，硬链接进当前缓存目录（同卷零额外占用）。

重复图片（转发、跨月重存）只留一条记录 + 一份硬链接；QQ 侧文件不动、只读。
用法：.venv\\Scripts\\python.exe src\\scan_media.py [天数，默认 90]
"""

import hashlib
import os
import sqlite3
import sys
import time

import msg_media  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(os.path.dirname(HERE), "work")
DB = os.path.join(WORK, "qqchat.sqlite")
MAX_BYTES = 60 * 2**20


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 90
    cutoff = time.time() - days * 86400
    db = sqlite3.connect(DB)
    msg_media.ensure_schema(db)
    db.execute("""create table if not exists media(
        hash text primary key, ext text, bytes integer, copies integer,
        mtime integer, src text)""")
    have = {r[0]: r[1] for r in db.execute("select hash, copies from media")}
    added = dup = skipped = 0
    roots = [root for root in msg_media.pic_roots() if os.path.isdir(root)]
    if not roots:
        print("没定位到 QQ 图片缓存目录：先设 QQ_NT_QQ_DIR 或在 work/config.json 填 qq_root", flush=True)
        return 1
    for root in roots:
        for month in sorted(os.listdir(root)):
            ori = os.path.join(root, month, "Ori")
            if not os.path.isdir(ori):
                continue
            for name in sorted(os.listdir(ori)):
                src = os.path.join(ori, name)
                if not os.path.isfile(src):
                    continue
                st = os.stat(src)
                msg_media.index_pic_file(db, src, st)
                if st.st_mtime < cutoff or st.st_size > MAX_BYTES:
                    skipped += 1
                    continue
                h = sha256(src)
                ext = os.path.splitext(name)[1].lower() or ".jpg"
                md5 = msg_media.pic_stem(name)
                if h in have:
                    db.execute("update media set copies = copies + 1, mtime = max(mtime, ?), "
                               "md5 = coalesce(nullif(md5,''), ?) where hash = ?",
                               (int(st.st_mtime), md5 or None, h))
                    have[h] += 1
                    dup += 1
                    continue
                dst_dir = os.path.join(msg_media.media_dir(), h[:2])
                os.makedirs(dst_dir, exist_ok=True)
                dst = os.path.join(dst_dir, h + ext)
                if not os.path.exists(dst):
                    try:
                        os.link(src, dst)          # 同卷硬链接：不占额外空间
                    except OSError:
                        import shutil
                        shutil.copy2(src, dst)     # 跨卷才真复制
                db.execute("""insert or replace into media(hash,ext,bytes,copies,mtime,src,md5,path)
                    values (?,?,?,?,?,?,?,?)""",
                           (h, ext, st.st_size, 1, int(st.st_mtime), src, md5 or None, dst))
                have[h] = 1
                added += 1
                if added % 200 == 0:
                    print(f"  已入库 {added} 张…", flush=True)
    db.commit()
    tot, files, nbytes = db.execute(
        "select count(*), coalesce(sum(copies),0), coalesce(sum(bytes),0) from media").fetchone()
    db.close()
    print(f"完成：新增 {added}，重复合并 {dup}，跳过(超期/超大) {skipped}")
    print(f"媒体库：唯一 {tot} 张 / 原始文件 {files} 份 / 合计 {nbytes / 2**20:.0f} MB（硬链接不重复占盘）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
