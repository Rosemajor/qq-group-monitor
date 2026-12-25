"""核心规则、消息状态、报表与语音链路的离线单元测试，不碰真实 QQ 数据库。"""

import base64
import hashlib
import json
import os
import re
import sqlite3
import struct
import sys
import tempfile
import time
import unittest
import zlib
from unittest import mock
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import comfy
import db_watch
import media_cache
import model
import monitor
import msg_media
import ocr_search
import panel
import poll_once
import qq_paths
import report_features
import rules
import snapshot
import user_features
import voice_asr

# 用例里的消息时间必须落在同步的 days 窗口内，写死绝对时间戳会在两周后自己过期
TS_RECENT = int(time.time()) - 3600


class FunnelCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = panel.FUNNEL_TOTALS_FILE
        self.old_totals = panel._FUNNEL_TOTALS
        panel.FUNNEL_TOTALS_FILE = os.path.join(self.tmp.name, "funnel.json")
        panel._FUNNEL_TOTALS = {"ts": 0.0, "groups": (), "total_all": 0, "total_watch": 0,
                                "loading": False}

    def tearDown(self):
        panel.FUNNEL_TOTALS_FILE = self.old_path
        panel._FUNNEL_TOTALS = self.old_totals
        self.tmp.cleanup()

    def test_fresh_disk_cache_avoids_expensive_count(self):
        groups = (123,)
        with open(panel.FUNNEL_TOTALS_FILE, "w", encoding="utf-8") as handle:
            json.dump({"ts": time.time(), "groups": list(groups),
                       "total_all": 100, "total_watch": 40}, handle)

        class DB:
            def execute(self, *_args):
                raise AssertionError("有新鲜缓存时不应扫描消息表")

        with mock.patch.object(panel.threading, "Thread") as thread:
            result = panel.funnel_totals(DB(), groups)
        self.assertEqual((result["total_all"], result["total_watch"], result["loading"]),
                         (100, 40, False))
        thread.assert_not_called()

    def test_missing_cache_returns_loading_without_scanning(self):
        class DB:
            def execute(self, *_args):
                raise AssertionError("无缓存时不应在面板进程里扫描消息表")

        with mock.patch.object(panel.threading, "Thread") as thread:
            result = panel.funnel_totals(DB(), (123,))
        self.assertTrue(result["loading"])
        self.assertEqual((result["total_all"], result["total_watch"]), (0, 0))
        thread.assert_not_called()


class FilterTests(unittest.TestCase):
    def test_group_override_is_used_by_filter(self):
        cfg = dict(rules.DEFAULT)
        cfg["group_rules"] = {"123": {"long_len": 5, "signal_words": ["专属"]}}
        f = rules.Filter(cfg)
        self.assertTrue(f.pick(123, "群", 1, "甲", "12345"))
        self.assertIsNone(f.pick(124, "群", 2, "甲", "12345"))
        self.assertTrue(f.pick(123, "群", 3, "甲", "这是专属内容"))

    def test_repeat_window_is_per_group(self):
        cfg = dict(rules.DEFAULT)
        cfg["repeat_window"] = 100
        cfg["group_rules"] = {"123": {"repeat_window": 0}}
        f = rules.Filter(cfg)
        text = "这是一条足够长的有效教程内容，包含具体步骤和参数配置"
        self.assertTrue(f.pick(123, "群", 1, "甲", text))
        self.assertTrue(f.pick(123, "群", 2, "甲", text))
        self.assertTrue(f.pick(124, "群", 1, "甲", text))
        self.assertTrue(f.pick(124, "群", 2, "甲", text))
        self.assertIsNone(f.pick(124, "群", 3, "甲", text))


class UserStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = sqlite3.connect(os.path.join(self.tmp.name, "chat.sqlite"))
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            create table hit(rowid integer primary key, code integer, ts integer, score integer, text text, why text);
            create table cand(rowid integer primary key, code integer, ts integer, score integer, text text, why text);
            create table msg(rowid integer primary key, code integer, ts integer);
            insert into hit values(1,123,1,90,'本地模型部署教程','有步骤');
            insert into hit values(2,123,2,10,'无关闲聊','无内容');
            insert into cand select * from hit;
            insert into msg values(1,123,1); insert into msg values(2,123,2);
        """)
        user_features.ensure_schema(self.db)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_state_roundtrip_and_validation(self):
        state = user_features.update_state(self.db, 1, {"starred": True, "is_read": 1,
                                                        "feedback": -1, "tags": "教程", "note": "备注"})
        self.assertEqual(state["starred"], 1)
        self.assertEqual(state["feedback"], -1)
        rows = user_features.attach_state(self.db, [{"rowid": 1}])
        self.assertEqual(rows[0]["tags"], "教程")
        with self.assertRaises(ValueError):
            user_features.update_state(self.db, 999, {"starred": 1})

    def test_search_helper_and_stats(self):
        user_features.update_state(self.db, 1, {"starred": 1, "feedback": 1})
        indexes = {r[0] for r in self.db.execute("select name from sqlite_master where type='index'")}
        self.assertIn("msg_code_ts", indexes)
        self.assertIn("msg_ts_code", indexes)
        # unicode61 对中文整句 token 的子串匹配不可靠，产品查询走 LIKE；
        # 这里验证 FTS 原句检索与用户反馈统计。
        query = user_features.fts_query("本地模型部署教程")
        found = self.db.execute("select rowid from hit_fts where hit_fts match ?", (query,)).fetchall()
        self.assertEqual([r[0] for r in found], [1])
        stats = user_features.feedback_stats(self.db)
        self.assertEqual(stats["starred"], 1)
        self.assertEqual(stats["useful"], 1)
        self.assertEqual(stats["unread"], 2)

    def test_batch_read_and_manual_unread_guard(self):
        self.assertEqual(user_features.mark_read(self.db, ["1", "2", "2", "bad"]), [1, 2])
        self.assertEqual(user_features.unread_stats(self.db)["unread"], 0)
        user_features.update_state(self.db, 1, {"is_read": 0})
        self.assertEqual(user_features.mark_read(self.db, [1]), [])
        state = user_features.attach_state(self.db, [{"rowid": 1}])[0]
        self.assertEqual(state["is_read"], 0)
        self.assertEqual(state["manual_unread"], 1)
        user_features.update_state(self.db, 1, {"is_read": 1})
        self.assertEqual(user_features.mark_read(self.db, [1]), [])
        self.assertEqual(user_features.unread_stats(self.db)["by_code"], {})

    def test_unread_stats_are_grouped_by_hit_code(self):
        self.db.execute("insert into hit values(3,456,3,90,'另一个群','有内容')")
        self.db.execute("insert into msg values(3,456,3)")
        stats = user_features.unread_stats(self.db)
        self.assertEqual(stats["unread"], 3)
        self.assertEqual(stats["by_code"], {123: 2, 456: 1})

    def test_schema_adds_manual_unread_to_existing_state(self):
        self.db.execute("drop table user_msg_state")
        self.db.execute("""create table user_msg_state(
            rowid integer primary key,is_read integer not null default 0,
            starred integer not null default 0,tags text not null default '',
            note text not null default '',feedback integer not null default 0,
            feedback_reason text not null default '',updated integer not null default 0)""")
        user_features.ensure_schema(self.db)
        columns = {r[1] for r in self.db.execute("pragma table_info(user_msg_state)")}
        self.assertIn("manual_unread", columns)


class CachePathTests(unittest.TestCase):
    def test_default_and_custom_cache_paths(self):
        self.assertEqual(rules.normalize_cache_dir(""), rules.WORK)
        with tempfile.TemporaryDirectory() as folder:
            custom = os.path.join(folder, "缓存")
            paths = rules.cache_paths({"cache_dir": custom})
            self.assertEqual(paths["root"], custom)
            self.assertEqual(paths["media"], os.path.join(custom, "media"))
            self.assertEqual(paths["thumbs"], os.path.join(custom, "cache", "thumbs"))
            self.assertEqual(paths["voice_wav"], os.path.join(custom, "voice_wav"))
            self.assertEqual(paths["uploads"], os.path.join(custom, "agent_uploads"))
        with self.assertRaises(ValueError):
            rules.normalize_cache_dir("relative/cache")

    def test_media_path_prefers_stored_then_current_then_legacy(self):
        with tempfile.TemporaryDirectory() as folder:
            current = os.path.join(folder, "current")
            legacy = os.path.join(folder, "legacy")
            stored = os.path.join(folder, "stored")
            value = "a" * 64
            rel = os.path.join(value[:2], value + ".jpg")
            for root in (current, legacy, stored):
                path = os.path.join(root, rel)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as handle:
                    handle.write(value.encode("ascii"))
            with mock.patch.object(msg_media, "media_dir", return_value=current), \
                    mock.patch.object(msg_media, "LEGACY_MEDIA_DIR", legacy):
                self.assertEqual(msg_media.media_file_path(value, ".jpg", os.path.join(stored, rel)),
                                 os.path.join(stored, rel))
                os.remove(os.path.join(stored, rel))
                self.assertEqual(msg_media.media_file_path(value, ".jpg", os.path.join(stored, rel)),
                                 os.path.join(current, rel))
                os.remove(os.path.join(current, rel))
                self.assertEqual(msg_media.media_file_path(value, ".jpg", ""),
                                 os.path.join(legacy, rel))

    def test_media_add_path_records_actual_cache_path(self):
        with tempfile.TemporaryDirectory() as folder:
            source = os.path.join(folder, "source.jpg")
            with open(source, "wb") as handle:
                handle.write(b"image-bytes")
            db = sqlite3.connect(":memory:")
            db.execute("""create table media(hash text primary key,ext text,bytes integer,
                copies integer,mtime integer,src text,md5 text,path text)""")
            cache = os.path.join(folder, "cache", "media")
            try:
                with mock.patch.object(msg_media, "media_dir", return_value=cache):
                    value = msg_media.media_add_path(db, source, "md5-value")
                row = db.execute("select path from media where hash=?", (value,)).fetchone()
                self.assertEqual(row[0], os.path.join(cache, value[:2], value + ".jpg"))
                self.assertTrue(os.path.isfile(row[0]))
            finally:
                db.close()

    def test_media_add_path_uses_qq_md5_without_hashing(self):
        with tempfile.TemporaryDirectory() as folder:
            source = os.path.join(folder, "source.jpg")
            with open(source, "wb") as handle:
                handle.write(b"image-bytes")
            db = sqlite3.connect(":memory:")
            db.execute("""create table media(hash text primary key,ext text,bytes integer,
                copies integer,mtime integer,src text,md5 text,path text)""")
            md5 = "a" * 32
            try:
                with mock.patch.object(msg_media, "media_dir", return_value=os.path.join(folder, "cache")), \
                        mock.patch.object(msg_media, "sha256_file", side_effect=AssertionError("不应读取整张图片")):
                    value = msg_media.media_add_path(db, source, md5)
                self.assertEqual(value, md5)
                self.assertEqual(db.execute("select md5 from media where hash=?", (value,)).fetchone()[0], md5)
            finally:
                db.close()

    def test_uploaded_image_uses_configured_cache_dir(self):
        with tempfile.TemporaryDirectory() as folder:
            db_path = os.path.join(folder, "chat.sqlite")
            db = sqlite3.connect(db_path)
            db.execute("""create table media(hash text primary key,ext text,bytes integer,
                copies integer,mtime integer,src text,md5 text,path text)""")
            db.commit()
            db.close()
            cache = os.path.join(folder, "cache", "media")
            old_db = panel.DB
            try:
                panel.DB = db_path
                with mock.patch.object(msg_media, "media_dir", return_value=cache):
                    value = panel.media_add_bytes(b"uploaded-image", ".jpg")
                path = os.path.join(cache, value[:2], value + ".jpg")
                self.assertTrue(os.path.isfile(path))
                db = sqlite3.connect(db_path)
                try:
                    self.assertEqual(db.execute("select path from media where hash=?", (value,)).fetchone()[0], path)
                finally:
                    db.close()
            finally:
                panel.DB = old_db

    def test_thumbnail_path_uses_configured_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            with mock.patch.object(rules, "cache_paths", return_value={"thumbs": folder}):
                self.assertEqual(media_cache.thumb_path("abc"), os.path.join(folder, "abc.jpg"))

    def test_save_config_validates_and_creates_cache_dir(self):
        with tempfile.TemporaryDirectory() as folder:
            cfg_path = os.path.join(folder, "config.json")
            cache = os.path.join(folder, "new cache")
            old_cfg = panel.CFG
            try:
                panel.CFG = cfg_path
                result = panel.save_cfg({"cache_dir": cache})
                self.assertTrue(result["ok"], result)
                self.assertTrue(os.path.isdir(cache))
                with open(cfg_path, encoding="utf-8") as handle:
                    saved = json.load(handle)
                self.assertEqual(saved["cache_dir"], cache)
                bad = panel.save_cfg({"cache_dir": "relative/path"})
                self.assertFalse(bad["ok"])
                self.assertIn("完整路径", bad["error"])
            finally:
                panel.CFG = old_cfg

    def test_save_config_validates_comfy_server(self):
        with tempfile.TemporaryDirectory() as folder:
            old_cfg, old_work = panel.CFG, rules.WORK
            try:
                panel.CFG = os.path.join(folder, "config.json")
                rules.WORK = folder
                ok = panel.save_cfg({"comfy_server": " http://127.0.0.1:8188/ "})
                self.assertTrue(ok["ok"], ok)
                self.assertEqual(ok["cfg"]["comfy_server"], "http://127.0.0.1:8188")
                with open(panel.CFG, encoding="utf-8") as handle:
                    self.assertEqual(json.load(handle)["comfy_server"], "http://127.0.0.1:8188")
                bad = panel.save_cfg({"comfy_server": "127.0.0.1:8188"})
                self.assertFalse(bad["ok"])
                self.assertIn("http://", bad["error"])
                self.assertFalse(panel.save_cfg({"comfy_server": 123})["ok"])
                cleared = panel.save_cfg({"comfy_server": ""})
                self.assertTrue(cleared["ok"], cleared)
                self.assertEqual(cleared["cfg"]["comfy_server"], "")
            finally:
                panel.CFG, rules.WORK = old_cfg, old_work


class ModelKeyTests(unittest.TestCase):
    def test_user_key_is_read_once_and_cached(self):
        handle = mock.MagicMock()
        handle.__enter__.return_value = handle
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(model, "_KEY_CACHE", None), \
                mock.patch("winreg.OpenKey", return_value=handle) as open_key, \
                mock.patch("winreg.QueryValueEx", return_value=("test-key", 1)) as query:
            self.assertEqual(model.api_key(), "test-key")
            self.assertEqual(model.api_key(), "test-key")
        open_key.assert_called_once()
        query.assert_called_once()


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            create table hit(rowid integer primary key,code integer,name text,ts integer,who text,
                             text text,score integer,why text,sig text);
            create table user_msg_state(rowid integer primary key,is_read integer,starred integer,
                             tags text,note text,feedback integer,feedback_reason text,updated integer);
            create table msg_voice(rowid integer primary key,md5 text,duration integer,status text,
                             text text,error text,updated integer);
            insert into hit values(7712083183691671552,1,'测试群',strftime('%s','now'),'甲',
                             '这是一条完整的本地模型部署教程，包含安装步骤和配置参数',90,'有步骤','教程');
            insert into hit values(7712083183691671553,1,'测试群',strftime('%s','now'),'乙',
                             '这是一条完整的本地模型部署教程，包含安装步骤和配置参数',88,'相似转发','教程');
            insert into hit values(3,2,'别的群',strftime('%s','now'),'丙','今天中午吃什么',40,'闲聊','');
            insert into user_msg_state values(7712083183691671552,1,1,'教程','重点',1,'',0);
        """)

    def tearDown(self):
        self.db.close()

    def test_export_keeps_large_rowid(self):
        body, _ctype, ext = report_features.export_rows(self.db, 7, 0, 0, "csv")
        self.assertEqual(ext, "csv")
        self.assertIn("7712083183691671552", body)
        self.assertIn("重点", body)

    def test_export_escapes_csv_formulas(self):
        self.db.execute("insert into hit values(4,1,'测试群',strftime('%s','now'),'丙','=SUM(A1:A2)',90,'公式','')")
        self.db.execute("insert into user_msg_state values(4,0,0,'','+危险备注',0,'',0)")
        body, _ctype, _ext = report_features.export_rows(self.db, 7, 0, 0, "csv")
        self.assertIn("'=SUM(A1:A2)", body)
        self.assertIn("'+危险备注", body)

    def test_backup_provider_removes_secret(self):
        clean = panel.backup_provider({"id": "local", "key": "secret-value", "local_key": True,
                                       "base": "http://127.0.0.1:8000/v1"})
        self.assertNotIn("key", clean)
        self.assertTrue(clean["local_key"])
        self.assertNotIn("secret-value", clean.values())

    def test_digest_and_backup(self):
        text, rows = report_features.digest_markdown(self.db, 24)
        self.assertEqual(len(rows), 3)
        self.assertIn("按群汇总", text)
        data = report_features.backup_state(self.db)
        self.assertEqual(data["message_state"][0]["rowid"], "7712083183691671552")

    def test_similar_cluster(self):
        data = report_features.similar_messages(self.db, 7, 0.72)
        self.assertGreaterEqual(len(data["clusters"]), 1)
        self.assertEqual(data["clusters"][0]["count"], 2)
        self.assertIsInstance(data["clusters"][0]["messages"][0]["rowid"], str)


class VoiceParseTests(unittest.TestCase):
    @staticmethod
    def _varint(n):
        out = bytearray()
        while n >= 128:
            out.append((n & 127) | 128)
            n >>= 7
        out.append(n)
        return bytes(out)

    @classmethod
    def _field(cls, num, data):
        return cls._varint((num << 3) | 2) + cls._varint(len(data)) + data

    def test_forward_xml_name_and_duration(self):
        xml = b'<msg m_fileName="0061CE05-0E7B-4047-B2FB-4A786140FED1"><title>[voice] 55&quot;</title></msg>'
        elem = self._varint(45002 << 3) + self._varint(16) + self._field(48602, xml)
        blob = self._field(40800, elem)
        item = msg_media.parse_voice_forward("[语音] 55\"", blob)
        self.assertEqual(item["md5"], "0061ce050e7b4047b2fb4a786140fed1")
        self.assertEqual(item["duration"], 55)

    def test_type1_embedded_voice_text(self):
        text = "[语音]这是一段示例语音文本。"
        elem = self._varint(45002 << 3) + self._varint(1) + self._field(45101, text.encode("utf-8"))
        items = msg_media.parse_elements(self._field(40800, elem))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["kind"], "voice_text")
        self.assertEqual(items[0]["text"], "这是一段示例语音文本。")
        numeric = "[语音]2026年本地模型部署"
        elem = self._varint(45002 << 3) + self._varint(1) + self._field(45101, numeric.encode("utf-8"))
        self.assertEqual(msg_media.parse_elements(self._field(40800, elem))[0]["text"], "2026年本地模型部署")

    def test_embedded_text_is_saved_as_done(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript("create table msg(rowid integer primary key, text text); insert into msg values(1,'[语音]这是一段示例语音文本。'); create table media(md5 text);")
        text = "[语音]这是一段示例语音文本。"
        elem = self._varint(45002 << 3) + self._varint(1) + self._field(45101, text.encode("utf-8"))
        blob = self._field(40800, elem)

        class Raw:
            def execute(self, _sql, _args):
                class Cur:
                    def fetchall(self):
                        return [(99, blob)]
                return Cur()

        try:
            msg_media.ensure_schema(db)
            stats = msg_media._sync_mappings(db, [(1, 99, 1, text)], Raw())
            self.assertEqual(stats["matched"], 1)
            voice = db.execute("select status,text,path from msg_voice where rowid=1").fetchone()
            self.assertEqual(voice["status"], "done")
            self.assertEqual(voice["text"], "这是一段示例语音文本。")
            self.assertEqual(voice["path"], "")
        finally:
            db.close()

    def test_voice_attachment_accepts_string_rowid(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript("create table msg(rowid integer primary key); create table media(md5 text);")
        try:
            voice_asr.ensure_schema(db)
            db.execute("""insert into msg_voice(rowid,status,text,error,updated)
                          values(7712083183691671552,'done','内嵌语音文本','',0)""")
            rows = [{"rowid": "7712083183691671552"}]
            voice_asr.attach_rows(db, rows)
            self.assertEqual(rows[0]["voice"]["text"], "内嵌语音文本")
            self.assertFalse(rows[0]["voice"]["playable"])
            self.assertEqual(rows[0]["voice"]["id"], "7712083183691671552")
        finally:
            db.close()

    def test_voice_update_sql_roundtrip(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "voice.sqlite")
            db = sqlite3.connect(path)
            db.execute("""create table msg_voice(rowid integer primary key,status text,
                          text text,error text,updated integer)""")
            db.execute("insert into msg_voice values(1,'pending','','',0)")
            db.commit()
            db.close()
            old_db = voice_asr.DB
            try:
                voice_asr.DB = path
                voice_asr._update(1, status="done", text="识别文本", error="")
            finally:
                voice_asr.DB = old_db
            db = sqlite3.connect(path)
            row = db.execute("select status,text,error,updated from msg_voice where rowid=1").fetchone()
            db.close()
            self.assertEqual(row[0], "done")
            self.assertEqual(row[1], "识别文本")
            self.assertEqual(row[2], "")
            self.assertGreater(row[3], 0)

    def test_wav_cache_removes_oldest_over_limit(self):
        with tempfile.TemporaryDirectory() as folder:
            old = os.path.join(folder, "old.wav")
            new = os.path.join(folder, "new.wav")
            for path in (old, new):
                with open(path, "wb") as f:
                    f.write(b"x" * 1000)
            os.utime(old, (100, 100))
            os.utime(new, (200, 200))
            with mock.patch.object(voice_asr, "cache_dir", return_value=folder), \
                    mock.patch.object(voice_asr, "MAX_WAV_BYTES", 1500):
                voice_asr._trim_wav_cache()
            self.assertFalse(os.path.exists(old))
            self.assertTrue(os.path.exists(new))


class MediaMappingTests(unittest.TestCase):
    def test_raw_group_skips_sqlcipher_memory_error_row(self):
        class Cur:
            def __init__(self, rows):
                self.rows = rows

            def fetchall(self):
                return self.rows

            def fetchone(self):
                return self.rows[0] if self.rows else None

        class Raw:
            def execute(self, sql, args=()):
                if '"40800"' in sql and 'limit ?' in sql:
                    raise sqlite3.DatabaseError("坏页")
                if 'select "40001" from group_msg_table' in sql:
                    return Cur([(1,), (2,)])
                if args[0] == 1:
                    raise MemoryError()
                return Cur([(2, 123, 1, 0, 0, "u", b"blob")])

        self.assertEqual(msg_media._raw_group_rows(Raw(), 123, 10), [(2, 123, 1, 0, 0, "u", b"blob")])

    def test_nested_image_segment_keeps_local_path(self):
        def varint(n):
            out = bytearray()
            while n >= 128:
                out.append((n & 127) | 128)
                n >>= 7
            out.append(n)
            return bytes(out)

        def field(num, data):
            return varint((num << 3) | 2) + varint(len(data)) + data

        md5 = bytes.fromhex("660d8bd0e2085de42016d85053ba59b4")
        image = b"".join([
            varint(45002 << 3) + varint(2),
            field(45402, b"660D8BD0E2085DE42016D85053BA59B4.jpg"),
            field(45406, md5),
            field(45812, b"C:\\QQ\\nt_data\\Pic\\pic.jpg"),
        ])
        blob = field(40800, field(48602, image))
        item = msg_media.parse_elements(blob)[0]
        self.assertEqual(item["kind"], "image")
        self.assertEqual(item["md5"], md5.hex())
        self.assertEqual(item["path"], "C:\\QQ\\nt_data\\Pic\\pic.jpg")
        self.assertEqual(msg_media.message_text(blob), "[图片]")
        self.assertEqual(msg_media.message_text(None), "")

    def test_raw_media_message_is_added_when_fts_misses_it(self):
        def varint(n):
            out = bytearray()
            while n >= 128:
                out.append((n & 127) | 128)
                n >>= 7
            out.append(n)
            return bytes(out)

        def field(num, data):
            return varint((num << 3) | 2) + varint(len(data)) + data

        image = varint(45002 << 3) + varint(2) + field(45402, b"cached.jpg")
        blob = field(40800, image)
        mid = 7712523966007727537
        db = sqlite3.connect(":memory:")
        db.execute("""create table msg(rowid integer primary key,code integer,ts integer,uid text,
            sender text,kind integer,sub integer,text text,extra text,srcid integer)""")
        db.execute("create table media(md5 text)")

        class Cur:
            def fetchall(self):
                return [(mid, 123, TS_RECENT, 2, 0, "u", blob)]

        class Raw:
            def execute(self, _sql, _args=None):
                if _args and _args[0] == 999:
                    raise sqlite3.DatabaseError("malformed")
                return Cur()

            def close(self):
                pass

        try:
            with mock.patch.object(msg_media, "sync_raw_snapshot", return_value=True), \
                    mock.patch("snapshot.open_enc", return_value=Raw()), \
                    mock.patch.object(msg_media, "_sync_mappings", return_value={"matched": 1, "media": 1, "resolved": 1}):
                stats = msg_media.sync_raw_messages(db, [123, 999], per_group=10, days=14)
            self.assertEqual(stats["inserted"], 1)
            self.assertEqual(stats["skipped_groups"], [999])
            self.assertEqual(stats["rowids"], [mid])
            row = db.execute("select srcid,text from msg where rowid=?", (mid,)).fetchone()
            self.assertEqual(row, (mid, "[图片]"))
        finally:
            db.close()

    def test_raw_history_backfills_media_messages_missing_from_fts(self):
        def varint(n):
            out = bytearray()
            while n >= 128:
                out.append((n & 127) | 128)
                n >>= 7
            out.append(n)
            return bytes(out)

        def field(num, data):
            return varint((num << 3) | 2) + varint(len(data)) + data

        image = varint(45002 << 3) + varint(2) + field(45402, b"cached.jpg")
        blob = field(40800, image)
        mid = 7712523966007727540
        db = sqlite3.connect(":memory:")
        db.execute("""create table msg(rowid integer primary key,code integer,ts integer,uid text,
            sender text,kind integer,sub integer,text text,extra text,srcid integer)""")
        db.execute("create table media(md5 text)")

        class Cur:
            def __init__(self, rows):
                self.rows = rows

            def fetchall(self):
                return self.rows

            def fetchone(self):
                return (644736,)

        class Raw:
            def __init__(self):
                self.rows = [(mid, TS_RECENT, 2, 0, "u", blob, 644700)]

            def execute(self, _sql, _args=None):
                if 'max("40003")' in _sql:
                    return Cur(None)
                return Cur([] if " asc " in _sql else self.rows)

            def close(self):
                pass

        try:
            with mock.patch.object(msg_media, "sync_raw_snapshot", return_value=True), \
                    mock.patch("snapshot.open_enc", return_value=Raw()), \
                    mock.patch.object(msg_media, "RAW_DB", __file__), \
                    mock.patch.object(msg_media, "_sync_mappings", return_value={
                        "media": 1, "resolved": 1, "processed": [mid], "deferred": False}):
                stats = msg_media.sync_raw_history(db, [123], per_group=10, budget=5.0)
            self.assertEqual(stats["inserted"], 1)
            self.assertEqual(stats["scanned"], 1)
            row = db.execute("select srcid,text from msg where rowid=?", (mid,)).fetchone()
            self.assertEqual(row, (mid, "[图片]"))
            cursor = db.execute("select seq from media_cursor where source='raw_hist_123'").fetchone()
            self.assertEqual(cursor, (644700,))
        finally:
            db.close()

    def test_raw_history_skips_messages_already_in_stream(self):
        def varint(n):
            out = bytearray()
            while n >= 128:
                out.append((n & 127) | 128)
                n >>= 7
            out.append(n)
            return bytes(out)

        def field(num, data):
            return varint((num << 3) | 2) + varint(len(data)) + data

        image = varint(45002 << 3) + varint(2) + field(45402, b"mixed.jpg")
        text_el = varint(45002 << 3) + varint(1) + field(45101, b"mixed")
        blob = field(40800, text_el) + field(40800, image)
        mid = 7712523966007727541
        db = sqlite3.connect(":memory:")
        db.execute("""create table msg(rowid integer primary key,code integer,ts integer,uid text,
            sender text,kind integer,sub integer,text text,extra text,srcid integer)""")
        db.execute(f"insert into msg values(55,123,{TS_RECENT},'u','',2,1,'mixed','',NULL)")
        db.execute("create table media(md5 text)")

        class Cur:
            def __init__(self, rows):
                self.rows = rows

            def fetchall(self):
                return self.rows

            def fetchone(self):
                return (644736,)

        class Raw:
            def execute(self, _sql, _args=None):
                if 'max("40003")' in _sql:
                    return Cur(None)
                return Cur([] if " asc " in _sql
                           else [(mid, TS_RECENT, 2, 1, "u", blob, 644700)])

            def close(self):
                pass

        try:
            with mock.patch.object(msg_media, "sync_raw_snapshot", return_value=True), \
                    mock.patch("snapshot.open_enc", return_value=Raw()), \
                    mock.patch.object(msg_media, "RAW_DB", __file__), \
                    mock.patch.object(msg_media, "_sync_mappings", return_value={
                        "media": 1, "resolved": 0, "processed": [55], "deferred": False}) as sync:
                stats = msg_media.sync_raw_history(db, [123], per_group=10, budget=5.0)
            self.assertEqual(stats["inserted"], 0)
            self.assertEqual(db.execute("select count(*) from msg").fetchone()[0], 1)
            self.assertEqual(sync.call_args.args[1][0][0], 55)
        finally:
            db.close()

    def test_raw_history_new_cursor_starts_near_tip(self):
        db = sqlite3.connect(":memory:")
        db.execute("""create table msg(rowid integer primary key,code integer,ts integer,uid text,
            sender text,kind integer,sub integer,text text,extra text,srcid integer)""")
        db.execute("create table media(md5 text)")

        class Cur:
            def fetchall(self):
                return []

            def fetchone(self):
                return (617554,)

        class Raw:
            def execute(self, _sql, _args=None):
                return Cur()

            def close(self):
                pass

        try:
            with mock.patch.object(msg_media, "sync_raw_snapshot", return_value=True), \
                    mock.patch("snapshot.open_enc", return_value=Raw()), \
                    mock.patch.object(msg_media, "RAW_DB", __file__):
                msg_media.sync_raw_history(db, [123], per_group=10, budget=5.0)
            new = db.execute("select seq from media_cursor where source='raw_new_123'").fetchone()
            # 起点必须落在最新附近（tip-lookback），否则回补开始后新增的图片消息永远追不到
            self.assertIsNotNone(new)
            self.assertEqual(new[0], 617554 - msg_media.RAW_NEW_LOOKBACK)
        finally:
            db.close()

    def test_existing_text_message_gets_missing_raw_media(self):
        def varint(n):
            out = bytearray()
            while n >= 128:
                out.append((n & 127) | 128)
                n >>= 7
            out.append(n)
            return bytes(out)

        def field(num, data):
            return varint((num << 3) | 2) + varint(len(data)) + data

        image = varint(45002 << 3) + varint(2) + field(45402, b"mixed.jpg")
        blob = field(40800, field(45101, b"mixed") + image)
        mid = 7712523966007727538
        db = sqlite3.connect(":memory:")
        db.execute("""create table msg(rowid integer primary key,code integer,ts integer,uid text,
            sender text,kind integer,sub integer,text text,extra text,srcid integer)""")
        db.execute("""insert into msg values(55,123,?,'u','',2,1,'文字说明','',?)""",
                   (int(time.time()), mid))
        db.execute("create table media(md5 text)")

        class Cur:
            def fetchall(self):
                return [(mid, 123, int(time.time()), 2, 1, "u", blob)]

        class Raw:
            def execute(self, _sql, _args=None):
                return Cur()

            def close(self):
                pass

        try:
            with mock.patch.object(msg_media, "sync_raw_snapshot", return_value=True), \
                    mock.patch("snapshot.open_enc", return_value=Raw()), \
                    mock.patch.object(msg_media, "_sync_mappings", return_value={
                        "matched": 1, "media": 1, "resolved": 0}) as sync:
                stats = msg_media.sync_raw_messages(db, [123], per_group=10, days=14)
            self.assertEqual(stats["inserted"], 0)
            self.assertEqual(stats["rowids"], [55])
            mappings = sync.call_args.args[1]
            self.assertEqual(mappings[0][:3], (55, mid, mappings[0][2]))
            self.assertIn("[图片]", mappings[0][3])
        finally:
            db.close()

    def test_known_media_mapping_bypasses_broken_group_index(self):
        mid = 7712523966007727539
        db = sqlite3.connect(":memory:")
        db.execute("""create table msg(rowid integer primary key,code integer,ts integer,uid text,
            sender text,kind integer,sub integer,text text,extra text,srcid integer)""")
        db.execute("insert into msg values(55,123,?,'u','',2,0,'[图片]','',?)",
                   (int(time.time()), mid))
        db.execute("create table media(md5 text)")

        class Raw:
            def execute(self, sql, args=()):
                if sql == "pragma query_only=on":
                    return None
                raise AssertionError("不应扫描损坏的群索引")

            def close(self):
                pass

        try:
            with mock.patch.object(msg_media, "sync_raw_snapshot", return_value=True), \
                    mock.patch("snapshot.open_enc", return_value=Raw()), \
                    mock.patch.object(msg_media, "_sync_mappings", return_value={
                        "matched": 1, "media": 1, "resolved": 0}) as sync:
                stats = msg_media.sync_raw_messages(db, [123], scan_history=False)
            self.assertEqual(stats["rowids"], [55])
            self.assertEqual(sync.call_args.args[1][0][:3], (55, mid, sync.call_args.args[1][0][2]))
        finally:
            db.close()

    def test_find_qq_image_checks_adjacent_month_and_emoji_cache(self):
        with tempfile.TemporaryDirectory() as folder:
            emoji_root = os.path.join(folder, "emoji-recv")
            month_dir = os.path.join(emoji_root, "2026-11", "Ori")
            os.makedirs(month_dir)
            path = os.path.join(month_dir, "4e253301c2836c750816ad86680ec72b.jpg")
            with open(path, "wb") as handle:
                handle.write(b"jpeg-data")
            ts = time.mktime((2026, 12, 1, 0, 30, 0, 0, 0, -1))
            with mock.patch.object(msg_media, "PIC", os.path.join(folder, "pic")), \
                    mock.patch.object(msg_media, "EMOJI_PIC", emoji_root):
                self.assertEqual(msg_media.find_qq_image(
                    "4e253301c2836c750816ad86680ec72b", "x.jpg", ts), path)

    def test_resolve_image_uses_safe_local_path(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "cached.jpg")
            with open(path, "wb") as f:
                f.write(b"jpeg-data")
            db = sqlite3.connect(":memory:")
            db.execute("""create table media(
                hash text primary key, ext text, bytes integer, copies integer,
                mtime integer, src text, md5 text, path text)""")
            try:
                with mock.patch.object(msg_media, "PIC", folder), \
                        mock.patch.object(msg_media, "media_dir", return_value=os.path.join(folder, "media")):
                    found = msg_media.resolve_image(db, "", "cached.jpg", 0, path)
                    self.assertTrue(found)
                    self.assertEqual(db.execute("select src from media where hash=?", (found,)).fetchone()[0], os.path.realpath(path))
                    self.assertIsNone(msg_media.resolve_image(db, "", "x", 0, os.path.join(folder, "..", "outside.jpg")))
            finally:
                db.close()

    def test_resolve_image_matches_sender_filename_via_index(self):
        with tempfile.TemporaryDirectory() as folder:
            pic_root = os.path.join(folder, "Pic")
            month = os.path.join(pic_root, "2025-04", "Ori")
            os.makedirs(month)
            stored = os.path.join(month, "55f3faf3709f3e3de286468abf480d0d.jpg")
            with open(stored, "wb") as handle:
                handle.write(b"jpeg-payload" * 30)
            db = sqlite3.connect(":memory:")
            try:
                db.executescript("create table msg(rowid integer primary key, ts integer);"
                                 "create table media(hash text primary key, ext text, bytes integer,"
                                 " copies integer, mtime integer, src text);")
                msg_media.ensure_schema(db)
                with mock.patch.object(msg_media, "PIC", pic_root), \
                        mock.patch.object(msg_media, "EMOJI_PIC", os.path.join(folder, "emoji")), \
                        mock.patch.object(msg_media, "media_dir", return_value=os.path.join(folder, "cache")):
                    msg_media.index_pic_tree(db)
                    found = msg_media.resolve_image(
                        db, "d57f379678cf33d49481048d5ffca64e", "55F3FAF3709F3E3DE286468ABF480D0D.jpg", 0)
                    self.assertIsNotNone(found)
                    self.assertEqual(db.execute("select md5 from media where hash=?", (found,)).fetchone()[0],
                                     "d57f379678cf33d49481048d5ffca64e")
            finally:
                db.close()

    def test_resolve_image_falls_back_to_content_md5(self):
        with tempfile.TemporaryDirectory() as folder:
            pic_root = os.path.join(folder, "Pic")
            month = os.path.join(pic_root, "2026-10", "Ori")
            os.makedirs(month)
            body = b"re-encoded-emoji-bytes" * 120
            digest = hashlib.md5(body).hexdigest()
            with open(os.path.join(month, "127bc8a200094e539fe9c596c8714140.jpg"), "wb") as handle:
                handle.write(body)
            db = sqlite3.connect(":memory:")
            try:
                db.executescript("create table msg(rowid integer primary key, ts integer);"
                                 "create table media(hash text primary key, ext text, bytes integer,"
                                 " copies integer, mtime integer, src text);")
                msg_media.ensure_schema(db)
                with mock.patch.object(msg_media, "PIC", pic_root), \
                        mock.patch.object(msg_media, "EMOJI_PIC", os.path.join(folder, "emoji")), \
                        mock.patch.object(msg_media, "media_dir", return_value=os.path.join(folder, "cache")):
                    msg_media.index_pic_tree(db)
                    self.assertIsNotNone(msg_media.resolve_image(db, digest, "OTHERNAME.jpg", 0, size=len(body)))
                    self.assertIsNone(msg_media.resolve_image(db, "f" * 32, "OTHERNAME.jpg", 0, size=len(body)))
            finally:
                db.close()

    def test_relink_media_points_old_rows_back_to_cached_bytes(self):
        with tempfile.TemporaryDirectory() as folder:
            src_dir = os.path.join(folder, "cache_src")
            os.makedirs(src_dir)
            src = os.path.join(src_dir, "aabbccddaabbccddaabbccddaabbccdd.png")
            with open(src, "wb") as handle:
                handle.write(b"png-bytes" * 40)
            digest = hashlib.md5(b"png-bytes" * 40).hexdigest()
            db = sqlite3.connect(":memory:")
            try:
                db.executescript("create table msg(rowid integer primary key, ts integer);"
                                 "create table media(hash text primary key, ext text, bytes integer,"
                                 " copies integer, mtime integer, src text, md5 text, path text);")
                msg_media.ensure_schema(db)
                db.execute("insert into media(hash,ext,bytes,copies,mtime,src,md5,path) values(?,'.png',0,1,0,?,?,'')",
                           (digest, src, digest))
                db.execute("insert into pic_index(md5,path,mtime,bytes,ext,quality) values(?,?,?,?,?,?)",
                           (digest.lower(), src, 0, 360, ".png", 4))
                with mock.patch.object(msg_media, "media_dir", return_value=os.path.join(folder, "cache")), \
                        mock.patch.object(msg_media, "PIC", os.path.join(folder, "pic")), \
                        mock.patch.object(msg_media, "EMOJI_PIC", os.path.join(folder, "emoji")):
                    stats = msg_media.relink_media(db, force=True)
                self.assertEqual(stats["relinked"], 1)
                stored = db.execute("select path, bytes from media where hash=?", (digest,)).fetchone()
                self.assertTrue(stored[0] and os.path.isfile(stored[0]))
                self.assertEqual(stored[1], 360)
            finally:
                db.close()

    def test_resolve_backlog_walks_pending_once_per_cooldown(self):
        with tempfile.TemporaryDirectory() as folder:
            db = sqlite3.connect(":memory:")
            try:
                db.executescript("create table msg(rowid integer primary key, ts integer, srcid integer);"
                                 "create table media(hash text primary key, ext text, bytes integer,"
                                 " copies integer, mtime integer, src text);")
                msg_media.ensure_schema(db)
                now = int(time.time())
                db.execute("insert into msg values(1,?,10)", (now,))
                db.execute("""insert into msg_media(rowid,idx,kind,name,md5,sha1,bytes,width,height,hash)
                    values(1,0,'image','A.jpg','aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','',100,0,0,null)""")
                with mock.patch.object(msg_media, "PIC", os.path.join(folder, "pic")), \
                        mock.patch.object(msg_media, "EMOJI_PIC", os.path.join(folder, "emoji")), \
                        mock.patch.object(msg_media, "index_pic_tree",
                                          return_value={"named": 0, "visited": 0, "complete": True, "secs": 0}):
                    self.assertEqual(msg_media.resolve_backlog(db)["pending"], 1)
                    self.assertEqual(msg_media.resolve_backlog(db)["pending"], 0)
                    db.execute("delete from media_retry")
                    self.assertEqual(msg_media.resolve_backlog(db, every=0)["pending"], 1)
            finally:
                db.close()

    def test_image_markers_create_placeholders_without_raw_media(self):
        def varint(n):
            out = bytearray()
            while n >= 128:
                out.append((n & 127) | 128)
                n >>= 7
            out.append(n)
            return bytes(out)

        def field(num, data):
            return varint((num << 3) | 2) + varint(len(data)) + data

        text = "[图片][图片]"
        elem = varint(45002 << 3) + varint(1) + field(45101, text.encode("utf-8"))
        blob = field(40800, elem)

        class Raw:
            def execute(self, _sql, _args):
                class Cur:
                    def fetchall(self):
                        return [(99, blob)]
                return Cur()

        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript("create table msg(rowid integer primary key, text text); insert into msg values(1,'[图片][图片]'); create table media(md5 text);")
        try:
            msg_media.ensure_schema(db)
            db.execute("""insert into msg_media(rowid,idx,kind,name,md5,sha1,bytes,width,height,hash)
                values(1,9,'file','keep.pdf','','',10,0,0,null)""")
            stats = msg_media._sync_mappings(db, [(1, 99, 1, text)], Raw())
            rows = db.execute("select kind,md5,hash from msg_media order by idx").fetchall()
            self.assertEqual(stats["media"], 2)
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[-1]["kind"], "file")
            self.assertTrue(all(r["kind"] == "image" and not r["md5"] and r["hash"] is None for r in rows[:-1]))
        finally:
            db.close()


    def _fetch_db(self, digest, size, existing_hash=None):
        db = sqlite3.connect(":memory:")
        db.executescript("create table msg(rowid integer primary key, ts integer, srcid integer);"
                         "create table media(hash text primary key, ext text, bytes integer,"
                         " copies integer, mtime integer, src text, md5 text, path text);")
        msg_media.ensure_schema(db)
        db.execute("insert into msg values(1,?,0)", (int(time.time()),))
        db.execute("""insert into msg_media(rowid,idx,kind,name,md5,sha1,bytes,width,height,hash)
            values(1,0,'image','A.JPG',?,'',?,100,80,?)""", (digest, size, existing_hash))
        return db

    def test_fetch_original_downloads_anon_gchatpic_and_updates_rows(self):
        body = b"gchatpic-bytes" * 50
        digest = hashlib.md5(body).hexdigest()
        with tempfile.TemporaryDirectory() as folder:
            db = self._fetch_db(digest, len(body))
            try:
                db.execute("""insert into msg_media(rowid,idx,kind,name,md5,sha1,bytes,width,height,hash)
                    values(2,0,'image','A.JPG',?,'',?,100,80,null)""", (digest, len(body)))
                with mock.patch.object(msg_media, "media_dir", return_value=os.path.join(folder, "media")), \
                        mock.patch.object(msg_media, "PIC", os.path.join(folder, "pic")), \
                        mock.patch.object(msg_media, "EMOJI_PIC", os.path.join(folder, "emoji")), \
                        mock.patch.object(msg_media, "WORK", os.path.join(folder, "work")), \
                        mock.patch.object(msg_media, "_no_proxy_get",
                                          return_value=(body, "image/jpeg")) as getter:
                    r = msg_media.fetch_original(db, 1, 0)
                self.assertTrue(r["ok"])
                self.assertEqual((r["source"], r["hash"]), ("download", digest))
                self.assertTrue(getter.call_args[0][0].endswith("/0-0-" + digest.upper() + "/0"))
                stored = db.execute("select path, md5 from media where hash=?", (digest,)).fetchone()
                self.assertTrue(stored and os.path.isfile(stored[0]))
                with open(stored[0], "rb") as handle:
                    self.assertEqual(handle.read(), body)
                hashes = [h[0] for h in db.execute("select hash from msg_media order by rowid")]
                self.assertEqual(hashes, [digest, digest])
                self.assertEqual(os.listdir(os.path.join(folder, "work", "media_fetch_tmp")), [])
                rows = [{"rowid": 1}]
                msg_media.attach_to_rows(db, rows)
                self.assertEqual(rows[0]["media"][0]["idx"], 0)
            finally:
                db.close()

    def test_fetch_original_returns_cached_without_network(self):
        body = b"cached-bytes" * 10
        digest = hashlib.md5(body).hexdigest()
        with tempfile.TemporaryDirectory() as folder:
            db = self._fetch_db(digest, len(body), existing_hash=digest)
            try:
                stored = os.path.join(folder, "media", digest[:2], digest + ".jpg")
                os.makedirs(os.path.dirname(stored))
                with open(stored, "wb") as handle:
                    handle.write(body)
                db.execute("insert into media(hash,ext,bytes,copies,mtime,src,md5,path) values(?,?,?,1,0,?,?,?)",
                           (digest, ".jpg", len(body), stored, digest, stored))
                with mock.patch.object(msg_media, "media_dir", return_value=os.path.join(folder, "media")), \
                        mock.patch.object(msg_media, "PIC", os.path.join(folder, "pic")), \
                        mock.patch.object(msg_media, "EMOJI_PIC", os.path.join(folder, "emoji")), \
                        mock.patch.object(msg_media, "_no_proxy_get",
                                          side_effect=AssertionError("不应联网")):
                    r = msg_media.fetch_original(db, 1, 0)
                self.assertTrue(r["ok"])
                self.assertEqual((r["source"], r["hash"]), ("cached", digest))
            finally:
                db.close()

    def test_fetch_original_reports_rkey_required_on_404(self):
        digest = hashlib.md5(b"never-downloaded").hexdigest()
        with tempfile.TemporaryDirectory() as folder:
            db = self._fetch_db(digest, 16)
            try:
                err = msg_media.urllib.error.HTTPError("https://x", 404, "Not Found", {}, None)
                with mock.patch.object(msg_media, "media_dir", return_value=os.path.join(folder, "media")), \
                        mock.patch.object(msg_media, "PIC", os.path.join(folder, "pic")), \
                        mock.patch.object(msg_media, "EMOJI_PIC", os.path.join(folder, "emoji")), \
                        mock.patch.object(msg_media, "_no_proxy_get", side_effect=err):
                    r = msg_media.fetch_original(db, 1, 0)
                self.assertFalse(r["ok"])
                self.assertEqual(r["reason"], "rkey_required")
                self.assertIsNone(db.execute("select hash from msg_media where rowid=1").fetchone()[0])
            finally:
                db.close()

    def test_fetch_original_rejects_md5_mismatch(self):
        body = b"expected" * 20
        digest = hashlib.md5(body).hexdigest()
        with tempfile.TemporaryDirectory() as folder:
            db = self._fetch_db(digest, len(body))
            try:
                with mock.patch.object(msg_media, "media_dir", return_value=os.path.join(folder, "media")), \
                        mock.patch.object(msg_media, "PIC", os.path.join(folder, "pic")), \
                        mock.patch.object(msg_media, "EMOJI_PIC", os.path.join(folder, "emoji")), \
                        mock.patch.object(msg_media, "WORK", os.path.join(folder, "work")), \
                        mock.patch.object(msg_media, "_no_proxy_get",
                                          return_value=(b"tampered" * 20, "image/jpeg")):
                    r = msg_media.fetch_original(db, 1, 0)
                self.assertFalse(r["ok"])
                self.assertEqual(r["reason"], "mismatch")
                self.assertIsNone(db.execute("select hash from msg_media where rowid=1").fetchone()[0])
                self.assertIsNone(db.execute("select hash from media where hash=?", (digest,)).fetchone())
            finally:
                db.close()

    def test_nt_url_from_blob_extracts_spec0_url_and_host(self):
        digest = hashlib.md5(b"x").hexdigest()

        def varint(n):
            out = b""
            while True:
                b = n & 0x7F
                n >>= 7
                if n:
                    out += bytes([b | 0x80])
                else:
                    return out + bytes([b])

        def fv(num, val):
            return varint(num << 3) + varint(val)

        def fb(num, data):
            return varint((num << 3) | 2) + varint(len(data)) + data

        path = b"/download?appid=1407&fileid=FILE1&spec=0"
        host = b"multimedia.nt.qq.com.cn"
        base = fv(45002, 2) + fb(45406, bytes.fromhex(digest)) + fb(45804, path)
        self.assertEqual(msg_media._nt_url_from_blob(base + fb(45816, host), digest),
                         (host.decode(), path.decode()))
        self.assertEqual(msg_media._nt_url_from_blob(base, digest), (host.decode(), path.decode()))
        self.assertIsNone(msg_media._nt_url_from_blob(base + fb(45816, host), "0" * 32))

    def test_fetch_original_uses_qq_rkey_when_anonymous_rejected(self):
        body_a = b"nt-original-a" * 40
        body_b = b"nt-original-b" * 30
        digest_a, digest_b = hashlib.md5(body_a).hexdigest(), hashlib.md5(body_b).hexdigest()
        with tempfile.TemporaryDirectory() as folder:
            db = self._fetch_db(digest_a, len(body_a))
            try:
                db.execute("insert into msg_media(rowid,idx,kind,name,md5,sha1,bytes,width,height,hash)"
                           " values(2,0,'image','B.PNG',?,'',?,100,80,null)", (digest_b, len(body_b)))
                err = msg_media.urllib.error.HTTPError("https://x", 400, "Bad Request", {}, None)
                calls = []

                def fake_get(url, timeout=12, limit=40 * 1024 * 1024):
                    calls.append(url)
                    if "/0-0-" in url:
                        raise err
                    if url.endswith("&rkey=GOODKEY"):
                        return (body_a if "FD_A" in url else body_b), "image/png"
                    raise err

                msg_media._RKEY_STATE.update(rkey="", ts=0.0)

                def fake_info(conn, rowid, md5):
                    return ("multimedia.nt.qq.com.cn",
                            f"/download?appid=1407&fileid=FD_{'A' if md5 == digest_a else 'B'}&spec=0")

                with mock.patch.object(msg_media, "media_dir", return_value=os.path.join(folder, "media")), \
                        mock.patch.object(msg_media, "PIC", os.path.join(folder, "pic")), \
                        mock.patch.object(msg_media, "EMOJI_PIC", os.path.join(folder, "emoji")), \
                        mock.patch.object(msg_media, "WORK", os.path.join(folder, "work")), \
                        mock.patch.object(msg_media, "_nt_original_info", side_effect=fake_info), \
                        mock.patch.object(msg_media, "_scan_qq_rkeys", return_value=["OLDKEY", "GOODKEY"]), \
                        mock.patch.object(msg_media, "_no_proxy_get", side_effect=fake_get):
                    r = msg_media.fetch_original(db, 1, 0)
                    self.assertTrue(r["ok"], r)
                    self.assertEqual((r["source"], r["hash"]), ("download", digest_a))
                    self.assertIn("https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=FD_A&spec=0&rkey=GOODKEY",
                                  calls)
                    self.assertEqual(msg_media._RKEY_STATE["rkey"], "GOODKEY")
                    self.assertTrue(os.path.isfile(db.execute("select path from media where hash=?",
                                                              (digest_a,)).fetchone()[0]))
                    calls.clear()
                    with mock.patch.object(msg_media, "_scan_qq_rkeys",
                                          side_effect=AssertionError("第二次应复用缓存的 rkey")):
                        r2 = msg_media.fetch_original(db, 2, 0)
                    self.assertTrue(r2["ok"], r2)
                    self.assertEqual(r2["hash"], digest_b)
                    nt_calls = [c for c in calls if c.startswith("https://multimedia.nt.qq.com.cn")]
                    self.assertEqual(nt_calls, [
                        "https://multimedia.nt.qq.com.cn/download?appid=1407&fileid=FD_B&spec=0&rkey=GOODKEY"])
            finally:
                msg_media._RKEY_STATE.update(rkey="", ts=0.0)
                db.close()

    def test_fetch_original_reports_rkey_required_without_qq_rkey(self):
        digest = hashlib.md5(b"no-qq-running").hexdigest()
        with tempfile.TemporaryDirectory() as folder:
            db = self._fetch_db(digest, 16)
            try:
                err = msg_media.urllib.error.HTTPError("https://x", 400, "Bad Request", {}, None)
                msg_media._RKEY_STATE.update(rkey="", ts=0.0)
                with mock.patch.object(msg_media, "media_dir", return_value=os.path.join(folder, "media")), \
                        mock.patch.object(msg_media, "PIC", os.path.join(folder, "pic")), \
                        mock.patch.object(msg_media, "EMOJI_PIC", os.path.join(folder, "emoji")), \
                        mock.patch.object(msg_media, "_nt_original_info",
                                          return_value=("multimedia.nt.qq.com.cn",
                                                        "/download?appid=1407&fileid=FD1&spec=0")), \
                        mock.patch.object(msg_media, "_scan_qq_rkeys", return_value=[]), \
                        mock.patch.object(msg_media, "_no_proxy_get", side_effect=err):
                    r = msg_media.fetch_original(db, 1, 0)
                self.assertFalse(r["ok"])
                self.assertEqual(r["reason"], "rkey_required")
                self.assertIn("QQ 正在运行", r["error"])
                self.assertIsNone(db.execute("select hash from msg_media where rowid=1").fetchone()[0])
            finally:
                db.close()


class EventWatchTests(unittest.TestCase):
    def test_notify_names_and_signature_tracker(self):
        def record(name, next_offset=0):
            raw = name.encode("utf-16-le") + b"\0\0"
            return struct.pack("<III", next_offset, 0, len(raw)) + raw

        second = record("files_in_chat.db-wal")
        first = record("group_msg_fts.db-wal", len(second))
        self.assertEqual(list(db_watch._notify_names(first + second)),
                         ["group_msg_fts.db-wal", "files_in_chat.db-wal"])
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "x.db")
            with open(path, "wb") as handle:
                handle.write(b"a")
            tracker = db_watch.SignatureTracker([path])
            self.assertFalse(tracker.changed())
            with open(path, "ab") as handle:
                handle.write(b"b")
            self.assertTrue(tracker.changed())
            self.assertFalse(tracker.changed())

    def test_relevant_notification_sets_event(self):
        watcher = db_watch.DbChangeWatcher("unused", ["group_msg_fts.db-wal"])
        raw = "group_msg_fts.db-wal".encode("utf-16-le") + b"\0\0"
        watcher._mark_if_relevant(struct.pack("<III", 0, 0, len(raw)) + raw)
        self.assertTrue(watcher.consume())
        self.assertEqual(watcher.events, 1)


class SnapshotTests(unittest.TestCase):
    def test_paced_grab_strips_prefix_and_reports_progress(self):
        with tempfile.TemporaryDirectory() as folder:
            src = os.path.join(folder, "big.db")
            dst = os.path.join(folder, "copy.db")
            payload = bytes(range(256)) * 40000
            with open(src, "wb") as handle:
                handle.write(snapshot.QQ_MAGIC)
                handle.write((1024).to_bytes(2, "big"))
                handle.write(b"\0" * (1024 - 18))
                handle.write(payload)
            progress = os.path.join(folder, "snap_progress.json")
            with mock.patch.object(snapshot, "PROGRESS", progress):
                snapshot._grab(src, dst, strip=True, paced="重建 x 快照")
                with open(dst, "rb") as handle:
                    self.assertEqual(handle.read(), payload)
                info = snapshot.read_progress()
                self.assertEqual(info["stage"], "重建 x 快照")
                self.assertEqual(info["pct"], 100)
            with mock.patch.object(snapshot, "PROGRESS", os.path.join(folder, "missing.json")):
                self.assertIsNone(snapshot.read_progress())

    def test_fts_validation_opens_snapshot_readonly(self):
        conn = mock.Mock()
        conn.execute.return_value.fetchone.return_value = (1,)
        with mock.patch.object(poll_once, "open_enc", return_value=conn) as opener:
            self.assertTrue(poll_once._validate_fts("fts.db"))
        opener.assert_called_once_with("fts.db", readonly=True)
        conn.close.assert_called_once()

    @staticmethod
    def _wal(salt=1, tail=b"wal"):
        return struct.pack(">8I", 0x377F0682, 3007000, 4096, 0,
                           salt, salt + 1, 0, 0) + tail

    def test_wal_only_update_and_checkpoint_refresh(self):
        with tempfile.TemporaryDirectory() as folder:
            source = os.path.join(folder, "source")
            snap = os.path.join(folder, "snap")
            os.makedirs(source)
            os.makedirs(snap)
            main = os.path.join(source, "x.db")
            wal = main + "-wal"
            with open(main, "wb") as handle:
                handle.write(b"main-v1")
            with open(wal, "wb") as handle:
                handle.write(self._wal())
            with mock.patch.object(snapshot, "db_dir", return_value=source), \
                    mock.patch.object(snapshot, "SNAP", snap):
                _path, first = snapshot.sync_snapshot("x.db")
                self.assertTrue(first["main"])
                _path, same = snapshot.sync_snapshot("x.db")
                self.assertFalse(same["changed"])
                with open(wal, "wb") as handle:
                    handle.write(self._wal(tail=b"wal-v2"))
                _path, wal_only = snapshot.sync_snapshot("x.db")
                self.assertFalse(wal_only["main"])
                with open(os.path.join(snap, "x.db-wal"), "rb") as handle:
                    self.assertEqual(handle.read(), self._wal(tail=b"wal-v2"))
                with open(wal, "wb") as handle:
                    handle.write(self._wal(salt=9))
                _path, refreshed = snapshot.sync_snapshot("x.db")
                self.assertTrue(refreshed["main"])

    def test_move_rows_can_collect_exact_ids(self):
        class Source:
            def __init__(self):
                self.calls = 0
                self.sql = ""

            def execute(self, sql, _args):
                self.calls += 1
                self.sql = sql
                class Cur:
                    def fetchall(self_):
                        return [(11, 1, 2, "u", 0, 0, "文本", "", 99)] if self.calls == 1 else []
                return Cur()

        db = sqlite3.connect(":memory:")
        db.execute("""create table msg(rowid integer primary key,code integer,ts integer,uid text,
            sender text,kind integer,sub integer,text text,extra text,srcid integer)""")
        try:
            source = Source()
            moved, _skipped, watermark, ids = snapshot.move_rows(source, db, 10, collect=True)
            self.assertEqual((moved, watermark, ids), (1, 11, [11]))
            self.assertEqual(db.execute("select text from msg where rowid=11").fetchone()[0], "文本")
            self.assertIn('coalesce("41704",0)', source.sql)
            self.assertNotIn('"40012"', source.sql)
        finally:
            db.close()


class RawSnapshotTests(unittest.TestCase):
    def test_wal_generation_change_checkpoints_local_instead_of_recopying_main(self):
        with tempfile.TemporaryDirectory() as folder:
            source = os.path.join(folder, "source")
            os.makedirs(source)
            main = os.path.join(source, "nt_msg.db")
            wal = main + "-wal"
            raw = os.path.join(folder, "enc_nt_msg.db")
            state = os.path.join(folder, "raw_state.json")
            with open(main, "wb") as handle:
                handle.write(b"main")
            header = lambda salt: struct.pack(">8I", 0x377F0682, 3007000, 4096, 0,
                                               salt, salt + 1, 0, 0) + b"wal"
            with open(wal, "wb") as handle:
                handle.write(header(1))

            def grab(_src, dst, strip=False, paced=""):
                with open(dst, "wb") as handle:
                    handle.write(b"raw-main")
                return dst

            def copy_wal(src, dst):
                if not os.path.exists(src):
                    if os.path.exists(dst):
                        os.remove(dst)
                    return True
                with open(src, "rb") as handle:
                    data = handle.read()
                with open(dst, "wb") as handle:
                    handle.write(data)
                return True

            with mock.patch.object(snapshot, "db_dir", return_value=source), \
                    mock.patch.object(msg_media, "RAW_DB", raw), \
                    mock.patch.object(msg_media, "RAW_STATE", state), \
                    mock.patch.object(snapshot, "_grab", side_effect=grab) as grab_mock, \
                    mock.patch.object(msg_media, "_copy_wal", side_effect=copy_wal), \
                    mock.patch.object(msg_media, "_validate_raw", return_value=True), \
                    mock.patch.object(msg_media, "_checkpoint_raw_snapshot", return_value=True) as checkpoint:
                self.assertTrue(msg_media.sync_raw_snapshot())
                self.assertEqual(grab_mock.call_count, 1)
                with open(wal, "wb") as handle:
                    handle.write(header(9))
                self.assertTrue(msg_media.sync_raw_snapshot())
                self.assertEqual(grab_mock.call_count, 1)
                checkpoint.assert_called_once_with()
                with open(state, encoding="utf-8") as handle:
                    saved = json.load(handle)
                self.assertEqual(saved["wal_header"], [9, 10])
                self.assertEqual(saved["base_size"], len(b"raw-main"))
                os.remove(raw + "-wal")
                self.assertTrue(msg_media.sync_raw_snapshot())
                self.assertEqual(grab_mock.call_count, 1)
                checkpoint.assert_called_once_with()
                self.assertEqual(snapshot._wal_header(raw + "-wal"), [9, 10])

    def test_main_copy_repairs_pages_changed_during_copy(self):
        with tempfile.TemporaryDirectory() as folder:
            source = os.path.join(folder, "source.db")
            target = os.path.join(folder, "target.db")
            with open(source, "wb") as handle:
                handle.write(b"correct")

            def stale_copy(_src, dst, strip=False, paced=""):
                with open(dst, "wb") as handle:
                    handle.write(b"wrong!!")
                return dst

            with mock.patch.object(snapshot, "_grab", side_effect=stale_copy):
                signature = msg_media._copy_main_consistent(source, target)
            with open(target, "rb") as handle:
                self.assertEqual(handle.read(), b"correct")
            self.assertEqual(signature, msg_media._sig(source))

    def test_manual_wal_checkpoint_writes_only_committed_pages(self):
        with tempfile.TemporaryDirectory() as folder:
            raw = os.path.join(folder, "raw.db")
            page_size = 512
            with open(raw, "wb") as handle:
                handle.write(b"A" * page_size + b"B" * page_size)
            header = struct.pack(">6I", 0x377f0682, 3007000, page_size, 0, 1, 2)
            s0, s1 = msg_media._wal_checksum(header, 0, 0, False)
            header += struct.pack(">2I", s0, s1)
            page = b"C" * page_size
            frame = struct.pack(">4I", 2, 2, 1, 2)
            s0, s1 = msg_media._wal_checksum(frame[:8] + page, s0, s1, False)
            frame += struct.pack(">2I", s0, s1)
            with open(raw + "-wal", "wb") as handle:
                handle.write(header + frame + page)
            with mock.patch.object(msg_media, "RAW_DB", raw):
                self.assertTrue(msg_media._checkpoint_raw_snapshot())
            with open(raw, "rb") as handle:
                data = handle.read()
            self.assertEqual(data, b"A" * page_size + page)
            self.assertFalse(os.path.exists(raw + "-wal"))


class IncrementalMediaTests(unittest.TestCase):
    def test_files_md5_and_type_mapping(self):
        raw = bytes.fromhex("660d8bd0e2085de42016d85053ba59b4")
        self.assertEqual(msg_media._media_md5(base64.b64encode(raw).decode(), "x.jpg"), raw.hex())
        db = sqlite3.connect(":memory:")
        db.executescript("""create table msg(rowid integer primary key,code integer,ts integer,uid text,
            sender text,kind integer,sub integer,text text,extra text,srcid integer);
            create table media(hash text primary key,md5 text);""")
        try:
            msg_media.ensure_schema(db)
            with mock.patch.object(msg_media, "find_qq_voice", return_value=""), \
                    mock.patch.object(msg_media, "resolve_image", return_value=None):
                self.assertTrue(msg_media._attach_files_row(
                    db, (1, 123, 10, "u", 2, "a.jpg", 20, "", "", 1), 100, 10))
                self.assertTrue(msg_media._attach_files_row(
                    db, (2, 123, 10, "u", 3, "b.mp4", 20, "", "", 2), 100, 10))
                self.assertTrue(msg_media._attach_files_row(
                    db, (3, 123, 10, "u", 4, "c.amr", 20, "", "", 3), 100, 10))
                self.assertTrue(msg_media._attach_files_row(
                    db, (4, 123, 10, "u", 5, "d.pdf", 20, "", "", 4), 100, 10))
            kinds = [r[0] for r in db.execute("select kind from msg_media order by idx")]
            self.assertEqual(kinds, ["image", "video", "file"])
            self.assertEqual(db.execute("select status from msg_voice where rowid=100").fetchone()[0], "missing")
        finally:
            db.close()

    def test_dedupe_merges_fts_text_into_media_placeholder(self):
        db = sqlite3.connect(":memory:")
        db.executescript("""create table msg(rowid integer primary key,code integer,ts integer,uid text,
            sender text,kind integer,sub integer,text text,extra text,srcid integer);
            create table msg_media(rowid integer,idx integer,kind text,name text,md5 text,sha1 text,
            bytes integer,width integer,height integer,hash text,primary key(rowid,idx));
            create table msg_voice(rowid integer primary key,md5 text,path text,sha256 text,
            duration integer,status text,text text,error text,updated integer);
            insert into msg values(50,123,10,'u','',0,0,'[图片]','',99);
            insert into msg_media(rowid,idx,kind,name) values(50,0,'image','a.jpg');
            insert into msg values(60,123,10,'u','',0,0,'真正到达的正文','extra',99);""")
        try:
            removed, canonical = poll_once._dedupe_new_rows(db, [60])
            self.assertEqual((removed, canonical), (1, [50]))
            self.assertEqual(db.execute("select text,extra from msg where rowid=50").fetchone(),
                             ("真正到达的正文", "extra"))
            self.assertIsNone(db.execute("select 1 from msg where rowid=60").fetchone())
            self.assertEqual(db.execute("select kind from msg_media where rowid=50").fetchone()[0], "image")
        finally:
            db.close()

    def test_dedupe_keeps_later_media_row_and_merges_old_text(self):
        db = sqlite3.connect(":memory:")
        db.executescript("""create table msg(rowid integer primary key,code integer,ts integer,uid text,
            sender text,kind integer,sub integer,text text,extra text,srcid integer);
            create table msg_media(rowid integer,idx integer,kind text,name text,md5 text,sha1 text,
            bytes integer,width integer,height integer,hash text,primary key(rowid,idx));
            create table msg_voice(rowid integer primary key,md5 text,path text,sha256 text,
            duration integer,status text,text text,error text,updated integer);
            insert into msg values(50,123,10,'u','',0,0,'先到的正文','',99);
            insert into msg values(60,123,10,'u','',0,0,'[图片]','',99);
            insert into msg_media(rowid,idx,kind,name) values(60,0,'image','a.jpg');""")
        try:
            removed, canonical = poll_once._dedupe_new_rows(db, [60])
            self.assertEqual((removed, canonical), (1, [60]))
            self.assertEqual(db.execute("select text from msg where rowid=60").fetchone()[0], "先到的正文")
            self.assertIsNone(db.execute("select 1 from msg where rowid=50").fetchone())
            self.assertEqual(db.execute("select kind from msg_media where rowid=60").fetchone()[0], "image")
        finally:
            db.close()

    def test_media_cursor_backfills_recent_then_advances(self):
        now = int(time.time())
        rows = [
            (1, 123, now - 40 * 86400, "u", 2, "", "old.jpg", 1, "", 1),
            (2, 123, now, "u", 2, "", "new.jpg", 1, "", 2),
        ]

        class Cur:
            def __init__(self, values):
                self.values = values

            def fetchall(self):
                return self.values

        class Raw:
            def execute(self, sql, args=()):
                if "45001" in sql:
                    limit = args[1] if len(args) > 1 else 1000
                    return Cur([r for r in rows if r[9] > args[0]][:limit])
                return Cur([])

            def close(self):
                pass

        db = sqlite3.connect(":memory:")
        db.executescript("""create table msg(rowid integer primary key,code integer,ts integer,uid text,
            sender text,kind integer,sub integer,text text,extra text,srcid integer);
            create table media(hash text primary key,md5 text);""")
        try:
            with mock.patch("snapshot.sync_snapshot", return_value=("unused", {"secs": 0})), \
                    mock.patch("snapshot.open_enc", return_value=Raw()) as opener, \
                    mock.patch.object(msg_media, "_attach_files_row", return_value=True):
                first = msg_media.sync_files_media(db, [123], initial_days=14)
                self.assertEqual(first["inserted"], 1)
                self.assertEqual(first["rowids"], [2])
                rows.append((3, 123, now, "u", 5, "", "new.pdf", 1, "", 3))
                second = msg_media.sync_files_media(db, [123], initial_days=14)
                self.assertEqual(second["inserted"], 1)
                self.assertEqual(second["rowids"], [3])
            self.assertEqual(db.execute("select seq from media_cursor").fetchone()[0], 3)
            self.assertTrue(all(call.kwargs.get("readonly") is True for call in opener.call_args_list))
        finally:
            db.close()

    def test_media_cursor_respects_row_budget(self):
        now = int(time.time())
        rows = [
            (1, 123, now, "u", 5, "", "a.pdf", 1, "", 1),
            (2, 123, now, "u", 5, "", "b.pdf", 1, "", 2),
        ]

        class Cur:
            def __init__(self, values):
                self.values = values

            def fetchall(self):
                return self.values

        class Raw:
            def execute(self, sql, args=()):
                if "45001" in sql:
                    return Cur([r for r in rows if r[9] > args[0]][:args[1]])
                return Cur([])

            def close(self):
                pass

        db = sqlite3.connect(":memory:")
        db.executescript("""create table msg(rowid integer primary key,code integer,ts integer,uid integer,
            sender text,kind integer,sub integer,text text,extra text,srcid integer);
            create table media(hash text primary key,md5 text);""")
        try:
            with mock.patch("snapshot.sync_snapshot", return_value=("unused", {"secs": 0})), \
                    mock.patch("snapshot.open_enc", return_value=Raw()), \
                    mock.patch.object(msg_media, "_attach_files_row", return_value=True):
                first = msg_media.sync_files_media(db, [123], max_rows=1)
                self.assertEqual((first["processed"], first["more"], first["rowids"]), (1, True, [1]))
                second = msg_media.sync_files_media(db, [123], max_rows=1)
                self.assertEqual((second["processed"], second["more"], second["rowids"]), (1, True, [2]))
            self.assertEqual(db.execute("select seq from media_cursor").fetchone()[0], 2)
        finally:
            db.close()


class ComfyTests(unittest.TestCase):
    """工作流解析、提示词注入与增删，不联网、不真的提交任务。"""

    GRAPH = {
        "65": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "m.safetensors"}},
        "67": {"class_type": "CLIPTextEncode", "inputs": {"text": "旧提示词"}},
        "68": {"class_type": "CLIPTextEncode", "inputs": {"text": ["67", 1]}},
        "70": {"class_type": "KSampler", "inputs": {"seed": ["99", 0], "steps": 20}},
        "99": {"class_type": "Seed (rgthree)", "inputs": {"seed": -1}},
    }

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_store = comfy.STORE
        comfy.STORE = self.tmp.name
        self.db = sqlite3.connect(":memory:")
        comfy.ensure_schema(self.db)

    def tearDown(self):
        self.db.close()
        comfy.STORE = self.old_store
        self.tmp.cleanup()

    def test_parse_graph_rejects_browser_saved_format(self):
        saved = json.dumps({"nodes": [{"id": 1}], "links": []})
        with self.assertRaises(ValueError) as ctx:
            comfy.parse_graph(saved)
        self.assertIn("导出 API", str(ctx.exception))

    def test_parse_graph_keeps_only_real_nodes(self):
        text = json.dumps({"67": self.GRAPH["67"], "extra": {"no_class": 1}, "ver": 3})
        self.assertEqual(list(comfy.parse_graph(text)), ["67"])

    def test_parse_graph_missing_path_tells_what_to_do(self):
        with self.assertRaises(ValueError) as ctx:
            comfy.parse_graph(os.path.join(self.tmp.name, "nope.json"))
        self.assertIn("这个路径不存在", str(ctx.exception))

    def test_find_prompt_nodes_skips_wired_inputs(self):
        found = comfy.find_prompt_nodes(self.GRAPH)
        self.assertEqual(found, [("67", "CLIPTextEncode", "text", "旧提示词")])

    def test_pick_prompt_node_prefers_known_text_types(self):
        graph = {"5": {"class_type": "SomeCustom", "inputs": {"text": "a"}},
                 "9": {"class_type": "CLIPTextEncode", "inputs": {"text": "b"}}}
        self.assertEqual(comfy.pick_prompt_node(graph), "9")

    def test_add_list_build_remove_roundtrip(self):
        wid = comfy.add_workflow(self.db, json.dumps(self.GRAPH), name="Krea2 白玉AIO 生图")
        rows = comfy.list_workflows(self.db)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["id"], rows[0]["prompt_node"], rows[0]["exists"]), (wid, "67", True))
        graph, name, node, seed = comfy.build_prompt(self.db, wid, "为了盈利，可能标着GPT")
        self.assertEqual((name, node), ("Krea2 白玉AIO 生图", "67"))
        self.assertEqual(graph["67"]["inputs"]["text"], "为了盈利，可能标着GPT")
        self.assertEqual(graph["68"]["inputs"]["text"], ["67", 1])
        self.assertTrue(comfy.remove_workflow(self.db, wid))
        self.assertEqual(comfy.list_workflows(self.db), [])
        self.assertEqual(os.listdir(comfy.STORE), [])
        self.assertFalse(comfy.remove_workflow(self.db, wid))

    def test_build_prompt_applies_overrides(self):
        wid = comfy.add_workflow(self.db, json.dumps(self.GRAPH), name="wf")
        graph, _n, _node, _seed = comfy.build_prompt(self.db, wid, "x", {"70": {"steps": 4}})
        self.assertEqual(graph["70"]["inputs"]["steps"], 4)

    def test_seed_minus_one_becomes_random_each_time(self):
        wid = comfy.add_workflow(self.db, json.dumps(self.GRAPH), name="wf")
        g1, _n, _node, s1 = comfy.build_prompt(self.db, wid, "x")
        g2, _n, _node, s2 = comfy.build_prompt(self.db, wid, "x")
        self.assertGreaterEqual(g1["99"]["inputs"]["seed"], 0)
        self.assertEqual(s1, g1["99"]["inputs"]["seed"])
        self.assertNotEqual(g1["99"]["inputs"]["seed"], g2["99"]["inputs"]["seed"])
        self.assertNotEqual(s1, s2)
        self.assertEqual(g1["70"]["inputs"]["seed"], ["99", 0])

    def test_explicit_seed_wins_and_fixed_seed_untouched(self):
        wid = comfy.add_workflow(self.db, json.dumps(self.GRAPH), name="wf")
        graph, _n, _node, used = comfy.build_prompt(self.db, wid, "x", seed=42)
        self.assertEqual((used, graph["99"]["inputs"]["seed"]), (42, 42))
        fixed = {"67": {"class_type": "CLIPTextEncode", "inputs": {"text": ""}},
                 "70": {"class_type": "KSampler", "inputs": {"seed": 777, "steps": 8, "cfg": 1.0}}}
        wid2 = comfy.add_workflow(self.db, json.dumps(fixed), name="fixed")
        graph, _n, _node, used = comfy.build_prompt(self.db, wid2, "y")
        self.assertEqual((used, graph["70"]["inputs"]["seed"]), (None, 777))

    def test_knobs_found_from_graph_and_schema(self):
        graph = dict(self.GRAPH)
        graph["70"] = {"class_type": "KSampler",
                       "inputs": {"seed": ["99", 0], "steps": 8, "cfg": 1.0, "model": ["65", 0]}}
        graph["98"] = {"class_type": "TTResolutionSelector", "inputs": {"resolution": "1920x1080 (16:9) (横屏)"}}
        schema = {"KSampler": {"steps": {"kind": "int", "min": 1, "max": 10000},
                               "cfg": {"kind": "float", "min": 0.0, "max": 100.0}},
                  "TTResolutionSelector": {"resolution": {"kind": "enum",
                                                          "options": ["1024x1024 (1:1) (方形)", "1920x1080 (16:9) (横屏)"]}}}
        knobs = comfy.knobs(graph, schema)
        by = {(k["nid"], k["field"]): k for k in knobs}
        self.assertEqual(set(by), {("99", "seed"), ("98", "resolution"), ("70", "steps"), ("70", "cfg")})
        self.assertEqual((by[("98", "resolution")]["kind"], by[("98", "resolution")]["label"]), ("enum", "画幅"))
        self.assertEqual(by[("70", "steps")]["max"], 10000)
        self.assertEqual(by[("99", "seed")]["current"], -1)
        # 没有 schema 时仍能认出种子，只是少画幅/步数控件
        only_seed = [k for k in comfy.knobs(graph, {}) if k["kind"] == "seed"]
        self.assertEqual([(k["nid"], k["field"]) for k in only_seed], [("99", "seed")])

    def test_compact_schema_keeps_enums_and_ranges(self):
        c = comfy._compact({"input": {"required": {
            "resolution": [["a", "b"], {"default": "a"}],
            "steps": ["INT", {"default": 20, "min": 1, "max": 100}],
            "cfg": ["FLOAT", {"default": 8.0}],
            "on": ["BOOLEAN", {}],
            "model": ["MODEL", {}]}}})
        self.assertEqual(c["resolution"], {"kind": "enum", "options": ["a", "b"]})
        self.assertEqual(c["steps"], {"kind": "int", "default": 20, "min": 1, "max": 100})
        self.assertEqual((c["cfg"]["kind"], c["on"]["kind"], c["model"]["kind"]), ("float", "bool", "other"))

    def test_status_done_returns_image_urls(self):
        hist = {"p1": {"outputs": {"85": {"images": [
            {"filename": "a b.png", "subfolder": "sub", "type": "output"}]}},
            "status": {"status_str": "success"}}}
        fake = mock.MagicMock()
        fake.__enter__.return_value = fake
        fake.read.return_value = json.dumps(hist).encode("utf-8")
        with mock.patch.object(comfy.urllib.request, "urlopen", return_value=fake):
            st = comfy.status("http://h:1", "p1")
        self.assertEqual(st["state"], "done")
        self.assertEqual(st["images"][0]["filename"], "a b.png")
        self.assertIn("/view?filename=a+b.png&subfolder=sub&type=output", st["images"][0]["url"])
        self.assertTrue(st["images"][0]["url"].startswith("http://h:1/view?"))

    def test_status_reports_execution_error(self):
        hist = {"p2": {"outputs": {}, "status": {"status_str": "error", "messages": [
            ["execution_error", {"exception_message": "CUDA out of memory"}]]}}}
        fake = mock.MagicMock()
        fake.__enter__.return_value = fake
        fake.read.return_value = json.dumps(hist).encode("utf-8")
        with mock.patch.object(comfy.urllib.request, "urlopen", return_value=fake):
            st = comfy.status("http://h:1", "p2")
        self.assertEqual(st["state"], "error")
        self.assertIn("CUDA out of memory", st["error"])

    def test_build_prompt_without_literal_node_needs_manual_choice(self):
        graph = {"3": {"class_type": "Foo", "inputs": {"text": ["1", 0]}}}
        wid = comfy.add_workflow(self.db, json.dumps(graph), name="wf")
        with self.assertRaises(ValueError):
            comfy.build_prompt(self.db, wid, "正文")

    def test_missing_nodes_reports_only_unknown_types(self):
        with mock.patch.object(comfy, "known_types", return_value=({"CLIPTextEncode", "KSampler"}, "")):
            missing, err = comfy.missing_nodes("http://x", self.GRAPH)
        self.assertEqual((err, missing), ("", ["CheckpointLoaderSimple", "Seed (rgthree)"]))

    def test_pick_prompt_node_follows_positive_wiring(self):
        graph = {
            "67": {"class_type": "CLIPTextEncode", "inputs": {"text": "负面"}},
            "68": {"class_type": "CLIPTextEncode", "inputs": {"text": "正面"}},
            "70": {"class_type": "KSampler", "inputs": {
                "positive": ["68", 0], "negative": ["74", 0], "steps": 8}},
            "74": {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["67", 0]}},
        }
        self.assertEqual(comfy.pick_prompt_node(graph), "68")

    def test_knobs_include_lora_strength(self):
        graph = dict(self.GRAPH)
        graph["77"] = {"class_type": "LoraLoaderModelOnly",
                       "inputs": {"lora_name": "x.safetensors", "strength_model": 0.6, "model": ["65", 0]}}
        schema = {"LoraLoaderModelOnly": {"strength_model": {
            "kind": "float", "default": 1.0, "min": -100.0, "max": 100.0}}}
        lora = [k for k in comfy.knobs(graph, schema) if k["label"] == "LoRA权重"]
        self.assertEqual(len(lora), 1)
        self.assertEqual((lora[0]["nid"], lora[0]["field"], lora[0]["current"]),
                         ("77", "strength_model", 0.6))
        self.assertEqual((lora[0]["title"], lora[0]["min"], lora[0]["max"]),
                         ("LoraLoaderModelOnly", -100.0, 100.0))
        self.assertEqual([k for k in comfy.knobs(graph, {}) if k["label"] == "LoRA权重"], [])

    def test_jobs_roundtrip_dedup_cap_and_clear(self):
        for i in range(25):
            comfy.remember_job({"prompt_id": f"p{i}", "workflow": "wf", "seed": i})
        rows = comfy.list_jobs()
        self.assertEqual(len(rows), 10)
        self.assertEqual((rows[0]["prompt_id"], rows[-1]["prompt_id"]), ("p24", "p15"))
        self.assertTrue(all("ts" in r for r in rows))
        comfy.remember_job({"prompt_id": "p10", "workflow": "wf", "seed": 10})
        rows = comfy.list_jobs()
        self.assertEqual(len(rows), 10)
        self.assertEqual(rows[0]["prompt_id"], "p10")
        self.assertEqual(sum(1 for r in rows if r["prompt_id"] == "p10"), 1)
        comfy.clear_jobs()
        self.assertEqual(comfy.list_jobs(), [])

    def test_fetch_image_returns_bytes_and_type(self):
        fake = mock.MagicMock()
        fake.__enter__.return_value = fake
        fake.read.return_value = b"\x89PNG\r\n"
        fake.headers = {"Content-Type": "image/png; charset=binary"}
        with mock.patch.object(comfy.urllib.request, "urlopen", return_value=fake) as opened:
            data, ctype = comfy.fetch_image("http://h:8188/", "a b.png", "sub", "output")
        self.assertEqual((data, ctype), (b"\x89PNG\r\n", "image/png"))
        self.assertIn("/view?filename=a+b.png&subfolder=sub&type=output", opened.call_args[0][0])
        with self.assertRaises(ValueError):
            comfy.fetch_image("http://h:8188", "")
        with self.assertRaises(ValueError):
            comfy.fetch_image("http://h:8188", "a.png", "", "input")

    def test_fetch_image_guesses_type_and_reports_errors(self):
        fake = mock.MagicMock()
        fake.__enter__.return_value = fake
        fake.read.return_value = b"xx"
        fake.headers = {}
        with mock.patch.object(comfy.urllib.request, "urlopen", return_value=fake):
            data, ctype = comfy.fetch_image("http://h:8188", "a.png")
        self.assertEqual((data, ctype), (b"xx", "image/png"))
        err = comfy.urllib.error.HTTPError("http://h:1/view", 404, "Not Found", {}, None)
        with mock.patch.object(comfy.urllib.request, "urlopen", side_effect=err):
            with self.assertRaises(RuntimeError) as ctx:
                comfy.fetch_image("http://h:1", "a.png")
        self.assertIn("404", str(ctx.exception))

    def test_ping_reports_online_and_version(self):
        fake = mock.MagicMock()
        fake.__enter__.return_value = fake
        fake.read.return_value = json.dumps({"system": {"comfyui_version": "0.3.40"}}).encode("utf-8")
        with mock.patch.object(comfy.urllib.request, "urlopen", return_value=fake) as opened:
            r = comfy.ping("http://h:8188/")
        self.assertEqual((r["online"], r["version"]), (True, "0.3.40"))
        self.assertIn("ms", r)
        self.assertTrue(str(opened.call_args[0][0]).endswith("/system_stats"))
        with mock.patch.object(comfy.urllib.request, "urlopen", side_effect=OSError("refused")):
            r = comfy.ping("http://h:8188")
        self.assertFalse(r["online"])
        self.assertIn("refused", r["error"])


class AutoFetchTests(unittest.TestCase):
    def _db(self):
        db = sqlite3.connect(":memory:")
        db.executescript(
            "create table msg(rowid integer primary key, code integer, ts integer, srcid integer);"
            "create table media(hash text primary key, ext text, bytes integer, copies integer,"
            " mtime integer, src text, md5 text, path text);")
        msg_media.ensure_schema(db)
        return db

    def _add_media(self, db, rowid, code, ts, md5="", kind="image", hash_value=None, size=10):
        db.execute("insert or replace into msg(rowid, code, ts, srcid) values(?,?,?,0)",
                   (rowid, code, ts))
        db.execute("""insert or replace into msg_media(rowid,idx,kind,name,md5,sha1,bytes,width,height,hash)
            values(?,0,?,'A.JPG',?,'',?,1,1,?)""", (rowid, kind, md5, size, hash_value))
        db.commit()

    def test_auto_fetch_due_only_monitored_groups_after_since_and_once(self):
        db = self._db()
        try:
            since = 2000
            m1, m2, m3, m4 = (hashlib.md5(b"img%d" % i).hexdigest() for i in range(1, 5))
            self._add_media(db, 1, 100, since - 1, m1)
            self._add_media(db, 2, 100, since + 1, m2)
            self._add_media(db, 3, 200, since + 1, m3)
            self._add_media(db, 4, 100, since + 2, m4, hash_value=m4)
            self._add_media(db, 5, 100, since + 3, "")
            self._add_media(db, 6, 100, since + 4, m3, kind="audio")
            self._add_media(db, 7, 100, since + 5, m3)
            due = msg_media.auto_fetch_due(db, [100], since, limit=10)
            self.assertEqual(due, [(2, 0, m2), (7, 0, m3)])
            self.assertEqual(msg_media.auto_fetch_due(db, [100], 0, limit=10), [])
            msg_media.record_auto_fetch(db, m2, 2, 0, {"ok": False, "reason": "network"})
            self.assertEqual([(r[0], r[2]) for r in msg_media.auto_fetch_due(db, [100], since, limit=10)],
                             [(7, m3)])
            self._add_media(db, 8, 100, since + 6, m2)
            self.assertEqual([r[0] for r in msg_media.auto_fetch_due(db, [100], since, limit=10)], [7])
            msg_media.record_auto_fetch(db, m3, 7, 0, {"ok": True, "source": "download"})
            self.assertEqual(msg_media.auto_fetch_due(db, [100], since, limit=10), [])
        finally:
            db.close()

    def test_auto_fetch_step_downloads_new_monitored_image_and_remembers(self):
        body = b"auto-fetch-bytes" * 40
        digest = hashlib.md5(body).hexdigest()
        other = hashlib.md5(b"other-group-image").hexdigest()
        with tempfile.TemporaryDirectory() as folder:
            db = self._db()
            try:
                since = 1000
                self._add_media(db, 1, 100, since + 5, digest, size=len(body))
                self._add_media(db, 2, 200, since + 5, other)
                cfg = {"auto_fetch_images": True, "auto_fetch_interval": 3,
                       "auto_fetch_since": since, "groups": [100]}
                with mock.patch.object(msg_media, "media_dir", return_value=os.path.join(folder, "media")), \
                        mock.patch.object(msg_media, "PIC", os.path.join(folder, "pic")), \
                        mock.patch.object(msg_media, "EMOJI_PIC", os.path.join(folder, "emoji")), \
                        mock.patch.object(msg_media, "WORK", os.path.join(folder, "work")), \
                        mock.patch.object(msg_media, "_no_proxy_get",
                                          return_value=(body, "image/jpeg")) as getter:
                    self.assertTrue(monitor.auto_fetch_step(db, cfg))
                    self.assertEqual(getter.call_count, 1)
                    self.assertTrue(getter.call_args[0][0].endswith("/0-0-" + digest.upper() + "/0"))
                    hashes = [r[0] for r in db.execute("select hash from msg_media where rowid<=2 order by rowid")]
                    self.assertEqual(hashes, [digest, None])
                    self.assertFalse(monitor.auto_fetch_step(db, cfg))
                    self.assertEqual(getter.call_count, 1)
                    row = db.execute("select ok, reason from auto_fetch_attempt where md5=?",
                                     (digest,)).fetchone()
                    self.assertEqual(tuple(row), (1, "download"))
                    cfg_off = dict(cfg, auto_fetch_images=False)
                    self._add_media(db, 3, 100, since + 9, other)
                    self.assertFalse(monitor.auto_fetch_step(db, cfg_off))
                    self.assertEqual(getter.call_count, 1)
            finally:
                db.close()

    def test_save_config_auto_fetch_since_boundary(self):
        with tempfile.TemporaryDirectory() as folder:
            old_cfg, old_work = panel.CFG, rules.WORK
            try:
                panel.CFG = os.path.join(folder, "config.json")
                rules.WORK = folder
                before = int(time.time())
                on = panel.save_cfg({"auto_fetch_images": True, "auto_fetch_interval": 3})
                self.assertTrue(on["ok"], on)
                since = on["cfg"]["auto_fetch_since"]
                self.assertGreaterEqual(since, before)
                self.assertLessEqual(since, int(time.time()))
                self.assertEqual(on["cfg"]["auto_fetch_interval"], 3)
                again = panel.save_cfg({"auto_fetch_images": True, "score_min": 60})
                self.assertTrue(again["ok"], again)
                self.assertEqual(again["cfg"]["auto_fetch_since"], since)
                off = panel.save_cfg({"auto_fetch_images": False})
                self.assertEqual(off["cfg"]["auto_fetch_since"], 0)
                on2 = panel.save_cfg({"auto_fetch_images": True})
                self.assertGreater(on2["cfg"]["auto_fetch_since"], 0)
                bad = panel.save_cfg({"auto_fetch_interval": "abc"})
                self.assertFalse(bad["ok"])
                self.assertIn("auto_fetch_interval", bad["error"])
                self.assertEqual(panel.save_cfg({"auto_fetch_interval": 0})["cfg"]["auto_fetch_interval"], 1)
                clamped = panel.save_cfg({"auto_fetch_interval": 999})
                self.assertEqual(clamped["cfg"]["auto_fetch_interval"], 300)
                with open(panel.CFG, encoding="utf-8") as handle:
                    saved = json.load(handle)
                self.assertEqual(saved["auto_fetch_interval"], 300)
                self.assertEqual(saved["auto_fetch_since"], clamped["cfg"]["auto_fetch_since"])
            finally:
                panel.CFG, rules.WORK = old_cfg, old_work


class MonitorStartupTests(unittest.TestCase):
    def test_prune_expired_candidates_removes_old_rows(self):
        con = sqlite3.connect(":memory:")
        con.execute("create table cand(rowid integer primary key, ts integer, judged integer default 0)")
        now = int(time.time())
        con.execute("insert into cand(rowid, ts) values(1, ?), (2, ?)", (now - 30 * 86400, now - 86400))
        monitor.prune_expired_candidates(con, 20)
        self.assertEqual([r[0] for r in con.execute("select rowid from cand order by rowid")], [2])
        con.close()

    def test_prune_expired_candidates_survives_db_error(self):
        db = mock.MagicMock()
        db.execute.side_effect = sqlite3.DatabaseError("database disk image is malformed")
        monitor.prune_expired_candidates(db, 20)
        db.rollback.assert_called_once()


class LocalRequestTests(unittest.TestCase):
    """panel.local_request：桌面壳进程内路由（不经 socket）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_access = panel.ACCESS_LOG
        panel.ACCESS_LOG = os.path.join(self.tmp.name, "access.log")

    def tearDown(self):
        panel.ACCESS_LOG = self.old_access
        self.tmp.cleanup()

    def test_get_json_route(self):
        status, headers, body = panel.local_request("GET", "/api/skills")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("application/json"))
        self.assertEqual(json.loads(body.decode("utf-8")), panel.SKILLS)

    def test_static_index_and_unknown_route(self):
        status, headers, body = panel.local_request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn(b"app.js?v=", body)
        self.assertNotIn(b"__V__", body)
        status, headers, body = panel.local_request("GET", "/api/no_such_route")
        self.assertEqual((status, body), (404, b"not found"))

    def test_post_rejects_bad_json_and_missing_rowid(self):
        status, _h, body = panel.local_request("POST", "/api/msg_state", b"{bad")
        self.assertEqual(status, 400)
        self.assertIn("不是合法 JSON", json.loads(body.decode("utf-8"))["error"])
        status, _h, body = panel.local_request("POST", "/api/msg_state", b"{}")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body.decode("utf-8"))["error"], "需要 rowid")

    def test_post_upload_empty_file(self):
        status, _h, body = panel.local_request("POST", "/api/upload?sid=s&name=a.txt", b"")
        self.assertEqual(status, 400)
        self.assertFalse(json.loads(body.decode("utf-8"))["ok"])

    def test_unsupported_method_is_405(self):
        status, _h, body = panel.local_request("PUT", "/api/skills")
        self.assertEqual((status, body), (405, b"method not allowed"))

    def test_comfy_view_proxies_image_bytes(self):
        with mock.patch.object(comfy, "fetch_image", return_value=(b"\x89PNGdata", "image/png")) as fetch:
            status, headers, body = panel.local_request(
                "GET", "/api/comfy/view?filename=a.png&subfolder=sub&type=output")
        self.assertEqual((status, body), (200, b"\x89PNGdata"))
        self.assertEqual(headers["Content-Type"], "image/png")
        self.assertEqual(fetch.call_args[0][1:], ("a.png", "sub", "output"))
        for bad in ("/api/comfy/view?filename=a.png&type=input", "/api/comfy/view?filename="):
            status, _h, _b = panel.local_request("GET", bad)
            self.assertEqual(status, 400)
        with mock.patch.object(comfy, "fetch_image", side_effect=RuntimeError("gone")):
            status, _h, body = panel.local_request("GET", "/api/comfy/view?filename=a.png")
        self.assertEqual(status, 502)
        self.assertIn("gone", body.decode("utf-8"))

    def test_sse_streams_chunks_and_stops_when_cancelled(self):
        lines = ["data: one\n\n".encode("utf-8"), "data: two\n\n".encode("utf-8"),
                 "data: [DONE]\n\n".encode("utf-8")]

        def fake_stream(*_args, **_kwargs):
            yield from lines

        chunks = []
        with mock.patch.object(panel, "agent_stream_tools", fake_stream):
            status, headers, body = panel.local_request(
                "POST", "/api/agent", json.dumps({"history": []}).encode("utf-8"),
                on_chunk=chunks.append)
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("text/event-stream"))
        self.assertEqual(chunks, lines)
        self.assertEqual(body, b"".join(lines))

        def fake_forever(*_args, **_kwargs):
            for i in range(10):
                yield f"data: {i}\n\n".encode("utf-8")

        chunks = []
        flag = {"cancelled": False}

        def on_chunk(data):
            chunks.append(data)
            flag["cancelled"] = True

        with mock.patch.object(panel, "agent_stream_tools", fake_forever):
            _status, _h, body = panel.local_request(
                "POST", "/api/agent", json.dumps({"history": []}).encode("utf-8"),
                on_chunk=on_chunk, cancelled=lambda: flag["cancelled"])
        self.assertEqual(chunks, [b"data: 0\n\n"])
        self.assertEqual(body, b"data: 0\n\n")


class FakeResponse:
    def __init__(self, payload, raw=None):
        if raw is not None:
            self._raw = raw
        else:
            self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def _create_feature_db(path):
    con = sqlite3.connect(path)
    con.executescript("""
    create table if not exists msg(rowid integer primary key, code integer, ts integer,
        uid text, text text, extra text);
    create table if not exists grp(code integer primary key, name text);
    create table if not exists person(uid text primary key, uin integer, nick text);
    create table if not exists media(hash text primary key, ext text, bytes integer,
        copies integer, mtime integer, src text, md5 text, path text);
    create table if not exists msg_media(rowid integer, idx integer, hash text,
        kind text, ext text);
    create table if not exists msg_voice(rowid integer primary key, md5 text, path text,
        sha256 text, duration integer default 0, status text not null default 'pending',
        text text not null default '', error text not null default '',
        updated integer not null default 0);
    """)
    monitor.ensure_schema(con)
    con.close()


def _report_db():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript("""
    create table hit(rowid integer primary key, code integer, name text, ts integer,
        who text, text text, score integer, why text, sig text);
    create table user_msg_state(rowid integer primary key, is_read integer not null default 0,
        manual_unread integer not null default 0, starred integer not null default 0,
        tags text not null default '', note text not null default '',
        feedback integer not null default 0, feedback_reason text not null default '',
        updated integer not null default 0);
    create table msg_voice(rowid integer primary key, md5 text, path text, sha256 text,
        duration integer default 0, status text not null default 'pending',
        text text not null default '', error text not null default '',
        updated integer not null default 0);
    create table msg(rowid integer primary key, code integer, ts integer);
    """)
    return con


def _ocr_db():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.executescript("""
    create table media(hash text primary key, ext text, bytes integer, copies integer,
        mtime integer, src text, md5 text, path text);
    create table msg_media(rowid integer, idx integer, hash text, kind text, ext text);
    create table msg(rowid integer primary key, code integer, ts integer, uid text, text text);
    create table grp(code integer primary key, name text);
    create table person(uid text primary key, nick text);
    """)
    return con


def _insert_hit(con, rowid, code, name, ts, who="甲", text="消息正文", score=80, why="理由"):
    con.execute(
        "insert into hit(rowid,code,name,ts,who,text,score,why,sig) values(?,?,?,?,?,?,?,?,?)",
        (rowid, code, name, ts, who, text, score, why, ""))


class FeatureBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = self.tmp.name
        self.db_path = os.path.join(self.folder, "qqchat.sqlite")
        self.cfg_path = os.path.join(self.folder, "config.json")
        self._old = (panel.DB, panel.CFG, panel.WORK, panel.ACCESS_LOG,
                     panel.AI_PROVIDERS, rules.WORK)
        self._cons = []
        panel.DB = self.db_path
        panel.CFG = self.cfg_path
        panel.WORK = self.folder
        panel.ACCESS_LOG = os.path.join(self.folder, "panel_access.log")
        panel.AI_PROVIDERS = os.path.join(self.folder, "ai_providers.json")
        rules.WORK = self.folder

    def tearDown(self):
        for con in getattr(self, "_cons", []):
            try:
                con.close()
            except sqlite3.Error:
                pass
        (panel.DB, panel.CFG, panel.WORK, panel.ACCESS_LOG,
         panel.AI_PROVIDERS, rules.WORK) = self._old
        self.tmp.cleanup()

    def make_db(self):
        _create_feature_db(self.db_path)

    def _write_cfg(self, cfg):
        with open(self.cfg_path, "w", encoding="utf-8") as handle:
            json.dump(cfg, handle, ensure_ascii=False)

    def _open_db(self):
        con = sqlite3.connect(self.db_path, timeout=30)
        con.row_factory = sqlite3.Row
        self._cons.append(con)
        return con


class SchemaMigrateTests(unittest.TestCase):
    def _legacy_db(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.executescript("""
        create table msg(rowid integer primary key, code integer, ts integer, uid text, text text);
        create table hit(rowid integer primary key, code integer, name text, ts integer,
            who text, text text, score integer, why text, sig text);
        create table cand(rowid integer primary key, code integer, name text, ts integer,
            uid text, who text, text text, sig text, judged integer default 0,
            score integer, why text);
        create virtual table hit_fts using fts5(text, why, content='hit',
            content_rowid='rowid', tokenize='unicode61');
        create virtual table cand_fts using fts5(text, why, content='cand',
            content_rowid='rowid', tokenize='unicode61');
        create trigger hit_fts_ai after insert on hit begin
            insert into hit_fts(rowid,text,why) values(new.rowid,new.text,new.why);
        end;
        create trigger hit_fts_ad after delete on hit begin
            insert into hit_fts(hit_fts,rowid,text,why) values('delete',old.rowid,old.text,old.why);
        end;
        create trigger hit_fts_au after update on hit begin
            update hit_fts set text=new.text, why=new.why where rowid=old.rowid;
        end;
        create trigger cand_fts_ai after insert on cand begin
            insert into cand_fts(rowid,text,why) values(new.rowid,new.text,new.why);
        end;
        create trigger cand_fts_ad after delete on cand begin
            insert into cand_fts(cand_fts,rowid,text,why) values('delete',old.rowid,old.text,old.why);
        end;
        create trigger cand_fts_au after update on cand begin
            update cand_fts set text=new.text, why=new.why where rowid=old.rowid;
        end;
        """)
        return con

    def test_broken_update_triggers_are_repaired_and_rebuilt(self):
        con = self._legacy_db()
        con.execute("insert into hit(rowid,code,name,ts,who,text,score,why,sig) "
                    "values(1,123,'群A',100,'甲','旧正文','旧理由',80,'')")
        con.execute("insert into cand(rowid,code,name,ts,uid,who,text,sig,judged) "
                    "values(1,123,'群A',100,'u1','甲','候选旧文','',0)")
        con.commit()
        self.assertTrue(user_features._fts_broken_update_triggers(con))

        user_features.ensure_schema(con)

        self.assertFalse(user_features._fts_broken_update_triggers(con))
        triggers = {r[0]: " ".join(str(r[1]).lower().split()) for r in con.execute(
            "select name, sql from sqlite_master where type='trigger' "
            "and name in ('hit_fts_au','cand_fts_au')").fetchall()}
        self.assertNotIn("update hit_fts set", triggers["hit_fts_au"])
        self.assertIn("insert into hit_fts(hit_fts,rowid,text,why) values('delete'", triggers["hit_fts_au"])
        self.assertIn("insert into hit_fts(rowid,text,why) values(new.rowid,new.text,new.why)", triggers["hit_fts_au"])
        self.assertNotIn("update cand_fts set", triggers["cand_fts_au"])
        self.assertIn("insert into cand_fts(cand_fts,rowid,text,why) values('delete'", triggers["cand_fts_au"])

        hit_rows = [r[0] for r in con.execute(
            "select rowid from hit_fts where hit_fts match ?", ('"旧正文"',))]
        self.assertEqual(hit_rows, [1])
        cand_rows = [r[0] for r in con.execute(
            "select rowid from cand_fts where cand_fts match ?", ('"候选旧文"',))]
        self.assertEqual(cand_rows, [1])

        con.execute("update hit set text='新正文', why='新理由' where rowid=1")
        con.execute("update cand set text='候选新文', why='理由二' where rowid=1")
        con.commit()
        self.assertEqual([r[0] for r in con.execute(
            "select rowid from hit_fts where hit_fts match ?", ('"新正文"',))], [1])
        self.assertEqual([r[0] for r in con.execute(
            "select rowid from hit_fts where hit_fts match ?", ('"旧正文"',))], [])
        self.assertEqual([r[0] for r in con.execute(
            "select rowid from cand_fts where cand_fts match ?", ('"候选新文"',))], [1])
        self.assertEqual([r[0] for r in con.execute(
            "select rowid from cand_fts where cand_fts match ?", ('"候选旧文"',))], [])

    def test_hit_notify_creation_backfill_and_insert_only(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.executescript("""
        create table msg(rowid integer primary key, code integer, ts integer, uid text, text text);
        create table hit(rowid integer primary key, code integer, name text, ts integer,
            who text, text text, score integer, why text, sig text);
        create table cand(rowid integer primary key, code integer, name text, ts integer,
            uid text, who text, text text, sig text, judged integer default 0,
            score integer, why text);
        insert into hit(rowid,code,name,ts,who,text,score,why,sig) values
            (10,123,'群A',100,'甲','a',90,'w',''),(20,123,'群A',120,'乙','b',88,'w','');
        """)
        user_features.ensure_schema(con)
        self.assertEqual([tuple(r) for r in con.execute(
            "select seq,hit_rowid from hit_notify order by seq").fetchall()],
            [(1, 10), (2, 20)])
        self.assertEqual(con.execute("select created from hit_notify where hit_rowid=20").fetchone()[0], 120)

        con.execute("insert into hit(rowid,code,name,ts,who,text,score,why,sig) "
                    "values(5,123,'群A',90,'丙','c',95,'w','')")
        con.commit()
        self.assertEqual(con.execute("select seq from hit_notify where hit_rowid=5").fetchone()[0], 3)

        con.execute("insert into hit(rowid,code,name,ts,who,text,score,why,sig) "
                    "values(5,123,'群A',90,'丙','c2',92,'w','') "
                    "on conflict(rowid) do update set score=excluded.score, "
                    "why=excluded.why, text=excluded.text, sig=excluded.sig")
        con.execute("update hit set score=91 where rowid=5")
        con.commit()
        self.assertEqual(con.execute("select count(*) from hit_notify").fetchone()[0], 3)
        self.assertEqual(con.execute("select seq from hit_notify where hit_rowid=5").fetchone()[0], 3)

        con.execute("insert into hit(rowid,code,name,ts,who,text,score,why,sig) "
                    "values(7,123,'群A',130,'丁','d',86,'w','')")
        con.commit()
        self.assertEqual([tuple(r) for r in con.execute(
            "select seq,hit_rowid from hit_notify order by seq").fetchall()],
            [(1, 10), (2, 20), (3, 5), (4, 7)])

        user_features.ensure_schema(con)
        self.assertEqual(con.execute("select count(*) from hit_notify").fetchone()[0], 4)


class ModelParseTests(unittest.TestCase):
    def test_parse_valid_clamp_and_missing(self):
        content = ('说明\n[{"i":1,"score":88,"why":"步骤清晰"},'
                   '{"i":2,"score":130,"why":"' + "好" * 50 + '"}]')
        out = model._parse(content, 2)
        self.assertEqual(out[0], {"i": 1, "score": 88, "why": "步骤清晰"})
        self.assertEqual(out[1]["score"], 100)
        self.assertEqual(len(out[1]["why"]), 40)
        self.assertEqual(model._parse('[{"i":1,"score":50,"why":"一般"}]', 3), [
            {"i": 1, "score": 50, "why": "一般"},
            {"i": 2, "score": 0, "why": "漏答", "missing": True},
            {"i": 3, "score": 0, "why": "漏答", "missing": True}])
        tricky = ('[{"i":5,"score":90},{"i":1,"score":"88","why":"ok"},'
                  '{"i":0,"score":99},"bad",{"i":1,"score":77,"why":"后写覆盖"}]')
        out = model._parse(tricky, 2)
        self.assertEqual(out[0], {"i": 1, "score": 77, "why": "后写覆盖"})
        self.assertTrue(out[1]["missing"])
        self.assertEqual(model._parse('[{"i":1,"score":-5}]', 1)[0]["score"], 0)

    def test_parse_errors(self):
        cases = [("没有数组", "模型返回不是 JSON 数组"),
                 ("[not json]", "模型返回的 JSON 无法解析"),
                 ("[]", "模型返回的 JSON 不是非空数组"),
                 ("[1,2,3]", "模型返回里没有可用的打分条目"),
                 ('[{"i":2,"score":90}]', "模型返回里没有可用的打分条目"),
                 ('[{"i":1,"score":"abc"}]', "模型返回里没有可用的打分条目"),
                 ("", "模型返回不是 JSON 数组")]
        for content, expected in cases:
            with self.assertRaises(model.ParseError) as cm:
                model._parse(content, 1)
            self.assertEqual(str(cm.exception), expected)

    def test_prompt_for(self):
        self.assertEqual(model.prompt_for(None), model.PROMPT_HEAD)
        self.assertEqual(model.prompt_for({}), model.PROMPT_HEAD)
        self.assertEqual(model.prompt_for({"score_prompt": "   "}), model.PROMPT_HEAD)
        self.assertEqual(model.prompt_for({"score_prompt": " CUSTOM {score why} "}),
                         "CUSTOM {score why}")

    def test_judge_request_body_and_meta(self):
        payload = {"choices": [{"message": {"content": '[{"i":1,"score":91,"why":"好"}]'}}],
                   "timings": {"t": 1}}
        opener = mock.MagicMock()
        opener.open.return_value = FakeResponse(payload)
        text = "第一行\n第二行  " + "x" * 700
        with mock.patch.object(model, "_opener", return_value=opener), \
                mock.patch.object(model, "api_key", return_value="SECRET"), \
                mock.patch.object(model, "BASE", "http://127.0.0.1:9/v1"), \
                mock.patch.dict(os.environ, {"LLAMA_MODEL": "test-model"}):
            out, meta = model.judge([("群A", "甲", text)], timeout=33,
                                    prompt="HEAD {score why}")
        self.assertEqual(out, [{"i": 1, "score": 91, "why": "好"}])
        self.assertEqual(meta, {"t": 1})
        self.assertEqual(opener.open.call_count, 1)
        req = opener.open.call_args[0][0]
        self.assertEqual(req.full_url, "http://127.0.0.1:9/v1/chat/completions")
        self.assertEqual(req.get_method(), "POST")
        headers = {k.lower(): v for k, v in req.header_items()}
        self.assertEqual(headers["content-type"], "application/json")
        self.assertEqual(headers["authorization"], "Bearer SECRET")
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body["model"], "test-model")
        self.assertEqual(body["temperature"], 0.0)
        self.assertEqual(body["max_tokens"], 260)
        self.assertEqual(body["chat_template_kwargs"], {"enable_thinking": False})
        self.assertEqual(len(body["messages"]), 1)
        content = body["messages"][0]["content"]
        expected_line = "1. [群A] 甲: " + re.sub(r"\s+", " ", text)[:600]
        self.assertEqual(content, "HEAD {score why}\n" + expected_line)
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 33)

    def test_judge_default_prompt_usage_meta_and_parse_error(self):
        opener = mock.MagicMock()
        opener.open.return_value = FakeResponse({
            "choices": [{"message": {"content": '[{"i":1,"score":60,"why":"平"}]'}}],
            "usage": {"p": 1}})
        with mock.patch.object(model, "_opener", return_value=opener), \
                mock.patch.object(model, "api_key", return_value=""), \
                mock.patch.object(model, "BASE", "http://127.0.0.1:9/v1"):
            out, meta = model.judge([("群A", "甲", "文本")])
        self.assertEqual(out[0]["score"], 60)
        self.assertEqual(meta, {"p": 1})
        req = opener.open.call_args[0][0]
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body["model"], os.environ.get("LLAMA_MODEL", "local-model"))
        self.assertTrue(body["messages"][0]["content"].startswith(model.PROMPT_HEAD + "\n1. "))

        opener2 = mock.MagicMock()
        opener2.open.return_value = FakeResponse(
            {"choices": [{"message": {"content": "完全不是 JSON"}}]})
        with mock.patch.object(model, "_opener", return_value=opener2), \
                mock.patch.object(model, "api_key", return_value=""):
            with self.assertRaises(model.ParseError):
                model.judge([("群A", "甲", "文本")])


class MonitorRetryTests(FeatureBase):
    def _insert_cand(self, con, rowid, code=123, name="群A", ts=None, who="甲",
                     text="正文", judged=0):
        con.execute(
            "insert into cand(rowid,code,name,ts,uid,who,text,sig,judged) "
            "values(?,?,?,?,?,?,?,?,?)",
            (rowid, code, name, ts or int(time.time()), f"u{rowid}", who, text, "", judged))

    def test_parse_error_marks_failed_after_three_tries(self):
        self.make_db()
        con = self._open_db()
        self._insert_cand(con, 1)
        con.commit()
        cfg = dict(rules.DEFAULT)
        cfg["score_prompt"] = "CUSTOM {score why}"
        notes = []
        with mock.patch.object(model, "judge", side_effect=model.ParseError("坏 JSON")) as judge:
            for attempt in (1, 2, 3):
                calls, pending, ok, new_hits = monitor.judge_pending(con, cfg)
                self.assertEqual((calls, new_hits, ok), (0, 0, False))
                row = con.execute("select judged,tries,err from cand where rowid=1").fetchone()
                self.assertEqual(row["tries"], attempt)
                self.assertEqual(row["err"], "坏 JSON")
                self.assertEqual(row["judged"], 0 if attempt < 3 else -1)
                self.assertEqual(pending, 1 if attempt < 3 else 0)
                self.assertEqual(judge.call_args.kwargs["prompt"], "CUSTOM {score why}")
                notes.append(con.execute(
                    "select note from runlog order by ts desc limit 1").fetchone()[0])
                con.execute("delete from runlog")
                con.commit()
            self.assertEqual(len(notes), 3)
            self.assertTrue(all(n.startswith("模型返回无法解析:坏 JSON") for n in notes))
            calls, pending, ok, new_hits = monitor.judge_pending(con, cfg)
            self.assertEqual((calls, pending, ok, new_hits), (0, 0, True, 0))
            self.assertEqual(judge.call_count, 3)

    def test_query_failure_does_not_consume_tries(self):
        self.make_db()
        con = self._open_db()
        self._insert_cand(con, 2)
        con.commit()
        cfg = dict(rules.DEFAULT)
        with mock.patch.object(model, "judge", side_effect=RuntimeError("connection down")):
            calls, pending, ok, new_hits = monitor.judge_pending(con, cfg)
        self.assertEqual((calls, pending, ok, new_hits), (0, 1, False, 0))
        row = con.execute("select judged,tries,err from cand where rowid=2").fetchone()
        self.assertEqual((row["judged"], row["tries"], row["err"]), (0, 0, ""))
        note = con.execute("select note from runlog order by ts desc limit 1").fetchone()[0]
        self.assertTrue(note.startswith("模型不可用:connection down"))

    def test_missing_retry_hit_upsert_and_group_score_min(self):
        self.make_db()
        con = self._open_db()
        now = int(time.time())
        self._insert_cand(con, 10, ts=now - 100, who="甲", text="旧教程")
        self._insert_cand(con, 11, ts=now - 90, who="乙", text="漏答消息")
        self._insert_cand(con, 12, code=456, name="群B", ts=now - 80, who="丙", text="分组未过线")
        _insert_hit(con, 10, 123, "群A", now - 100, who="甲", text="旧教程", score=70, why="旧标签")
        con.commit()
        cfg = dict(rules.DEFAULT)
        cfg["batch"] = 20
        cfg["group_rules"] = {"456": {"score_min": 92}}
        first = ([{"i": 1, "score": 90, "why": "不错"},
                  {"i": 2, "score": 0, "why": "漏答", "missing": True},
                  {"i": 3, "score": 80, "why": "新理由"}], {"t": 1})
        with mock.patch.object(model, "judge", return_value=first) as judge:
            calls, pending, ok, new_hits = monitor.judge_pending(con, cfg, max_calls=1)
        self.assertEqual((calls, pending, ok, new_hits), (1, 1, True, 1))
        self.assertEqual(judge.call_args[0][0], [
            ("群B", "丙", "分组未过线"), ("群A", "乙", "漏答消息"), ("群A", "甲", "旧教程")])
        r12 = con.execute("select judged,score,why from cand where rowid=12").fetchone()
        self.assertEqual((r12["judged"], r12["score"], r12["why"]), (1, 90, "不错"))
        self.assertIsNone(con.execute("select 1 from hit where rowid=12").fetchone())
        r11 = con.execute("select judged,tries,err from cand where rowid=11").fetchone()
        self.assertEqual(r11["judged"], 0)
        self.assertEqual(r11["tries"], 1)
        self.assertEqual(r11["err"], "模型漏答或条目格式不对")
        hit10 = con.execute("select score,why,text from hit where rowid=10").fetchone()
        self.assertEqual((hit10["score"], hit10["why"], hit10["text"]), (80, "新理由", "旧教程"))
        self.assertEqual([r[0] for r in con.execute(
            "select rowid from hit_fts where hit_fts match ?", ('"新理由"',))], [10])
        self.assertEqual([r[0] for r in con.execute(
            "select rowid from hit_fts where hit_fts match ?", ('"旧标签"',))], [])

        second = ([{"i": 1, "score": 70, "why": "重试成功"}], {})
        with mock.patch.object(model, "judge", return_value=second) as judge2:
            calls, pending, ok, new_hits = monitor.judge_pending(con, cfg, max_calls=1)
        self.assertEqual((calls, pending, ok, new_hits), (1, 0, True, 1))
        self.assertEqual(judge2.call_args[0][0], [("群A", "乙", "漏答消息")])
        r11 = con.execute("select judged,score,why,err from cand where rowid=11").fetchone()
        self.assertEqual((r11["judged"], r11["score"], r11["why"], r11["err"]), (1, 70, "重试成功", ""))
        self.assertEqual(con.execute("select score from hit where rowid=11").fetchone()[0], 70)

        with mock.patch.object(model, "judge") as judge3:
            self.assertEqual(monitor.judge_pending(con, cfg), (0, 0, True, 0))
        judge3.assert_not_called()


class FilterMemoryTests(unittest.TestCase):
    def test_same_filter_remembers_repeats_across_cfg_reload(self):
        long_text = ("这是一条用于验证跨轮重复过滤记忆仍然保留的长文本教程内容，"
                     "确保自身长度明确超过四十个字符的限制。")
        f = rules.Filter(dict(rules.DEFAULT))
        self.assertTrue(f.pick(123, "群A", 1000, "甲", long_text))
        self.assertTrue(f.pick(123, "群A", 1010, "甲", long_text))
        f.cfg = dict(rules.DEFAULT)
        self.assertIsNone(f.pick(123, "群A", 1020, "甲", long_text))
        self.assertTrue(rules.Filter(dict(rules.DEFAULT)).pick(123, "群A", 1000, "甲", long_text))
        f.cfg = dict(rules.DEFAULT)
        f.cfg["group_rules"] = {"123": {"repeat_window": 0}}
        self.assertTrue(f.pick(123, "群A", 1030, "甲", long_text))




class PanelQueriesTests(FeatureBase):
    def _qs(self, **extra):
        qs = {"days": ["7"], "min": ["0"]}
        qs.update({k: [str(v)] for k, v in extra.items()})
        return qs

    def test_hits_advanced_filters(self):
        self.make_db()
        now = int(time.time())
        day_ts = now - 100
        con = self._open_db()
        _insert_hit(con, 1, 123, "群A", day_ts, who="张三",
                    text="部署教程 alpha", score=90, why="步骤")
        _insert_hit(con, 2, 123, "群A", day_ts + 60, who="李四",
                    text="闲聊 beta", score=70, why="无")
        _insert_hit(con, 3, 456, "群B", day_ts + 86400, who="张三",
                    text="其他 gamma", score=95, why="有步骤")
        con.execute("insert into msg(rowid,code,ts,uid,text) values(1,123,?,'u1','部署教程 alpha')",
                    (day_ts,))
        con.execute("insert into msg(rowid,code,ts,uid,text) values(2,123,?,'u2','闲聊 beta')",
                    (day_ts + 60,))
        con.execute("insert into cand(rowid,code,name,ts,uid,who,text,sig) "
                    "values(1,123,'群A',?,'u1','张三','部署教程 alpha','')", (day_ts,))
        con.execute("insert into person(uid,uin,nick) values('u1',999,'小王')")
        user_features.ensure_schema(con)
        user_features.update_state(con, 1, {"is_read": False, "starred": True,
                                            "tags": "教程,重点",
                                            "note": "值得看", "feedback": 1})
        user_features.update_state(con, 2, {"is_read": True, "feedback": -1})
        con.commit()
        con.close()

        def ids(**extra):
            return [r["rowid"] for r in panel.q_hits(self._qs(**extra))]

        self.assertEqual(ids(), ["3", "2", "1"])
        self.assertEqual(ids(starred=1), ["1"])
        self.assertEqual(ids(unread=1), ["3", "1"])
        self.assertEqual(ids(tag="重点"), ["1"])
        self.assertEqual(ids(tag="不存"), [])
        self.assertEqual(ids(feedback=1), ["1"])
        self.assertEqual(ids(feedback=-1), ["2"])
        self.assertEqual(ids(feedback=0), ["3", "2", "1"])
        self.assertEqual(ids(who="张"), ["3", "1"])
        self.assertEqual(ids(who="李"), ["2"])
        self.assertEqual(ids(note="值得"), ["1"])
        self.assertEqual(ids(group=123), ["2", "1"])
        self.assertEqual(ids(min=80), ["3", "1"])

        day_str = time.strftime("%Y-%m-%d", time.localtime(day_ts))
        next_str = time.strftime("%Y-%m-%d", time.localtime(day_ts + 86400))
        self.assertEqual(ids(date_from=day_str, date_to=day_str), ["2", "1"])
        self.assertEqual(ids(date_from=next_str, date_to=next_str), ["3"])
        self.assertEqual(ids(date_from=day_str, date_to=next_str), ["3", "2", "1"])
        self.assertEqual(ids(date_from="2026-99-99", date_to="bad"), ["3", "2", "1"])

        row = panel.q_hits(self._qs(starred=1))[0]
        self.assertEqual((row["starred"], row["is_read"], row["manual_unread"],
                          row["tags"], row["note"], row["feedback"]), (1, 0, 1, "教程,重点", "值得看", 1))
        self.assertEqual(row["uin"], 999)
        plain = panel.q_hits(self._qs(min=95))[0]
        self.assertEqual((plain["rowid"], plain["starred"], plain["tags"], plain["note"]),
                         ("3", 0, "", ""))

    def test_hits_keyset_pagination_after_auto_mark_read(self):
        self.make_db()
        base = int(time.time()) - 1000
        con = self._open_db()
        _insert_hit(con, 1, 123, "群A", base + 100, text="最新", score=80)
        _insert_hit(con, 2, 123, "群A", base + 200, text="同秒一", score=80)
        _insert_hit(con, 3, 123, "群A", base + 200, text="同秒二", score=80)
        _insert_hit(con, 4, 123, "群A", base + 300, text="最早", score=80)
        con.commit()
        first = panel.q_hits(self._qs(min=50, unread=1))
        self.assertEqual([r["rowid"] for r in first], ["4", "3", "2", "1"])
        self.assertEqual(sorted(user_features.mark_read(con, [4, 3])), [3, 4])
        con.close()
        page2 = panel.q_hits(self._qs(min=50, unread=1, before_ts=base + 200, before_rowid=3))
        self.assertEqual([r["rowid"] for r in page2], ["2", "1"])
        same_ts_only = panel.q_hits(self._qs(min=50, unread=1, before_ts=base + 200))
        self.assertEqual([r["rowid"] for r in same_ts_only], ["1"])
        offset_page = panel.q_hits(self._qs(min=50, offset=2))
        self.assertEqual([r["rowid"] for r in offset_page], ["2", "1"])

    def test_hits_keyword_matches_ocr_text_only_when_ok(self):
        self.make_db()
        now = int(time.time())
        con = self._open_db()
        _insert_hit(con, 1, 123, "群A", now - 100, text="普通文字", score=80)
        _insert_hit(con, 2, 123, "群A", now - 90, text="另一条", score=85)
        con.execute("insert into media(hash,ext,bytes,mtime,path) values(?,?,?,?,?)",
                    ("a" * 32, ".jpg", 10, now, ""))
        con.execute("insert into media(hash,ext,bytes,mtime,path) values(?,?,?,?,?)",
                    ("b" * 32, ".jpg", 10, now, ""))
        con.execute("insert into msg_media(rowid,idx,hash,kind,ext) values(1,0,?,'image','.jpg')",
                    ("a" * 32,))
        con.execute("insert into msg_media(rowid,idx,hash,kind,ext) values(2,0,?,'image','.jpg')",
                    ("b" * 32,))
        ocr_search.ensure_schema(con)
        con.execute("insert into media_ocr(hash,text,status,engine,updated) values(?,?,?,?,?)",
                    ("a" * 32, "发票但失败", "error", "umi-ocr", now))
        con.execute("insert into media_ocr(hash,text,status,engine,updated) values(?,?,?,?,?)",
                    ("b" * 32, "发票识别内容", "ok", "umi-ocr", now))
        con.commit()
        con.close()
        self.assertEqual([r["rowid"] for r in panel.q_hits(self._qs(q="发票"))], ["2"])
        self.assertEqual([r["rowid"] for r in panel.q_hits(self._qs(q="普通"))], ["1"])
        con = self._open_db()
        con.execute("drop table media_ocr")
        con.commit()
        con.close()
        self.assertEqual(panel.q_hits(self._qs(q="发票")), [])

    def test_new_hits_seq_cursor_baseline_groups_and_legacy(self):
        self.make_db()
        now = int(time.time())
        con = self._open_db()
        _insert_hit(con, 10, 123, "群A", now - 100, score=90)
        _insert_hit(con, 20, 123, "群A", now - 90, score=90)
        con.execute("insert into msg(rowid,code,ts,uid,text) values(5,123,?,'u1','x')",
                    (now - 80,))
        con.commit()
        con.close()
        first = panel.q_new_hits({})
        self.assertEqual([(r["seq"], r["rowid"]) for r in first], [(1, "10"), (2, "20")])
        self.assertEqual(first[0]["is_read"], 0)

        con = self._open_db()
        _insert_hit(con, 5, 123, "群A", now - 80, score=92)
        _insert_hit(con, 30, 123, "群A", now - 70, score=40)
        _insert_hit(con, 25, 456, "群B", now - 60, score=95)
        user_features.update_state(con, 5, {"starred": True})
        con.commit()
        con.close()
        rows = panel.q_new_hits({"after": ["2"], "min": ["85"]})
        self.assertEqual([(r["seq"], r["rowid"]) for r in rows], [(3, "5"), (5, "25")])
        self.assertEqual(rows[0]["starred"], 1)
        self.assertEqual(rows[1]["code"], 456)
        grouped = panel.q_new_hits({"after": ["2"], "min": ["85"], "groups": ["456"]})
        self.assertEqual([r["rowid"] for r in grouped], ["25"])
        self.assertEqual(panel.q_new_hits({"baseline": ["1"]}), [{"seq": 5, "baseline": True}])
        self.assertEqual(panel.q_new_hits({"after": ["5"], "min": ["85"]}), [])

        legacy_path = os.path.join(self.folder, "legacy.sqlite")
        legacy = sqlite3.connect(legacy_path)
        legacy.executescript("""
        create table hit(rowid integer primary key, code integer, name text, ts integer,
            who text, text text, score integer, why text, sig text);
        create table user_msg_state(rowid integer primary key, is_read integer default 0,
            manual_unread integer default 0, starred integer default 0, tags text default '',
            note text default '', feedback integer default 0, feedback_reason text default '',
            updated integer default 0);
        create table msg_voice(rowid integer primary key, md5 text, path text,
            duration integer default 0, status text default '', text text default '',
            error text default '', updated integer default 0);
        insert into hit values
            (10,123,'群A',100,'甲','a',90,'w',''),(20,123,'群A',110,'乙','b',90,'w',''),
            (5,123,'群A',90,'丙','c',95,'w','');
        """)
        legacy.commit()
        legacy.close()
        with mock.patch.object(panel, "DB", legacy_path):
            rows = panel.q_new_hits({"after": ["10"], "min": ["85"]})
            self.assertEqual([(r["seq"], r["rowid"]) for r in rows], [(20, "20")])
            self.assertEqual(panel.q_new_hits({"baseline": ["1"]}), [{"seq": 20, "baseline": True}])

    def test_topic_query_defaults_filters_rows_and_route(self):
        self.make_db()
        now = int(time.time())
        user_features_conn = self._open_db()
        _insert_hit(user_features_conn, 1, 123, "群A", now - 500,
                    text="部署教程 A", score=80, why="步骤")
        _insert_hit(user_features_conn, 2, 456, "群B", now - 7200,
                    text="部署实战 B", score=90, why="实测")
        _insert_hit(user_features_conn, 3, 456, "群B", now - 500,
                    text="部署低分 C", score=60, why="步骤")
        _insert_hit(user_features_conn, 4, 456, "群B", now - 500,
                    text="闲聊 D", score=95, why="无")
        _insert_hit(user_features_conn, 5, 456, "群B", now - 4 * 86400,
                    text="部署很旧 E", score=95, why="旧")
        user_features_conn.commit()
        user_features_conn.close()
        self._write_cfg({"topics": [
            {"name": "AI部署", "keywords": ["部署", "教程"], "groups": [],
             "min_score": 70, "days": 3},
            {"name": "pure", "keywords": [], "groups": [123], "min_score": 0, "days": 1},
        ]})
        res = panel.q_topic({"name": ["AI部署"]})
        self.assertEqual(res["hours"], 72)
        self.assertEqual(res["topic"]["name"], "AI部署")
        self.assertEqual([r["rowid"] for r in res["rows"]], ["2", "1"])
        self.assertEqual(res["count"], 2)
        self.assertIn("共 2 条精品，涉及 2 个群", res["markdown"])
        self.assertIn("筛选条件：最低分 70；关键词 部署 / 教程", res["markdown"])

        res1 = panel.q_topic({"name": ["AI部署"], "hours": ["1"]})
        self.assertEqual(res1["hours"], 1)
        self.assertEqual(res1["count"], 1)
        self.assertEqual(res1["rows"][0]["rowid"], "1")

        res_all = panel.q_topic({"name": ["AI部署"], "hours": ["9999"]})
        self.assertEqual(res_all["hours"], 720)
        self.assertEqual([r["rowid"] for r in res_all["rows"]], ["5", "2", "1"])

        pure = panel.q_topic({"name": ["pure"]})
        self.assertEqual(pure["hours"], 24)
        self.assertEqual(pure["count"], 1)
        self.assertIn("共 1 条精品，涉及 1 个群", pure["markdown"])
        self.assertIn("筛选条件：限定 1 个群", pure["markdown"])
        self.assertTrue(pure["rows"][0]["rowid"] == "1")
        self.assertEqual(pure["rows"][0]["starred"], 0)

        with self.assertRaises(ValueError) as cm:
            panel.q_topic({"name": ["没有"]})
        self.assertIn("没有这个专题：没有", str(cm.exception))
        with self.assertRaises(ValueError) as cm:
            panel.q_topic({})
        self.assertIn("没有这个专题：(空)", str(cm.exception))
        status, _h, body = panel.local_request("GET", "/api/topic?name=missing")
        self.assertEqual(status, 500)
        self.assertIn("ValueError: 没有这个专题：missing", json.loads(body.decode("utf-8"))["error"])
        status, _h, body = panel.local_request("GET", "/api/topic?name=" + quote("AI部署") + "&hours=1")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual((data["hours"], data["count"]), (1, 1))

    def test_report_digest_route_and_hits_route(self):
        self.make_db()
        now = int(time.time())
        con = self._open_db()
        _insert_hit(con, 1, 123, "群A", now - 60, text="第一条 关于部署的详细步骤分享", score=90, why="步骤")
        _insert_hit(con, 2, 456, "群B", now - 30, text="第二条 关于部署的详细步骤分享", score=88, why="实测")
        con.commit()
        con.close()
        status, _h, body = panel.local_request("GET", "/api/report?kind=digest&hours=24")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(data["count"], 2)
        self.assertIn("按群汇总", data["markdown"])
        self.assertIn("# QQ 群精品消息日报（近 24 小时）", data["markdown"])
        status, _h, body = panel.local_request("GET", "/api/report?kind=similar&days=7")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual((data["scanned"], data["threshold"]), (2, 0.72))
        status, _h, body = panel.local_request("GET", "/api/hits?days=7&min=0")
        self.assertEqual(status, 200)
        self.assertEqual([r["rowid"] for r in json.loads(body.decode("utf-8"))], ["2", "1"])

    def test_export_routes_csv_md_and_invalid_format(self):
        self.make_db()
        now = int(time.time())
        con = self._open_db()
        _insert_hit(con, 1, 123, "群A", now - 60, text="=SUM(A1) 公式注入教程",
                    score=90, why="步骤")
        con.execute("insert into user_msg_state(rowid,starred,note) values(1,1,'备注一')")
        con.commit()
        con.close()
        status, headers, body = panel.local_request("GET", "/api/export?fmt=csv")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("text/csv"))
        self.assertIn("attachment", headers["Content-Disposition"])
        self.assertIn(".csv", headers["Content-Disposition"])
        self.assertTrue(body.startswith(b"\xef\xbb\xbf"))
        text = body.decode("utf-8-sig")
        self.assertIn("rowid,time,code,name,who,score,text,why,sig,starred,is_read,tags,note,feedback", text)
        self.assertIn("'=SUM(A1) 公式注入教程", text)
        self.assertIn("备注一", text)
        status, headers, body = panel.local_request("GET", "/api/export?fmt=md&rowids=1")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("text/markdown"))
        text = body.decode("utf-8")
        self.assertFalse(body.startswith(b"\xef\xbb\xbf"))
        self.assertTrue(text.startswith("# QQ 精品消息导出"))
        self.assertIn("备注：备注一", text)
        status, _h, body = panel.local_request("GET", "/api/export?fmt=xml")
        self.assertEqual(status, 500)
        self.assertIn("导出格式只支持 csv/json/md", json.loads(body.decode("utf-8"))["error"])


class BatchStateTests(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.con.row_factory = sqlite3.Row
        self.con.executescript("""
        create table msg(rowid integer primary key, code integer, ts integer, uid text, text text);
        create table hit(rowid integer primary key, code integer, name text, ts integer,
            who text, text text, score integer, why text, sig text);
        create table cand(rowid integer primary key, code integer, name text, ts integer,
            uid text, who text, text text, sig text, judged integer default 0,
            score integer, why text);
        insert into msg(rowid,code,ts,uid,text) values(1,123,100,'u1','a'),
            (2,123,100,'u2','b'),(3,123,100,'u3','c');
        """)
        user_features.ensure_schema(self.con)

    def tearDown(self):
        self.con.close()

    def test_batch_update_fields_tags_and_missing_rows(self):
        db = self.con
        states = user_features.batch_update_state(
            db, [1, 2, "1", "x", -1, 0],
            {"starred": True, "is_read": True, "feedback": 5, "note": "批量",
             "tags_add": ["教程", "重点"], "bogus": "ignored"})
        self.assertEqual([s["rowid"] for s in states], ["1", "2"])
        first = states[0]
        self.assertEqual((first["starred"], first["is_read"], first["manual_unread"],
                          first["feedback"], first["note"], first["tags"]),
                         (1, 1, 0, 1, "批量", "教程,重点"))

        states = user_features.batch_update_state(
            db, [1], {"tags_add": " 补充，重点; 标签\n补充 "})
        self.assertEqual(states[0]["tags"], "教程,重点,补充,标签")
        states = user_features.batch_update_state(db, [1], {"tags_remove": "教程，不存在"})
        self.assertEqual(states[0]["tags"], "重点,补充,标签")
        states = user_features.batch_update_state(db, [1], {"is_read": False})
        self.assertEqual((states[0]["is_read"], states[0]["manual_unread"]), (0, 1))
        self.assertEqual(states[0]["tags"], "重点,补充,标签")
        states = user_features.batch_update_state(db, [1], {"tags_remove": ["重点", "补充", "标签"]})
        self.assertEqual(states[0]["tags"], "")
        states = user_features.batch_update_state(db, [1], {"feedback": -9})
        self.assertEqual(states[0]["feedback"], -1)
        states = user_features.batch_update_state(db, [1], {"feedback": "abc"})
        self.assertEqual(states[0]["feedback"], 0)
        states = user_features.batch_update_state(db, [1], {"note": "x" * 4500})
        self.assertEqual(len(states[0]["note"]), 4000)

        self.assertEqual([s["rowid"] for s in user_features.batch_update_state(
            db, [999, 1], {"starred": True})], ["1"])
        self.assertEqual(user_features.batch_update_state(db, [999], {"starred": True}), [])

    def test_batch_update_validation(self):
        db = self.con
        with self.assertRaises(ValueError) as cm:
            user_features.batch_update_state(db, [], {"starred": True})
        self.assertEqual(str(cm.exception), "没有选中消息")
        with self.assertRaises(ValueError) as cm:
            user_features.batch_update_state(db, list(range(1, 502)), {"starred": True})
        self.assertEqual(str(cm.exception), "一次最多批量处理 500 条")
        with self.assertRaises(ValueError) as cm:
            user_features.batch_update_state(db, [1], "x")
        self.assertEqual(str(cm.exception), "参数必须是对象")
        for payload in ({}, {"bogus": 1}, {"tags_add": []}):
            with self.assertRaises(ValueError) as cm:
                user_features.batch_update_state(db, [1], payload)
            self.assertEqual(str(cm.exception), "没有可更新的字段")


class PanelBatchRouteTests(FeatureBase):
    def setUp(self):
        super().setUp()
        self.make_db()
        con = self._open_db()
        con.execute("insert into msg(rowid,code,ts,uid,text) values(1,123,100,'u1','a')")
        con.execute("insert into msg(rowid,code,ts,uid,text) values(2,123,100,'u2','b')")
        con.commit()
        con.close()

    def _post(self, path, payload):
        return panel.local_request("POST", path, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def test_batch_route_success_and_errors(self):
        status, _h, body = self._post(
            "/api/msg_state/batch",
            {"rowids": [1, 2], "starred": True, "tags_add": ["x"]})
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertEqual(data["updated"], 2)
        self.assertEqual([s["rowid"] for s in data["states"]], ["1", "2"])
        self.assertEqual(data["states"][0]["tags"], "x")
        con = self._open_db()
        row = con.execute("select starred,tags from user_msg_state where rowid=1").fetchone()
        self.assertEqual((row["starred"], row["tags"]), (1, "x"))
        con.close()

        status, _h, body = self._post("/api/msg_state/batch", {"rowids": []})
        self.assertEqual(status, 400)
        data = json.loads(body.decode("utf-8"))
        self.assertFalse(data["ok"])
        self.assertEqual(data["error"], "没有选中消息")
        status, _h, body = panel.local_request("POST", "/api/msg_state/batch", b"[]")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body.decode("utf-8"))["error"], "请求必须是对象")

        with mock.patch.object(panel, "DB", os.path.join(self.folder, "missing.sqlite")):
            status, _h, body = self._post("/api/msg_state/batch", {"rowids": [1], "starred": True})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body.decode("utf-8"))["error"], "还没有工作库，先完成首次导出")


class ReportFeatureTests(unittest.TestCase):
    def test_digest_uses_full_group_stats_not_just_limit_rows(self):
        con = _report_db()
        now = int(time.time())
        for i in range(205):
            _insert_hit(con, i + 1, 1, "大群", now - 10, score=80)
        for j in range(15):
            _insert_hit(con, 206 + j, 2, "小群", now - 10, score=95)
        con.commit()
        text, rows = report_features.digest_markdown(con, 24)
        self.assertEqual(len(rows), 200)
        self.assertIn("共 220 条精品，涉及 2 个群；下方按分数展示前 10 条。", text)
        self.assertIn("- 大群：205 条，最高 80 分", text)
        self.assertIn("- 小群：15 条，最高 95 分", text)
        self.assertEqual(text.count("### "), 10)
        self.assertEqual(rows[0]["score"], 95)

    def test_digest_fewer_rows_and_empty_text(self):
        con = _report_db()
        now = int(time.time())
        for i, score in enumerate((50, 60, 70, 80), 1):
            _insert_hit(con, i, 1, "群A", now - 10, score=score)
        con.commit()
        text, rows = report_features.digest_markdown(con, 24)
        self.assertEqual(len(rows), 4)
        self.assertIn("下方按分数展示前 4 条。", text)
        self.assertEqual(text.count("### "), 4)
        text, rows = report_features.digest_markdown(con, 24, groups=[999])
        self.assertEqual(rows, [])
        self.assertIn("共 0 条精品，涉及 0 个群；下方按分数展示前 0 条。", text)
        self.assertIn("这段时间没有达到阈值的精品消息。", text)

    def test_digest_filters_keywords_min_score_groups_title_and_hours(self):
        con = _report_db()
        now = int(time.time())
        _insert_hit(con, 1, 1, "A", now - 60, who="甲", text="alpha部署教程", score=90, why="好")
        _insert_hit(con, 2, 2, "B", now - 120, who="乙", text="beta闲聊", score=80, why="教程相关")
        _insert_hit(con, 3, 1, "A", now - 180, who="丙", text="gamma部署", score=50, why="低分")
        _insert_hit(con, 4, 3, "C", now - 10 * 86400, who="丁", text="delta部署", score=95, why="旧")
        con.commit()
        text, rows = report_features.digest_markdown(
            con, 24, groups=[1, 2], keywords="部署,教程", min_score=60, title="自定义标题")
        self.assertEqual([r["rowid"] for r in rows], [1, 2])
        self.assertTrue(text.startswith("# 自定义标题\n"))
        self.assertIn("筛选条件：最低分 60；限定 2 个群；关键词 部署 / 教程", text)
        self.assertIn("- A：1 条，最高 90 分", text)
        self.assertIn("- B：1 条，最高 80 分", text)
        self.assertEqual(text.count("### "), 2)
        all_text, all_rows = report_features.digest_markdown(con, 9999)
        self.assertEqual(len(all_rows), 4)
        self.assertIn("# QQ 群精品消息日报（近 9999 小时）", all_text)
        self.assertNotIn("筛选条件：", all_text)

    def test_topic_keywords(self):
        self.assertEqual(report_features.topic_keywords({"keywords": [" a ", "b", "a", ""]}),
                         ["a", "b", "a"])
        self.assertEqual(report_features.topic_keywords({"keywords": "部署，教程;实测\n\n部署"}),
                         ["部署", "教程", "实测", "部署"])
        self.assertEqual(len(report_features.topic_keywords(
            {"keywords": [str(i) for i in range(12)]})), 10)
        self.assertEqual(report_features.topic_keywords({"keywords": 123}), [])
        self.assertEqual(report_features.topic_keywords(None), [])

    def test_write_daily_digest_files_slug_and_retention(self):
        con = _report_db()
        _insert_hit(con, 1, 1, "A", int(time.time()) - 10, text="部署教程", score=90, why="好")
        con.commit()
        cfg = {"topics": [
            {"name": 'AI/部署 专题:测试?*"<>|', "keywords": ["部署"], "groups": [],
             "min_score": 0, "days": 7},
            {"name": "pure", "keywords": [], "groups": [1], "min_score": 0, "days": 7},
        ]}
        with tempfile.TemporaryDirectory() as folder:
            for i in range(125):
                with open(os.path.join(folder, f"aaa-{i:03d}.md"), "w", encoding="utf-8") as handle:
                    handle.write("x")
            files = report_features.write_daily_digest(
                con, cfg, folder, date_stamp="20261225", now=1700000000)
            self.assertEqual(len(files), 3)
            names = [os.path.basename(f) for f in files]
            self.assertEqual(names[0], "digest-20261225.md")
            self.assertTrue(names[1].startswith("topic-AI_"))
            self.assertTrue(names[1].endswith("-20261225.md"))
            self.assertEqual(names[2], "topic-pure-20261225.md")
            for name in names:
                self.assertTrue(os.path.isfile(os.path.join(folder, name)))
            slug_name = names[1]
            for ch in '\\/:*?"<>| ':
                self.assertNotIn(ch, slug_name)
            with open(files[0], encoding="utf-8") as handle:
                digest = handle.read()
            self.assertIn("# QQ 群精品消息日报（近 24 小时）", digest)
            self.assertIn("部署教程", digest)
            with open(files[1], encoding="utf-8") as handle:
                topic_text = handle.read()
            self.assertTrue(topic_text.startswith('# 专题日报 · AI/部署 专题:测试?*"<>|'))
            self.assertIn("筛选条件：关键词 部署", topic_text)
            with open(files[2], encoding="utf-8") as handle:
                pure_text = handle.read()
            self.assertIn("限定 1 个群", pure_text)
            md_files = [n for n in os.listdir(folder) if n.endswith(".md")]
            self.assertEqual(len(md_files), 120)
            self.assertFalse(os.path.exists(os.path.join(folder, "aaa-007.md")))
            self.assertTrue(os.path.exists(os.path.join(folder, "aaa-008.md")))
            self.assertTrue(os.path.exists(os.path.join(folder, "aaa-124.md")))
            self.assertTrue(os.path.exists(os.path.join(folder, "digest-20261225.md")))

    def test_export_rows_rowids_formats_and_formula_escape(self):
        con = _report_db()
        now = int(time.time())
        _insert_hit(con, 1, 1, "A", now - 10, text="第一条 alpha", score=90, why="好")
        _insert_hit(con, 2, 2, "B", now - 20, text="第二条 beta", score=10, why="差")
        _insert_hit(con, 3, 1, "A", now - 10 * 86400, text="第三条 gamma", score=99, why="旧")
        con.execute("insert into user_msg_state(rowid,starred,note) values(1,1,'备注一')")
        con.commit()

        body, ctype, ext = report_features.export_rows(
            con, days=1, min_score=80, group=1, fmt="json", rowids=[2, "bad"])
        self.assertEqual(ext, "json")
        self.assertIn("application/json", ctype)
        rows = json.loads(body)
        self.assertEqual([r["rowid"] for r in rows], ["2"])
        self.assertEqual((rows[0]["score"], rows[0]["note"]), (10, ""))
        self.assertTrue(rows[0]["time"])

        md, ctype, ext = report_features.export_rows(
            con, days=1, min_score=80, group=1, fmt="md", rowids=[1])
        self.assertEqual(ext, "md")
        self.assertIn("text/markdown", ctype)
        self.assertIn("# QQ 精品消息导出", md)
        self.assertIn("共 1 条", md)
        self.assertIn("第一条 alpha", md)
        self.assertIn("备注：备注一", md)
        self.assertNotIn("第三条", md)

        csv_text, ctype, ext = report_features.export_rows(con, fmt="csv", rowids=[1])
        self.assertEqual(ext, "csv")
        self.assertIn("text/csv", ctype)
        lines = csv_text.splitlines()
        self.assertEqual(lines[0], "rowid,time,code,name,who,score,text,why,sig,starred,is_read,tags,note,feedback")
        self.assertIn("备注一", csv_text)

        fallback, _ctype, ext = report_features.export_rows(
            con, days=1, min_score=80, group=1, fmt="json", rowids=["bad"])
        self.assertEqual(ext, "json")
        self.assertEqual([r["rowid"] for r in json.loads(fallback)], ["1"])

        with self.assertRaises(ValueError) as cm:
            report_features.export_rows(con, fmt="xml")
        self.assertIn("导出格式只支持 csv/json/md", str(cm.exception))

    def test_build_backup_version_two(self):
        con = _report_db()
        con.execute("insert into user_msg_state(rowid,starred,note) values(1,1,'n')")
        con.execute("insert into msg_voice(rowid,md5,duration,status,text,error,updated) "
                    "values(1,'m',3,'done','t','',10)")
        con.execute("insert into msg_voice(rowid,md5,duration,status,text,error,updated) "
                    "values(2,'m2',0,'pending','','',0)")
        con.commit()
        data = report_features.build_backup(con)
        self.assertEqual(data["version"], 2)
        self.assertEqual(len(data["message_state"]), 1)
        self.assertEqual(data["message_state"][0]["rowid"], "1")
        self.assertEqual(len(data["voice_transcripts"]), 1)
        voice = data["voice_transcripts"][0]
        self.assertEqual((voice["rowid"], voice["status"], voice["text"]), ("1", "done", "t"))
        self.assertNotIn("path", voice)
        self.assertNotIn("sha256", voice)
        self.assertNotIn("config", data)
        self.assertNotIn("providers", data)
        self.assertNotIn("active_provider", data)

        data2 = report_features.build_backup(
            con, cfg={"score_min": 70},
            providers=[{"id": "p", "base": "http://x", "key": "SECRET"}], active_provider="p")
        self.assertEqual(data2["config"], {"score_min": 70})
        self.assertEqual(data2["providers"], [{"id": "p", "base": "http://x", "key": "SECRET"}])
        self.assertEqual(data2["active_provider"], "p")

    def test_preview_restore_counts_and_validation(self):
        con = _report_db()
        con.executescript("""
        insert into msg(rowid,code,ts) values(1,1,1),(2,1,1),(3,1,1);
        insert into user_msg_state(rowid,is_read,manual_unread,starred,tags,note,
            feedback,feedback_reason,updated)
            values(1,0,0,0,'','',0,'',0),
                   (2,1,0,0,'','',0,'',0);
        insert into msg_voice(rowid,md5,path,sha256,duration,status,text,error,updated)
            values(1,'old','p1','s1',1,'done','oldtext','',0);
        """)
        con.commit()
        data = {
            "version": 2, "exported": 1700000000, "config": {"score_min": 70},
            "message_state": [
                {"rowid": "1", "is_read": 0, "manual_unread": 0, "starred": 1,
                 "tags": "教程", "note": "n1", "feedback": 1, "feedback_reason": "好",
                 "updated": 111},
                {"rowid": "2", "is_read": 1, "manual_unread": 0, "starred": 0,
                 "tags": "", "note": "", "feedback": 0, "feedback_reason": "",
                 "updated": 222},
                {"rowid": "3", "is_read": 0, "manual_unread": 0, "starred": 0,
                 "tags": "", "note": "", "feedback": 0, "feedback_reason": "",
                 "updated": 333},
                {"rowid": "999999", "starred": 1},
                {"rowid": "bad"},
            ],
            "voice_transcripts": [
                {"rowid": "1", "md5": "new", "duration": 4, "status": "done",
                 "text": "newtext", "error": "", "updated": 5},
                {"rowid": "2", "md5": "m2", "duration": 3, "status": "done",
                 "text": "v2", "error": "", "updated": 6},
                {"rowid": "0", "status": "done"},
            ],
        }
        info = report_features.preview_restore(con, data)
        self.assertEqual(info, {
            "version": 2, "exported": 1700000000,
            "state": {"total": 4, "new": 2, "changed": 1, "same": 1},
            "voice": {"total": 2, "new": 1, "changed": 1, "same": 0},
            "orphan": 1,
            "config": {"present": True, "keys": 1},
        })
        with self.assertRaises(ValueError) as cm:
            report_features.preview_restore(con, "x")
        self.assertEqual(str(cm.exception), "备份文件内容不是对象")
        for bad in ({"message_state": "x", "voice_transcripts": []},
                    {"message_state": [], "voice_transcripts": {}}):
            with self.assertRaises(ValueError) as cm:
                report_features.preview_restore(con, bad)
            self.assertEqual(str(cm.exception), "备份文件缺少 message_state / voice_transcripts 列表")

    def test_restore_state_overwrite_missing_and_orphans(self):
        backup = {
            "message_state": [
                {"rowid": "1", "is_read": 1, "manual_unread": 0, "starred": 1,
                 "tags": "教程", "note": "恢复备注", "feedback": 2,
                 "feedback_reason": "好", "updated": 111},
                {"rowid": "2", "is_read": 0, "manual_unread": 1, "starred": 0,
                 "tags": "", "note": "", "feedback": -3, "feedback_reason": "",
                 "updated": 222},
                {"rowid": "999999", "is_read": 0, "manual_unread": 0, "starred": 1,
                 "tags": "", "note": "", "feedback": 0, "feedback_reason": "",
                 "updated": 333},
            ],
            "voice_transcripts": [
                {"rowid": "1", "md5": "newmd5", "duration": 12, "status": "done",
                 "text": "新的转写", "error": "", "updated": 444},
                {"rowid": "2", "md5": "m2", "duration": 5, "status": "done",
                 "text": "第二条语音", "error": "", "updated": 555},
            ],
        }

        def seeded():
            con = _report_db()
            con.executescript("""
            insert into msg(rowid,code,ts) values(1,1,1),(2,1,1),(3,1,1);
            insert into user_msg_state(rowid,is_read,starred,tags,note,feedback,updated)
                values(1,0,0,'old','old note',0,0),(2,0,0,'','','',0);
            insert into msg_voice(rowid,md5,path,sha256,duration,status,text,error,updated)
                values(1,'oldmd5','p1','sha-old',1,'done','旧转写','',0);
            """)
            con.commit()
            return con

        con = seeded()
        stats = report_features.restore_state(con, backup, "overwrite")
        self.assertEqual(stats, {"state": 2, "state_skipped": 1, "voice": 2, "voice_skipped": 0})
        r1 = con.execute("select * from user_msg_state where rowid=1").fetchone()
        self.assertEqual((r1["is_read"], r1["manual_unread"], r1["starred"], r1["tags"],
                          r1["note"], r1["feedback"], r1["feedback_reason"], r1["updated"]),
                         (1, 0, 1, "教程", "恢复备注", 1, "好", 111))
        r2 = con.execute("select is_read,manual_unread,feedback,updated from user_msg_state "
                         "where rowid=2").fetchone()
        self.assertEqual(tuple(r2), (0, 1, -1, 222))
        self.assertIsNone(con.execute("select 1 from user_msg_state where rowid=999999").fetchone())
        v1 = con.execute("select * from msg_voice where rowid=1").fetchone()
        self.assertEqual((v1["md5"], v1["duration"], v1["status"], v1["text"], v1["updated"],
                          v1["path"], v1["sha256"]),
                         ("newmd5", 12, "done", "新的转写", 444, "p1", "sha-old"))
        v2 = con.execute("select md5,text,path,sha256 from msg_voice where rowid=2").fetchone()
        self.assertEqual((v2["md5"], v2["text"], v2["path"], v2["sha256"]),
                         ("m2", "第二条语音", None, None))

        con = seeded()
        stats = report_features.restore_state(con, backup, "missing")
        self.assertEqual(stats, {"state": 0, "state_skipped": 3, "voice": 1, "voice_skipped": 1})
        r1 = con.execute("select starred,note from user_msg_state where rowid=1").fetchone()
        self.assertEqual((r1["starred"], r1["note"]), (0, "old note"))
        self.assertEqual(con.execute("select text from msg_voice where rowid=1").fetchone()[0], "旧转写")
        self.assertEqual(con.execute("select text from msg_voice where rowid=2").fetchone()[0], "第二条语音")

        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        stats = report_features.restore_state(con, backup, "overwrite")
        self.assertEqual(stats, {"state": 3, "state_skipped": 0, "voice": 2, "voice_skipped": 0})
        r999 = con.execute("select starred,feedback from user_msg_state where rowid=999999").fetchone()
        self.assertEqual((r999["starred"], r999["feedback"]), (1, 0))
        self.assertEqual(con.execute("select text from msg_voice where rowid=2").fetchone()[0], "第二条语音")

        for bad_mode in ("bad", "OVERWRITE"):
            with self.assertRaises(ValueError) as cm:
                report_features.restore_state(con, backup, bad_mode)
            self.assertEqual(str(cm.exception), "恢复模式只支持 overwrite / missing")
        with self.assertRaises(ValueError) as cm:
            report_features.restore_state(con, "x")
        self.assertEqual(str(cm.exception), "备份文件内容不是对象")


class PanelConfigTests(FeatureBase):
    def setUp(self):
        super().setUp()

    def test_save_cfg_new_fields_backup_and_normalization(self):
        original = b'{"keep_days": 25, "signal_words": ["\xe6\x95\x99\xe7\xa8\x8b"]}'
        with open(self.cfg_path, "wb") as handle:
            handle.write(original)
        payload = {
            "score_prompt": '  只输出 {"score": 80, "why": "好"}  ',
            "topics": [{"name": " 专题A ", "keywords": "部署,教程，部署\n实测",
                        "groups": [456, 123, 123], "min_score": 70, "days": 3}],
            "backup_auto": True, "backup_keep": "10",
            "digest_auto": 1, "digest_hour": "25",
            "ocr_url": " http://127.0.0.1:1224/ ",
        }
        result = panel.save_cfg(payload)
        self.assertTrue(result["ok"])
        self.assertTrue(result["backup"].startswith("config.json.bak-"))
        backup_path = os.path.join(self.folder, result["backup"])
        self.assertTrue(os.path.isfile(backup_path))
        with open(backup_path, "rb") as handle:
            self.assertEqual(handle.read(), original)
        with open(self.cfg_path, encoding="utf-8") as handle:
            saved = json.load(handle)
        self.assertEqual(saved, result["cfg"])
        self.assertEqual(saved["score_prompt"], '只输出 {"score": 80, "why": "好"}')
        self.assertEqual(saved["topics"], [{"name": "专题A", "keywords": ["部署", "教程", "实测"],
                                            "groups": [123, 456], "min_score": 70, "days": 3}])
        self.assertEqual((saved["backup_auto"], saved["backup_keep"]), (True, 10))
        self.assertEqual((saved["digest_auto"], saved["digest_hour"]), (True, 23))
        self.assertEqual(saved["ocr_url"], "http://127.0.0.1:1224")
        self.assertEqual(saved["keep_days"], 25)
        self.assertEqual(saved["signal_words"], ["教程"])

    def test_save_cfg_validates_new_fields(self):
        topics20 = [{"name": f"t{i}", "groups": [1]} for i in range(21)]
        cases = [
            ({"score_prompt": 123}, "score_prompt 必须是字符串"),
            ({"score_prompt": "请打分"}, "JSON 输出要求"),
            ({"score_prompt": "x" * 8001}, "过长"),
            ({"topics": "bad"}, "topics 必须是列表"),
            ({"topics": topics20}, "专题最多 20 个"),
            ({"topics": ["bad"]}, "专题格式不正确"),
            ({"topics": [{"name": "", "groups": [1]}]}, "专题名称必填"),
            ({"topics": [{"name": "x" * 41, "groups": [1]}]}, "不超过 40"),
            ({"topics": [{"name": "a", "groups": [1]}, {"name": "a", "groups": [2]}]},
             "专题名称重复：a"),
            ({"topics": [{"name": "a", "keywords": 123, "groups": [1]}]}, "关键词格式不正确"),
            ({"topics": [{"name": "a", "keywords": [str(i) for i in range(11)]}]}, "最多 10 个"),
            ({"topics": [{"name": "a", "keywords": ["x" * 41]}]}, "关键词过长"),
            ({"topics": [{"name": "a", "groups": ["abc"]}]}, "群号必须是数字"),
            ({"topics": [{"name": "a", "groups": [1], "min_score": "abc"}]}, "最低分必须是整数"),
            ({"topics": [{"name": "a", "groups": [1], "min_score": 101}]}, "0-100"),
            ({"topics": [{"name": "a", "groups": [1], "days": "abc"}]}, "天数必须是整数"),
            ({"topics": [{"name": "a", "groups": [1], "days": 31}]}, "1-30"),
            ({"topics": [{"name": "a"}]}, "至少需要关键词"),
            ({"backup_keep": "abc"}, "backup_keep 必须是整数"),
            ({"digest_hour": "abc"}, "digest_hour 必须是整数"),
            ({"ocr_url": "abc"}, "ocr_url 要填 http:// 或 https://"),
            ({"ocr_url": 123}, "ocr_url 必须是字符串"),
            ({"bogus": 1}, "不认识的字段"),
        ]
        for payload, expected in cases:
            result = panel.save_cfg(payload)
            self.assertFalse(result["ok"], payload)
            self.assertIn(expected, result["error"], payload)
        self.assertFalse(os.path.exists(self.cfg_path))

    def test_save_cfg_clamps_and_minimal_topic(self):
        result = panel.save_cfg({"topics": [{"name": "仅最低分", "min_score": "60"}]})
        self.assertTrue(result["ok"])
        self.assertEqual(result["cfg"]["topics"], [{"name": "仅最低分", "keywords": [],
                                                    "groups": [], "min_score": 60, "days": 7}])
        for payload, key, expected in (
                ({"backup_keep": 0}, "backup_keep", 1),
                ({"backup_keep": 100}, "backup_keep", 60),
                ({"digest_hour": -5}, "digest_hour", 0),
                ({"digest_hour": 30}, "digest_hour", 23),
                ({"ocr_url": ""}, "ocr_url", ""),
                ({"score_prompt": ""}, "score_prompt", ""),
                ({"topics": []}, "topics", [])):
            result = panel.save_cfg(payload)
            self.assertTrue(result["ok"], payload)
            self.assertEqual(result["cfg"][key], expected)

    def test_q_setup_probe_route_and_failures(self):
        self.make_db()
        now = int(time.time())
        con = self._open_db()
        con.execute("insert into msg(rowid,code,ts,uid,text) values(1,123,?,'u1','a')", (now,))
        con.execute("insert into msg(rowid,code,ts,uid,text) values(2,123,?,'u2','b')", (now,))
        con.commit()
        con.close()
        self._write_cfg({"groups": [123]})
        with open(os.path.join(self.folder, "db_key.json"), "w", encoding="utf-8") as handle:
            json.dump({"key_expr": "x"}, handle)
        opener = mock.MagicMock()
        opener.open.return_value = FakeResponse({"data": [{"id": "m1"}, {"id": "m2"}]})
        with mock.patch.object(model, "BASE", "http://127.0.0.1:9999/v1"), \
                mock.patch.dict(os.environ, {"LLAMA_MODEL": "test-model"}), \
                mock.patch.object(model, "api_key", return_value="k"), \
                mock.patch.object(qq_paths, "status", return_value={"effective": "D:\\QQ_file\\10001\\nt_qq"}), \
                mock.patch.object(panel, "_opener", return_value=opener):
            res = panel.q_setup({})
        steps = {s["id"]: s for s in res["steps"]}
        self.assertEqual(list(steps), ["qq_dir", "location", "decrypt", "export", "groups", "model"])
        self.assertTrue(steps["qq_dir"]["ok"])
        self.assertEqual(steps["qq_dir"]["detail"], "QQ 数据目录：D:\\QQ_file\\10001\\nt_qq")
        self.assertEqual(steps["qq_dir"]["action"], "settings:qq")
        self.assertTrue(res["ok"])
        self.assertTrue(res["db_exists"])
        self.assertEqual(res["work"], self.folder)
        self.assertTrue(res["key_present"])
        self.assertEqual(res["groups"], 1)
        self.assertEqual(steps["location"]["detail"], f"工作目录：{self.folder}；缓存目录：{self.folder}")
        self.assertEqual(steps["location"]["action"], "settings:cache")
        self.assertEqual(steps["decrypt"]["detail"], "已取得解密密钥（不显示内容）")
        self.assertEqual(steps["export"]["detail"], "工作库已就绪（明文消息 2 条）")
        self.assertEqual(steps["groups"]["detail"], "已选 1 个群")
        self.assertEqual(steps["model"]["detail"], "已连通 http://127.0.0.1:9999/v1（2 个模型）")
        req = opener.open.call_args[0][0]
        self.assertEqual(req.full_url, "http://127.0.0.1:9999/v1/models")
        headers = {k.lower(): v for k, v in req.header_items()}
        self.assertEqual(headers["authorization"], "Bearer k")
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 2)

        with mock.patch.object(model, "BASE", "http://127.0.0.1:9999/v1"), \
                mock.patch.dict(os.environ, {"LLAMA_MODEL": "test-model"}), \
                mock.patch.object(qq_paths, "status", return_value={"effective": "D:\\QQ_file\\10001\\nt_qq"}), \
                mock.patch.object(panel, "_opener") as no_open:
            status, _h, body = panel.local_request("GET", "/api/setup?probe=0")
        self.assertEqual(status, 200)
        no_open.assert_not_called()
        data = json.loads(body.decode("utf-8"))
        model_step = next(s for s in data["steps"] if s["id"] == "model")
        self.assertEqual(model_step["detail"], "http://127.0.0.1:9999/v1 / test-model（未探测）")
        self.assertTrue(model_step["ok"])

        bad_opener = mock.MagicMock()
        bad_opener.open.side_effect = OSError("refused")
        with mock.patch.object(model, "BASE", "http://127.0.0.1:9999/v1"), \
                mock.patch.object(model, "api_key", return_value=""), \
                mock.patch.object(panel, "_opener", return_value=bad_opener):
            res = panel.q_setup({})
        model_step = next(s for s in res["steps"] if s["id"] == "model")
        self.assertFalse(model_step["ok"])
        self.assertEqual(model_step["detail"], "连不上 http://127.0.0.1:9999/v1：OSError")
        self.assertFalse(res["ok"])

    def test_q_setup_missing_db_key_groups_and_tables(self):
        self._write_cfg({"groups": []})
        bad_opener = mock.MagicMock()
        bad_opener.open.side_effect = OSError("refused")
        qq_state = {"effective": ""}
        with mock.patch.object(panel, "DB", os.path.join(self.folder, "missing.sqlite")), \
                mock.patch.object(model, "BASE", "http://127.0.0.1:9999/v1"), \
                mock.patch.object(model, "api_key", return_value=""), \
                mock.patch.object(qq_paths, "status", side_effect=lambda: qq_state), \
                mock.patch.object(panel, "_opener", return_value=bad_opener):
            res = panel.q_setup({"probe": ["1"]})
        steps = {s["id"]: s for s in res["steps"]}
        self.assertFalse(res["ok"])
        self.assertFalse(res["db_exists"])
        self.assertFalse(res["key_present"])
        self.assertEqual(res["groups"], 0)
        self.assertEqual(steps["export"]["detail"], "还没有工作库 work/qqchat.sqlite，先做首次导出")
        self.assertIn("缺少 work/db_key.json", steps["decrypt"]["detail"])
        self.assertIn("还没勾选群", steps["groups"]["detail"])
        self.assertFalse(steps["qq_dir"]["ok"])
        self.assertIn("没找到 QQ 的 nt_qq 目录", steps["qq_dir"]["detail"])
        self.assertTrue(steps["model"]["detail"].startswith("连不上 http://127.0.0.1:9999/v1"))

        partial_path = os.path.join(self.folder, "partial.sqlite")
        partial = sqlite3.connect(partial_path)
        partial.executescript("create table msg(rowid integer primary key, code integer, ts integer);"
                              "insert into msg values(1,123,100);")
        partial.commit()
        partial.close()
        self._write_cfg({"groups": [123]})
        with open(os.path.join(self.folder, "db_key.json"), "w", encoding="utf-8") as handle:
            json.dump({"key_expr": "x"}, handle)
        qq_state["effective"] = "D:\\QQ_file\\10001\\nt_qq"
        with mock.patch.object(panel, "DB", partial_path), \
                mock.patch.object(model, "BASE", "http://127.0.0.1:9999/v1"), \
                mock.patch.object(qq_paths, "status", side_effect=lambda: qq_state), \
                mock.patch.dict(os.environ, {"LLAMA_MODEL": "test-model"}):
            res = panel.q_setup({"probe": ["0"]})
        steps = {s["id"]: s for s in res["steps"]}
        self.assertTrue(res["db_exists"])
        self.assertFalse(res["ok"])
        self.assertEqual(steps["export"]["detail"],
                         "工作库缺少表：cand, grp, hit, person（重新运行导出）")
        self.assertEqual(steps["model"]["detail"], "http://127.0.0.1:9999/v1 / test-model（未探测）")
        self.assertTrue(steps["model"]["ok"])





def _cand_columns_sql():
    return ("insert into cand(rowid,code,name,ts,uid,who,text,sig,judged,score,why,tries,err) "
            "values(?,?,?,?,?,?,?,'',?,?,?,?,?)")


class PanelWorkbenchScoreTests(FeatureBase):
    def setUp(self):
        super().setUp()
        self.make_db()

    def _post(self, path, payload):
        return panel.local_request(
            "POST", path, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def test_q_workbench_counts_rows_and_model_info(self):
        con = self._open_db()
        now = int(time.time())
        con.executemany(_cand_columns_sql(), [
            (1, 123, "群A", now - 10, "u1", "甲", "消息1", -1, 40, "旧理由", 3, "e1"),
            (2, 456, "", now - 20, "u2", "乙", "消息2", 0, None, "", 1, "漏答"),
            (3, 123, "群A", now - 30, "u3", "丙", "消息3", 1, 80, "好", 0, ""),
            (4, 123, "", now - 40, "u4", "丁", "消息4", -1, 0, "", 3, "e4"),
        ])
        con.commit()
        con.close()
        _ = None
        self._write_cfg({"score_prompt": "CUSTOM", "score_min": 77})
        with mock.patch.object(model, "BASE", "http://127.0.0.1:9/v1"), \
                mock.patch.dict(os.environ, {"LLAMA_MODEL": "test-model"}):
            res = panel.q_workbench({})
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["counts"], {"pending": 1, "failed": 2, "done": 1, "hits": 0})
        self.assertEqual([r["rowid"] for r in res["rows"]], ["1", "4"])
        first = res["rows"][0]
        self.assertEqual((first["gname"], first["tries"], first["err"]),
                         ("群A", 3, "e1"))
        self.assertEqual((first["score"], first["why"]), (40, "旧理由"))
        self.assertIsInstance(first["ts"], int)
        last = res["rows"][1]
        self.assertEqual((last["gname"], last["tries"], last["err"]), ("123", 3, "e4"))
        self.assertEqual((last["score"], last["why"]), (0, ""))
        self.assertEqual(res["prompt"], "CUSTOM")
        self.assertEqual(res["default_prompt"], model.PROMPT_HEAD)
        self.assertEqual(res["model"], {"base": "http://127.0.0.1:9/v1", "name": "test-model"})
        self.assertEqual(res["score_min"], 77)

        pending = panel.q_workbench({"status": ["pending"]})
        self.assertEqual([r["rowid"] for r in pending["rows"]], ["2"])
        self.assertEqual(pending["rows"][0]["gname"], "456")
        done = panel.q_workbench({"status": ["done"]})
        self.assertEqual([r["rowid"] for r in done["rows"]], ["3"])
        fallback = panel.q_workbench({"status": ["bogus"], "limit": ["1"], "offset": ["1"]})
        self.assertEqual(fallback["status"], "failed")
        self.assertEqual([r["rowid"] for r in fallback["rows"]], ["4"])
        self.assertEqual(panel.q_workbench({"limit": ["bad"], "offset": ["-3"]})["rows"][0]["rowid"], "1")

    def test_q_workbench_legacy_schema_without_tries_err(self):
        old_path = os.path.join(self.folder, "legacy_wb.sqlite")
        old = sqlite3.connect(old_path)
        old.executescript("""
        create table cand(rowid integer primary key, code integer, name text, ts integer,
            uid text, who text, text text, sig text, judged integer default 0,
            score integer, why text);
        create table hit(rowid integer primary key, code integer, name text, ts integer,
            who text, text text, score integer, why text, sig text);
        insert into cand values(7,321,'',500,'u','甲','旧消息','',-1,0,'');
        """)
        old.commit()
        old.close()
        with mock.patch.object(panel, "DB", old_path):
            res = panel.q_workbench({})
        self.assertEqual(res["counts"], {"pending": 0, "failed": 1, "done": 0, "hits": 0})
        row = res["rows"][0]
        self.assertEqual((row["rowid"], row["gname"], row["tries"], row["err"], row["score"]),
                         ("7", "321", 0, "", 0))

    def test_score_requeue_all_rowids_and_errors(self):
        con = self._open_db()
        now = int(time.time())
        con.executemany(_cand_columns_sql(), [
            (1, 123, "A", now - 10, "u", "甲", "t1", -1, 40, "bad", 3, "e1"),
            (2, 123, "A", now - 20, "u", "乙", "t2", -1, 0, "", 3, "e2"),
            (3, 123, "A", now - 30, "u", "丙", "t3", 0, None, "", 0, ""),
            (4, 123, "A", now - 40, "u", "丁", "t4", 1, 88, "good", 0, ""),
        ])
        _insert_hit(con, 4, 123, "A", now - 40, who="丁", text="t4", score=88, why="good")
        con.commit()
        con.close()

        res = panel.score_requeue({"rowids": ["4", 4, "bad", -5]})
        self.assertEqual(res, {"ok": True, "requeued": 1, "pending": 2, "failed": 2})
        con = self._open_db()
        row = con.execute("select judged,score,why,tries,err from cand where rowid=4").fetchone()
        self.assertEqual(tuple(row), (0, None, "", 0, ""))
        self.assertIsNone(con.execute("select 1 from hit where rowid=4").fetchone())
        con.close()

        res = panel.score_requeue({"all": True})
        self.assertEqual(res, {"ok": True, "requeued": 2, "pending": 4, "failed": 0})
        con = self._open_db()
        for rid in (1, 2):
            row = con.execute("select judged,score,why,tries,err from cand where rowid=?", (rid,)).fetchone()
            self.assertEqual(tuple(row), (0, None, "", 0, ""))
        con.close()

        self.assertEqual(panel.score_requeue({"rowids": [999]}),
                         {"ok": True, "requeued": 0, "pending": 4, "failed": 0})
        self.assertEqual(panel.score_requeue({"all": True}),
                         {"ok": True, "requeued": 0, "pending": 4, "failed": 0})

        for payload, expected in (
                ([], "请求必须是对象"),
                ({}, "需要 rowids 或 all=true"),
                ({"rowids": list(range(1, 502))}, "一次最多重评 500 条")):
            with self.assertRaises(ValueError) as cm:
                panel.score_requeue(payload)
            self.assertEqual(str(cm.exception), expected)
        with mock.patch.object(panel, "DB", os.path.join(self.folder, "missing.sqlite")):
            with self.assertRaises(ValueError) as cm:
                panel.score_requeue({"all": True})
            self.assertEqual(str(cm.exception), "还没有工作库，先完成首次导出")

    def test_score_preview_status_rows_group_min_and_missing(self):
        con = self._open_db()
        now = int(time.time())
        con.executemany(_cand_columns_sql(), [
            (1, 123, "群A", now - 100, "u1", "甲", "消息1", -1, 0, "", 3, "e"),
            (2, 456, "群B", now - 50, "u2", "乙", "消息2", 0, None, "", 0, ""),
            (3, 123, "群A", now - 30, "u3", "丙", "消息3", 1, 80, "旧理由", 0, ""),
            (4, 456, "群B", now - 200, "u4", "丁", "消息4", -1, 0, "", 3, "e"),
        ])
        con.commit()
        con.close()
        self._write_cfg({"group_rules": {"123": {"score_min": 75}}})
        judge = mock.MagicMock(return_value=(
            [{"i": 1, "score": 70, "why": "w1"},
             {"i": 2, "score": 0, "why": "漏答", "missing": True}], {"t": 1}))
        with mock.patch.object(model, "judge", judge):
            res = panel.score_preview({"status": "failed", "limit": 2, "prompt": "MYPROMPT"})
        self.assertTrue(res["ok"])
        self.assertTrue(res["prompt_used"])
        self.assertEqual(res["meta"], {"t": 1})
        self.assertEqual([i["rowid"] for i in res["items"]], ["1", "4"])
        first = res["items"][0]
        self.assertEqual((first["old_score"], first["old_why"], first["new_score"],
                          first["new_why"], first["missing"], first["score_min"],
                          first["old_hit"], first["new_hit"]),
                         (0, "", 70, "w1", False, 75, False, False))
        self.assertEqual((first["name"], first["who"], first["text"]), ("群A", "甲", "消息1"))
        second = res["items"][1]
        self.assertEqual((second["rowid"], second["score_min"], second["missing"],
                          second["new_score"], second["new_why"], second["new_hit"]),
                         ("4", 62, True, None, "漏答", False))
        judge.assert_called_once_with([("群A", "甲", "消息1"), ("群B", "丁", "消息4")],
                                      timeout=120, prompt="MYPROMPT")

        judge2 = mock.MagicMock(return_value=(
            [{"i": 1, "score": 80, "why": "new3"},
             {"i": 2, "score": 90, "why": "new2"}], {"t": 2}))
        with mock.patch.object(model, "judge", judge2):
            res = panel.score_preview({"rowids": ["3", "2", "3", "bad"], "status": "failed",
                                       "prompt": "   "})
        self.assertFalse(res["prompt_used"])
        self.assertEqual(res["meta"], {"t": 2})
        self.assertEqual([i["rowid"] for i in res["items"]], ["3", "2"])
        first = res["items"][0]
        self.assertEqual((first["old_score"], first["old_why"], first["old_hit"],
                          first["new_score"], first["new_hit"], first["score_min"]),
                         (80, "旧理由", True, 80, True, 75))
        second = res["items"][1]
        self.assertEqual((second["old_score"], second["old_why"], second["old_hit"],
                          second["new_score"], second["new_hit"], second["score_min"]),
                         (None, "", False, 90, True, 62))
        self.assertEqual(judge2.call_args.kwargs, {"timeout": 120, "prompt": None})
        self.assertEqual(judge2.call_args.args[0], [("群A", "丙", "消息3"), ("群B", "乙", "消息2")])

        judge3 = mock.MagicMock()
        with mock.patch.object(model, "judge", judge3):
            res = panel.score_preview({"rowids": [999]})
        self.assertEqual(res, {"ok": False, "error": "没有可预览的候选消息"})
        judge3.assert_not_called()

        with mock.patch.object(model, "judge", side_effect=RuntimeError("down")):
            res = panel.score_preview({"rowids": [1]})
        self.assertEqual(res, {"ok": False, "error": "RuntimeError: down"})
        with self.assertRaises(ValueError) as cm:
            panel.score_preview([])
        self.assertEqual(str(cm.exception), "请求必须是对象")

    def test_score_test_helpers(self):
        judge = mock.MagicMock(return_value=([{"i": 1, "score": 84, "why": "清晰"}], {"ms": 1}))
        with mock.patch.object(model, "judge", judge), \
                mock.patch.object(model, "BASE", "http://x/v1"), \
                mock.patch.dict(os.environ, {"LLAMA_MODEL": "test-model"}):
            res = panel.score_test("自定义文本", "CUSTOM")
        self.assertTrue(res["ok"])
        self.assertEqual((res["score"], res["why"], res["missing"], res["prompt_used"]),
                         (84, "清晰", False, True))
        self.assertIsInstance(res["secs"], float)
        self.assertEqual(res["base"], "http://x/v1")
        self.assertEqual(res["model"], "test-model")
        self.assertEqual(res["meta"], {"ms": 1})
        self.assertEqual(res["sample"], "自定义文本")
        judge.assert_called_once_with([("自检群", "某人", "自定义文本")], timeout=90, prompt="CUSTOM")

        judge2 = mock.MagicMock(return_value=([{"i": 1, "score": 0, "why": "漏答", "missing": True}], {}))
        with mock.patch.object(model, "judge", judge2):
            res = panel.score_test(None)
        self.assertTrue(res["ok"])
        self.assertTrue(res["missing"])
        self.assertFalse(res["prompt_used"])
        self.assertIn("教程", res["sample"])
        self.assertEqual(judge2.call_args.kwargs, {"timeout": 90})
        self.assertEqual(judge2.call_args.args[0][0][2], res["sample"])

        with mock.patch.object(model, "judge", side_effect=RuntimeError("down")), \
                mock.patch.object(model, "BASE", "http://x/v1"):
            res = panel.score_test(None)
        self.assertEqual(res, {"ok": False, "error": "RuntimeError: down", "base": "http://x/v1"})

        judge3 = mock.MagicMock(return_value=([{"i": 1, "score": 1, "why": ""}], {}))
        with mock.patch.object(model, "judge", judge3):
            res = panel.score_test("x" * 700)
        self.assertEqual(len(res["sample"]), 600)

    def test_workbench_and_score_routes(self):
        con = self._open_db()
        now = int(time.time())
        con.executemany(_cand_columns_sql(), [
            (1, 123, "群A", now - 10, "u1", "甲", "t1", -1, 0, "", 3, "e"),
            (2, 123, "群A", now - 20, "u1", "甲", "t2", 1, 88, "ok", 0, ""),
        ])
        con.commit()
        con.close()

        status, _h, body = self._post("/api/score/requeue", {"rowids": [1]})
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual((data["ok"], data["requeued"]), (True, 1))
        status, _h, body = self._post("/api/score/requeue", {})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body.decode("utf-8"))["error"], "需要 rowids 或 all=true")
        status, _h, body = panel.local_request("POST", "/api/score/requeue", b"[]")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body.decode("utf-8"))["error"], "请求必须是对象")

        judge = mock.MagicMock(return_value=([{"i": 1, "score": 88, "why": "不错"}], {"ms": 5}))
        with mock.patch.object(model, "judge", judge):
            status, _h, body = self._post("/api/score/preview", {"rowids": [1]})
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertEqual(data["items"][0]["new_score"], 88)
        judge.assert_called_once_with([("群A", "甲", "t1")], timeout=120, prompt=None)
        status, _h, body = panel.local_request("POST", "/api/score/preview", b"[]")
        self.assertEqual(status, 500)
        data = json.loads(body.decode("utf-8"))
        self.assertFalse(data["ok"])
        self.assertEqual(data["error"], "ValueError: 请求必须是对象")

        judge2 = mock.MagicMock(return_value=([{"i": 1, "score": 75, "why": "清晰"}], {"ms": 1}))
        with mock.patch.object(model, "judge", judge2):
            status, _h, body = self._post("/api/score_test", {"text": "测试文本"})
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual((data["ok"], data["score"]), (True, 75))
        judge2.assert_called_once_with([("自检群", "某人", "测试文本")], timeout=90)

        status, _h, body = panel.local_request("GET", "/api/workbench?status=pending")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(data["counts"]["pending"], 1)
        self.assertEqual(data["rows"][0]["rowid"], "1")


class PanelBackupRestoreTests(FeatureBase):
    def setUp(self):
        super().setUp()
        self.make_db()

    def _post(self, path, payload):
        return panel.local_request(
            "POST", path, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def test_backup_download_strips_provider_keys(self):
        con = self._open_db()
        con.execute("insert into msg(rowid,code,ts,uid,text) values(1,123,100,'u1','a')")
        con.execute("insert into user_msg_state(rowid,starred,note) values(1,1,'n')")
        con.execute("insert into msg_voice(rowid,md5,path,sha256,duration,status,text,error,updated) "
                    "values(1,'md5v','p','s',2,'done','转写内容','',10)")
        con.execute("insert into msg_voice(rowid,md5,duration,status,text,error,updated) "
                    "values(2,'m2',0,'pending','','',0)")
        con.commit()
        con.close()
        with open(panel.AI_PROVIDERS, "w", encoding="utf-8") as handle:
            json.dump({"active": "p1", "providers": [
                {"id": "p1", "label": "P", "base": "http://x", "model": "m",
                 "key": "SECRET-KEY-VALUE", "local_key": False}]}, handle)
        status, headers, body = panel.local_request("GET", "/api/backup")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
        self.assertIn("attachment", headers["Content-Disposition"])
        self.assertIn("qq_monitor_backup_", headers["Content-Disposition"])
        self.assertIn(".json", headers["Content-Disposition"])
        text = body.decode("utf-8")
        self.assertNotIn("SECRET-KEY-VALUE", text)
        data = json.loads(text)
        self.assertEqual(data["version"], 2)
        self.assertIsInstance(data["config"], dict)
        self.assertEqual(len(data["message_state"]), 1)
        state = data["message_state"][0]
        self.assertEqual((state["rowid"], state["starred"], state["note"]), ("1", 1, "n"))
        self.assertEqual(len(data["voice_transcripts"]), 1)
        voice = data["voice_transcripts"][0]
        self.assertEqual((voice["rowid"], voice["status"], voice["text"]), ("1", "done", "转写内容"))
        self.assertEqual(data["active_provider"], "p1")
        providers = data["providers"]
        self.assertEqual(len(providers), 1)
        self.assertNotIn("key", providers[0])
        self.assertEqual(providers[0]["local_key"], False)
        self.assertEqual(providers[0]["base"], "http://x")

    def test_backups_listing_and_payload_loader(self):
        folder = os.path.join(self.folder, "backups")
        os.makedirs(folder)
        with open(os.path.join(folder, "qq_monitor_backup_20261224.json"), "w", encoding="utf-8") as h:
            h.write('{"version": 2, "n": 1}')
        with open(os.path.join(folder, "qq_monitor_backup_20261225.json"), "w", encoding="utf-8") as h:
            h.write('{"version": 2, "n": 2}')
        with open(os.path.join(folder, "other.json"), "w", encoding="utf-8") as h:
            h.write("{}")
        status, _h, body = panel.local_request("GET", "/api/backups")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(data["dir"], folder)
        self.assertEqual([i["name"] for i in data["items"]],
                         ["qq_monitor_backup_20261225.json", "qq_monitor_backup_20261224.json"])
        first = data["items"][0]
        self.assertIsInstance(first["bytes"], int)
        self.assertIsInstance(first["mtime"], int)
        self.assertGreater(first["bytes"], 0)

        self.assertEqual(panel.load_backup_payload({"data": {"a": 1}}), {"a": 1})
        self.assertEqual(panel.load_backup_payload({"file": "qq_monitor_backup_20261225.json"}),
                         {"version": 2, "n": 2})
        for payload, expected in (
                ({"file": "../x.json"}, "备份文件名不合法"),
                ({"file": "not_a_backup.json"}, "备份文件名不合法"),
                ({"file": "qq_monitor_backup_20990101.json"}, "找不到这个本地备份文件"),
                ({}, "缺少备份内容：请上传备份 JSON 或选择本地自动备份"),
                ([], "请求必须是对象")):
            with self.assertRaises(ValueError) as cm:
                panel.load_backup_payload(payload)
            self.assertEqual(str(cm.exception), expected, payload)

    def test_restore_preview_missing_overwrite_config_and_errors(self):
        con = self._open_db()
        con.executescript("""
        insert into msg(rowid,code,ts,uid,text) values(1,123,1,'u','a'),(2,123,1,'u','b'),
            (3,123,1,'u','c');
        insert into user_msg_state(rowid,is_read,manual_unread,starred,tags,note,
            feedback,feedback_reason,updated) values(1,0,0,0,'','old',0,'',5);
        insert into msg_voice(rowid,md5,path,sha256,duration,status,text,error,updated)
            values(1,'oldmd5','p1','sha-old',1,'done','旧转写','',7);
        """)
        con.commit()
        con.close()
        self._write_cfg({"keep_days": 15})
        folder = os.path.join(self.folder, "backups")
        os.makedirs(folder, exist_ok=True)
        backup_data = {
            "version": 2, "exported": 1700000000,
            "config": {"score_min": 77, "signal_words": ["教程", "实测"],
                       "topics": [{"name": "专题A", "keywords": ["部署"], "groups": [123],
                                   "min_score": 60, "days": 3}],
                       "bogus": "drop"},
            "message_state": [
                {"rowid": "1", "is_read": 1, "manual_unread": 0, "starred": 1,
                 "tags": "教程", "note": "恢复备注", "feedback": 2,
                 "feedback_reason": "好", "updated": 111},
                {"rowid": "2", "is_read": 0, "manual_unread": 1, "starred": 0,
                 "tags": "", "note": "", "feedback": -3, "feedback_reason": "",
                 "updated": 222},
                {"rowid": "999999", "starred": 1, "updated": 333},
            ],
            "voice_transcripts": [
                {"rowid": "1", "md5": "newmd5", "duration": 12, "status": "done",
                 "text": "新的转写", "error": "", "updated": 444},
                {"rowid": "2", "md5": "m2", "duration": 5, "status": "done",
                 "text": "第二条语音", "error": "", "updated": 555},
            ],
        }
        with open(os.path.join(folder, "qq_monitor_backup_20261225.json"), "w", encoding="utf-8") as h:
            json.dump(backup_data, h, ensure_ascii=False)

        status, _h, body = self._post("/api/backup/restore/preview",
                                      {"file": "qq_monitor_backup_20261225.json"})
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(data, {
            "ok": True, "version": 2, "exported": 1700000000,
            "state": {"total": 3, "new": 2, "changed": 1, "same": 0},
            "voice": {"total": 2, "new": 1, "changed": 1, "same": 0},
            "orphan": 1, "config": {"present": True, "keys": 4},
        })
        status, _h, body = self._post("/api/backup/restore/preview", {"file": "../evil.json"})
        self.assertEqual(status, 400)
        data = json.loads(body.decode("utf-8"))
        self.assertFalse(data["ok"])
        self.assertEqual(data["error"], "备份文件名不合法")

        status, _h, body = self._post("/api/backup/restore",
                                      {"file": "qq_monitor_backup_20261225.json", "mode": "missing"})
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(data, {"ok": True, "state": 1, "state_skipped": 2, "voice": 1,
                                "voice_skipped": 1, "config_restored": False, "config_note": ""})
        con = self._open_db()
        row1 = con.execute("select starred,note from user_msg_state where rowid=1").fetchone()
        self.assertEqual((row1["starred"], row1["note"]), (0, "old"))
        row2 = con.execute("select is_read,manual_unread,feedback,updated from user_msg_state "
                           "where rowid=2").fetchone()
        self.assertEqual(tuple(row2), (0, 1, -1, 222))
        v1 = con.execute("select md5,text from msg_voice where rowid=1").fetchone()
        self.assertEqual((v1["md5"], v1["text"]), ("oldmd5", "旧转写"))
        v2 = con.execute("select md5,text from msg_voice where rowid=2").fetchone()
        self.assertEqual((v2["md5"], v2["text"]), ("m2", "第二条语音"))
        con.close()

        status, _h, body = self._post("/api/backup/restore",
                                      {"data": backup_data, "mode": "overwrite", "restore_config": True})
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(data, {"ok": True, "state": 2, "state_skipped": 1, "voice": 2,
                                "voice_skipped": 0, "config_restored": True, "config_note": ""})
        con = self._open_db()
        row1 = con.execute("select * from user_msg_state where rowid=1").fetchone()
        self.assertEqual((row1["is_read"], row1["starred"], row1["tags"], row1["note"],
                          row1["feedback"], row1["feedback_reason"], row1["updated"]),
                         (1, 1, "教程", "恢复备注", 1, "好", 111))
        self.assertIsNone(con.execute("select 1 from user_msg_state where rowid=999999").fetchone())
        v1 = con.execute("select * from msg_voice where rowid=1").fetchone()
        self.assertEqual((v1["md5"], v1["duration"], v1["text"], v1["updated"],
                          v1["path"], v1["sha256"]),
                         ("newmd5", 12, "新的转写", 444, "p1", "sha-old"))
        v2 = con.execute("select text,path from msg_voice where rowid=2").fetchone()
        self.assertEqual((v2["text"], v2["path"]), ("第二条语音", None))
        con.close()
        cfg = rules.load()
        self.assertEqual((cfg["keep_days"], cfg["score_min"]), (15, 77))
        self.assertEqual(cfg["signal_words"], ["教程", "实测"])
        self.assertEqual(cfg["topics"], [{"name": "专题A", "keywords": ["部署"], "groups": [123],
                                          "min_score": 60, "days": 3}])
        self.assertNotIn("bogus", cfg)
        self.assertTrue(any(n.startswith("config.json.bak-") for n in os.listdir(self.folder)))

        status, _h, body = self._post("/api/backup/restore", {
            "data": {"message_state": [], "voice_transcripts": [],
                     "config": {"signal_words": []}}, "restore_config": True})
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertFalse(data["config_restored"])
        self.assertEqual(data["config_note"], "主题词表不能全空")

        status, _h, body = self._post("/api/backup/restore", {"data": backup_data, "mode": "bad"})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body.decode("utf-8"))["error"], "恢复模式只支持 overwrite / missing")
        status, _h, body = panel.local_request("POST", "/api/backup/restore", b"[]")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body.decode("utf-8"))["error"], "请求必须是对象")

        with mock.patch.object(panel, "DB", os.path.join(self.folder, "missing.sqlite")):
            for path, payload in (("/api/backup/restore/preview", {"data": backup_data}),
                                  ("/api/backup/restore", {"data": backup_data})):
                status, _h, body = self._post(path, payload)
                self.assertEqual(status, 400, path)
                data = json.loads(body.decode("utf-8"))
                self.assertFalse(data["ok"])
                self.assertEqual(data["error"], "还没有工作库，先完成首次导出再恢复备份")

    def test_digest_run_direct_and_route(self):
        con = self._open_db()
        _insert_hit(con, 1, 123, "群A", int(time.time()) - 60, text="部署教程", score=90, why="好")
        con.commit()
        con.close()
        self._write_cfg({"topics": [{"name": "专题A", "keywords": ["部署"], "groups": [],
                                     "min_score": 0, "days": 7}]})
        res = panel.q_digest_run()
        self.assertTrue(res["ok"])
        self.assertEqual(res["dir"], os.path.join(self.folder, "digests"))
        self.assertEqual(len(res["files"]), 2)
        for name in res["files"]:
            self.assertTrue(os.path.isfile(os.path.join(res["dir"], name)))
        status, _h, body = self._post("/api/digest/run", {})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body.decode("utf-8"))["ok"])
        with mock.patch.object(panel, "DB", os.path.join(self.folder, "missing.sqlite")):
            self.assertEqual(panel.q_digest_run(),
                             {"ok": False, "error": "还没有工作库，先完成首次导出"})
            status, _h, body = self._post("/api/digest/run", {})
            self.assertEqual(status, 400)
            data = json.loads(body.decode("utf-8"))
            self.assertEqual(data["error"], "还没有工作库，先完成首次导出")


class AutoMaintenanceTests(FeatureBase):
    def setUp(self):
        super().setUp()
        self.make_db()
        self.con = self._open_db()
        _insert_hit(self.con, 1, 123, "群A", int(time.time()) - 100,
                    text="部署教程", score=90, why="好")
        self.con.commit()

    def test_maybe_auto_backup_writes_keeps_and_is_idempotent(self):
        cfg = dict(rules.DEFAULT)
        self.assertIsNone(monitor.maybe_auto_backup(self.con, cfg, today="20261225"))
        cfg.update(backup_auto=True, backup_keep=2)
        folder = os.path.join(self.folder, "backups")
        os.makedirs(folder)
        for day in range(20, 25):
            with open(os.path.join(folder, f"qq_monitor_backup_202612{day}.json"), "w",
                      encoding="utf-8") as h:
                h.write("{}")
        with open(os.path.join(folder, "keep.txt"), "w", encoding="utf-8") as h:
            h.write("x")
        path = monitor.maybe_auto_backup(self.con, cfg, today="20261225")
        self.assertEqual(path, os.path.join(folder, "qq_monitor_backup_20261225.json"))
        self.assertTrue(os.path.isfile(path))
        with open(path, encoding="utf-8") as h:
            data = json.load(h)
        self.assertEqual(data["version"], 2)
        self.assertTrue(data["config"]["backup_auto"])
        self.assertIsInstance(data["message_state"], list)
        self.assertIsInstance(data["voice_transcripts"], list)
        names = sorted(os.listdir(folder))
        self.assertEqual(names, ["keep.txt", "qq_monitor_backup_20261224.json",
                                 "qq_monitor_backup_20261225.json"])
        with open(path, "w", encoding="utf-8") as h:
            h.write("SENTINEL")
        self.assertIsNone(monitor.maybe_auto_backup(self.con, cfg, today="20261225"))
        with open(path, encoding="utf-8") as h:
            self.assertEqual(h.read(), "SENTINEL")

        work2 = os.path.join(self.folder, "work2")
        folder2 = os.path.join(work2, "backups")
        os.makedirs(folder2)
        for day in range(1, 9):
            with open(os.path.join(folder2, f"qq_monitor_backup_202612{day:02d}.json"), "w",
                      encoding="utf-8") as h:
                h.write("{}")
        cfg_bad = dict(cfg, backup_keep="bad")
        with mock.patch.object(rules, "WORK", work2):
            path2 = monitor.maybe_auto_backup(self.con, cfg_bad, today="20261209")
        self.assertEqual(path2, os.path.join(folder2, "qq_monitor_backup_20261209.json"))
        names2 = sorted(n for n in os.listdir(folder2)
                        if n.startswith("qq_monitor_backup_"))
        self.assertEqual(len(names2), 7)
        self.assertEqual(names2[0], "qq_monitor_backup_20261203.json")
        self.assertEqual(names2[-1], "qq_monitor_backup_20261209.json")

    def test_maybe_auto_digest_hour_gate_topics_and_idempotent(self):
        cfg = dict(rules.DEFAULT)
        self.assertIsNone(monitor.maybe_auto_digest(self.con, cfg))
        today = time.localtime()
        stamp = time.strftime("%Y%m%d", today)
        now8 = time.mktime((today.tm_year, today.tm_mon, today.tm_mday, 8, 0, 0, 0, 0, -1))
        now9 = time.mktime((today.tm_year, today.tm_mon, today.tm_mday, 9, 0, 0, 0, 0, -1))
        now10 = time.mktime((today.tm_year, today.tm_mon, today.tm_mday, 10, 0, 0, 0, 0, -1))
        cfg.update(digest_auto=True, digest_hour=9, topics=[
            {"name": "专题A", "keywords": ["部署"], "groups": [], "min_score": 0, "days": 7}])
        folder = os.path.join(self.folder, "digests")
        self.assertIsNone(monitor.maybe_auto_digest(self.con, cfg, now=now8))
        self.assertFalse(os.path.exists(folder))
        files = monitor.maybe_auto_digest(self.con, cfg, now=now9)
        self.assertEqual(len(files), 2)
        names = [os.path.basename(f) for f in files]
        self.assertEqual(names, [f"digest-{stamp}.md", f"topic-专题A-{stamp}.md"])
        with open(files[0], encoding="utf-8") as h:
            digest = h.read()
        self.assertIn("QQ 群精品消息日报", digest)
        self.assertIn("部署教程", digest)
        with open(files[1], encoding="utf-8") as h:
            topic = h.read()
        self.assertTrue(topic.startswith("# 专题日报 · 专题A"))
        self.assertIn("筛选条件：关键词 部署", topic)
        self.assertIsNone(monitor.maybe_auto_digest(self.con, cfg, now=now9))
        os.remove(files[0])
        cfg["digest_hour"] = "bad"
        self.assertIsNone(monitor.maybe_auto_digest(self.con, cfg, now=now8))
        again = monitor.maybe_auto_digest(self.con, cfg, now=now10)
        self.assertEqual(len(again), 2)
        self.assertTrue(os.path.isfile(os.path.join(folder, f"digest-{stamp}.md")))

    def test_auto_maintenance_marks_once_per_day(self):
        cfg = dict(rules.DEFAULT)
        cfg.update(backup_auto=True, backup_keep=2, digest_auto=True, digest_hour=0, topics=[])
        saved = dict(monitor._AUTO_MAINTENANCE)
        monitor._AUTO_MAINTENANCE.update(backup="", digest="")
        try:
            monitor.auto_maintenance(self.con, cfg)
            stamp = time.strftime("%Y%m%d")
            self.assertEqual(monitor._AUTO_MAINTENANCE, {"backup": stamp, "digest": stamp})
            bpath = os.path.join(self.folder, "backups", f"qq_monitor_backup_{stamp}.json")
            dpath = os.path.join(self.folder, "digests", f"digest-{stamp}.md")
            self.assertTrue(os.path.isfile(bpath))
            self.assertTrue(os.path.isfile(dpath))
            with open(bpath, "w", encoding="utf-8") as h:
                h.write("SENTINEL-B")
            with open(dpath, "w", encoding="utf-8") as h:
                h.write("SENTINEL-D")
            monitor.auto_maintenance(self.con, cfg)
            self.assertEqual(monitor._AUTO_MAINTENANCE, {"backup": stamp, "digest": stamp})
            with open(bpath, encoding="utf-8") as h:
                self.assertEqual(h.read(), "SENTINEL-B")
            with open(dpath, encoding="utf-8") as h:
                self.assertEqual(h.read(), "SENTINEL-D")
        finally:
            monitor._AUTO_MAINTENANCE.clear()
            monitor._AUTO_MAINTENANCE.update(saved)





class OcrUnitTests(unittest.TestCase):
    def test_tiny_png_chunks_and_dimensions(self):
        data = ocr_search._TINY_PNG
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
        pos = 8
        chunks = []
        while pos < len(data):
            length = struct.unpack(">I", data[pos:pos + 4])[0]
            tag = data[pos + 4:pos + 8]
            body = data[pos + 8:pos + 8 + length]
            crc = struct.unpack(">I", data[pos + 8 + length:pos + 12 + length])[0]
            self.assertEqual(crc, zlib.crc32(tag + body) & 0xFFFFFFFF)
            chunks.append((tag, body))
            pos += 12 + length
        self.assertEqual(pos, len(data))
        self.assertEqual([c[0] for c in chunks], [b"IHDR", b"IDAT", b"IEND"])
        width, height, depth, color, comp, filt, interlace = struct.unpack(">IIBBBBB", chunks[0][1])
        self.assertEqual((width, height, depth, color), (24, 24, 8, 2))
        raw = zlib.decompress(chunks[1][1])
        self.assertEqual(len(raw), 24 * (1 + 24 * 3))

    def test_base_url_normalization(self):
        self.assertEqual(ocr_search.base_url({"ocr_url": " http://127.0.0.1:9999/ "}),
                         "http://127.0.0.1:9999")
        self.assertEqual(ocr_search.base_url({}), ocr_search.DEFAULT_URL)
        self.assertEqual(ocr_search.base_url({"ocr_url": "   "}), ocr_search.DEFAULT_URL)

    def test_call_ocr_request_and_response_codes(self):
        def run(payload, image=b"img", timeout=60):
            opener = mock.MagicMock()
            opener.open.return_value = FakeResponse(payload)
            with mock.patch.object(ocr_search, "_opener", return_value=opener):
                res = ocr_search._call_ocr("http://127.0.0.1:1224/", image, timeout=timeout)
            return res, opener

        res, opener = run({"code": 100, "data": [
            {"text": " 第一行 "}, {"text": ""}, "第二行", {"text": None}, 123]}, timeout=7)
        self.assertEqual(res, {"ok": True, "text": "第一行\n第二行"})
        req = opener.open.call_args[0][0]
        self.assertEqual(req.full_url, "http://127.0.0.1:1224/api/ocr")
        self.assertEqual(req.get_method(), "POST")
        headers = {k.lower(): v for k, v in req.header_items()}
        self.assertEqual(headers["content-type"], "application/json")
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body, {"base64": base64.b64encode(b"img").decode("ascii"), "lang": "ch"})
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 7)

        self.assertEqual(run({"code": 100, "data": " 文本内容 "})[0],
                         {"ok": True, "text": "文本内容"})
        self.assertEqual(run({"code": 100, "data": [{"text": "x" * 9000}]})[0]["text"],
                         "x" * 8000)
        self.assertEqual(run({"code": 100, "data": []})[0], {"ok": True, "text": ""})
        self.assertEqual(run({"code": 101, "data": ""})[0], {"ok": True, "text": ""})
        res, _ = run({"code": 500, "data": {"message": "bad"}})
        self.assertFalse(res["ok"])
        self.assertTrue(res["error"].startswith("OCR 返回 code=500: "))
        self.assertIn("bad", res["error"])
        self.assertEqual(run({"code": 500, "data": "boom"})[0],
                         {"ok": False, "error": "OCR 返回 code=500: boom"})

    def test_ping_success_failure_and_exception(self):
        with mock.patch.object(ocr_search, "_call_ocr", return_value={"ok": True, "text": ""}) as call:
            res = ocr_search.ping({"ocr_url": "http://127.0.0.1:1224"}, timeout=4)
        self.assertEqual(res, {"ok": True, "url": "http://127.0.0.1:1224", "error": ""})
        call.assert_called_once_with("http://127.0.0.1:1224", ocr_search._TINY_PNG, timeout=4)

        with mock.patch.object(ocr_search, "_call_ocr", return_value={"ok": False, "error": "x" * 200}):
            res = ocr_search.ping({"ocr_url": "http://127.0.0.1:1224"})
        self.assertFalse(res["ok"])
        self.assertEqual(len(res["error"]), 160)

        with mock.patch.object(ocr_search, "_call_ocr", side_effect=OSError("refused")):
            res = ocr_search.ping({"ocr_url": "http://127.0.0.1:1224"})
        self.assertEqual(res, {"ok": False, "url": "http://127.0.0.1:1224", "error": "OSError: refused"})

    def test_ocr_one_retry_sleep_and_error_shapes(self):
        with mock.patch.object(ocr_search, "_prepare_image", return_value=b"img"), \
                mock.patch.object(ocr_search, "_call_ocr",
                                  side_effect=[{"ok": False, "error": "e1"}, {"ok": True, "text": "ok"}]) as call, \
                mock.patch.object(ocr_search.time, "sleep") as sleep:
            res = ocr_search._ocr_one("http://x", "a.jpg")
        self.assertEqual(res, {"ok": True, "text": "ok"})
        self.assertEqual(call.call_count, 2)
        sleep.assert_called_once_with(0.25)

        with mock.patch.object(ocr_search, "_prepare_image", return_value=b"img"), \
                mock.patch.object(ocr_search, "_call_ocr",
                                  side_effect=[{"ok": False, "error": "e1"}, {"ok": False, "error": "e2"}]) as call, \
                mock.patch.object(ocr_search.time, "sleep") as sleep:
            res = ocr_search._ocr_one("http://x", "a.jpg")
        self.assertEqual(res, {"ok": False, "error": "e2"})
        self.assertEqual(call.call_count, 2)
        sleep.assert_called_once_with(0.25)

        with mock.patch.object(ocr_search, "_prepare_image", return_value=b"img"), \
                mock.patch.object(ocr_search, "_call_ocr",
                                  side_effect=[RuntimeError("boom1"), RuntimeError("boom2")]), \
                mock.patch.object(ocr_search.time, "sleep") as sleep:
            res = ocr_search._ocr_one("http://x", "a.jpg")
        self.assertEqual(res, {"ok": False, "error": "RuntimeError: boom2"})
        sleep.assert_called_once_with(0.25)

        with mock.patch.object(ocr_search, "_prepare_image", side_effect=OSError("gone")), \
                mock.patch.object(ocr_search, "_call_ocr") as call:
            res = ocr_search._ocr_one("http://x", "a.jpg")
        self.assertEqual(res, {"ok": False, "error": "读取图片失败：gone"})
        call.assert_not_called()

    def test_prepare_image_small_and_large_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            small = os.path.join(folder, "small.jpg")
            with open(small, "wb") as handle:
                handle.write(b"abc")
            self.assertEqual(ocr_search._prepare_image(small), b"abc")
            big = os.path.join(folder, "big.jpg")
            payload = b"\x00" * (2 * 1024 * 1024 + 1)
            with open(big, "wb") as handle:
                handle.write(payload)
            with mock.patch.object(media_cache, "FFMPEG", ""), \
                    mock.patch.object(ocr_search.shutil, "which", return_value=None):
                self.assertEqual(ocr_search._prepare_image(big), payload)

    def test_stats_candidates_remaining_and_search(self):
        con = _ocr_db()
        ocr_search.ensure_schema(con)
        now = int(time.time())
        hashes = {"h1": "11" * 16, "h2": "22" * 16, "h3": "33" * 16, "h4": "44" * 16,
                  "h5": "55" * 16, "h6": "66" * 16, "h7": "77" * 16, "h8": "88" * 16}
        rows = [
            (hashes["h1"], ".jpg", 10, now - 100),
            (hashes["h2"], ".png", 10, now - 50),
            (hashes["h3"], ".gif", 10, now - 10),
            (hashes["h4"], ".txt", 10, now),
            (hashes["h5"], ".jpg", 10, now - 5 * 86400),
            (hashes["h6"], ".jpg", 10, now - 20),
            (hashes["h7"], ".jpg", 10, now - 200 * 86400),
            (hashes["h8"], ".jpg", 10, now - 100),
        ]
        con.executemany("insert into media(hash,ext,bytes,mtime) values(?,?,?,?)", rows)
        con.executemany(
            "insert into media_ocr(hash,text,status,engine,updated) values(?,?,?,?,?)",
            [(hashes["h5"], "发票号码 12345", "ok", "umi-ocr", now),
             (hashes["h6"], "", "error", "umi-ocr", now),
             (hashes["h8"], "关联缺失", "ok", "umi-ocr", now)])
        con.execute("insert into grp(code,name) values(123,'测试群')")
        con.execute("insert into person(uid,nick) values('u1','小王')")
        con.execute("insert into msg(rowid,code,ts,uid,text) values(25,999,100,'u1','旧图')")
        con.execute("insert into msg(rowid,code,ts,uid,text) values(30,123,200,'u1','新图')")
        con.execute("insert into msg_media(rowid,idx,hash,kind,ext) values(25,0,?,'image','.jpg')",
                    (hashes["h5"],))
        con.execute("insert into msg_media(rowid,idx,hash,kind,ext) values(30,0,?,'image','.jpg')",
                    (hashes["h5"],))
        con.commit()
        self.assertEqual(ocr_search.stats(con),
                         {"total": 7, "done": 2, "with_text": 2, "failed": 1, "pending": 4})
        self.assertEqual(ocr_search.group_pending(con), 4)
        self.assertEqual(ocr_search.remaining(con), 4)
        self.assertEqual(ocr_search.remaining(con, force=True), 5)
        self.assertEqual(ocr_search.remaining(con, days=1), 3)

        def cand(**kwargs):
            return [r["hash"] for r in ocr_search._candidate_rows(con, **kwargs)]

        self.assertEqual(cand(), [hashes["h3"], hashes["h2"], hashes["h1"], hashes["h7"]])
        self.assertEqual(cand(limit=2), [hashes["h3"], hashes["h2"]])
        self.assertEqual(cand(force=True), [hashes["h3"], hashes["h2"], hashes["h1"],
                                            hashes["h7"], hashes["h6"]])
        self.assertEqual(cand(days=1), [hashes["h3"], hashes["h2"], hashes["h1"]])
        self.assertEqual(cand(force=True, days=1), [hashes["h3"], hashes["h2"],
                                                    hashes["h1"], hashes["h6"]])

        found = ocr_search.search(con, "号码", days=30)
        self.assertEqual(len(found), 1)
        item = found[0]
        self.assertEqual(item["rowid"], "30")
        self.assertEqual(item["code"], 123)
        self.assertEqual(item["ts"], 200)
        self.assertEqual(item["name"], "测试群")
        self.assertEqual(item["who"], "小王")
        self.assertIn("发票号码 12345", item["text"])
        self.assertEqual(ocr_search.search(con, "号码", days=1), [])
        self.assertEqual(len(ocr_search.search(con, "号码", days=9999)), 1)
        orphan = ocr_search.search(con, "关联")
        self.assertEqual(len(orphan), 1)
        self.assertEqual((orphan[0]["rowid"], orphan[0]["ts"], orphan[0]["code"],
                          orphan[0]["name"], orphan[0]["who"]), (None, 0, None, None, None))
        self.assertEqual(ocr_search.search(con, "", days=30), [])
        self.assertEqual(ocr_search.search(con, "不存在的词", days=30), [])
        con.execute("drop table media_ocr")
        con.commit()
        self.assertEqual(ocr_search.search(con, "号码", days=30), [])
        empty = _ocr_db()
        self.assertEqual(ocr_search.stats(empty),
                         {"total": 0, "done": 0, "with_text": 0, "failed": 0, "pending": 0})

    def _scan_db(self):
        con = _ocr_db()
        now = int(time.time())
        self.h = {"h1": "a1" * 16, "h2": "b2" * 16, "h3": "c3" * 16,
                  "h6": "d6" * 16, "h7": "e7" * 16}
        con.executemany("insert into media(hash,ext,bytes,mtime) values(?,?,?,?)", [
            (self.h["h1"], ".jpg", 10, now - 30),
            (self.h["h2"], ".png", 10, now - 20),
            (self.h["h3"], ".gif", 10, now - 10),
            (self.h["h6"], ".jpg", 10, now - 5),
            (self.h["h7"], ".jpg", 10, now - 200 * 86400),
        ])
        ocr_search.ensure_schema(con)
        con.execute("insert into media_ocr(hash,text,status,engine,updated) values(?,?,?,?,?)",
                    (self.h["h6"], "", "error", "umi-ocr", now))
        con.commit()
        return con

    def _scan_paths(self, folder, include_h3=False):
        names = {"h1": "img1.jpg", "h2": "img2.png", "h3": "img3.gif",
                 "h6": "img6.jpg", "h7": "img7.jpg"}
        paths = {}
        for key, name in names.items():
            path = os.path.join(folder, name)
            if key != "h3" or include_h3:
                with open(path, "wb") as handle:
                    handle.write(b"img")
            paths[self.h[key]] = path
        return paths

    def test_scan_unreachable_service_aborts_without_writing(self):
        cfg = {"ocr_url": "http://127.0.0.1:1224"}
        con = self._scan_db()
        with tempfile.TemporaryDirectory() as folder:
            paths = self._scan_paths(folder)
            with mock.patch.object(msg_media, "media_file_path",
                                   side_effect=lambda h, e, p="": paths[h]), \
                    mock.patch.object(ocr_search, "ping",
                                      return_value={"ok": False, "url": cfg["ocr_url"],
                                                    "error": "ConnectionRefusedError: refused"}) as ping, \
                    mock.patch.object(ocr_search, "_ocr_one") as ocr:
                res = ocr_search.scan(con, cfg, limit=2)
        self.assertFalse(res["ok"])
        self.assertEqual(res["processed"], 0)
        self.assertIn("连不上本机 OCR 服务（http://127.0.0.1:1224）：先启动 Umi-OCR 并打开 HTTP 接口。",
                      res["error"])
        self.assertIn("refused", res["error"])
        self.assertEqual(res["remaining"], 4)
        ping.assert_called_once_with(cfg, timeout=3)
        ocr.assert_not_called()
        self.assertEqual(con.execute("select count(*) from media_ocr").fetchone()[0], 1)

    def test_scan_processes_candidates_records_errors_and_force_retries(self):
        cfg = {"ocr_url": "http://127.0.0.1:1224"}
        con = self._scan_db()
        now = int(time.time())
        with tempfile.TemporaryDirectory() as folder:
            paths = self._scan_paths(folder)
            p1, p2 = paths[self.h["h1"]], paths[self.h["h2"]]
            with mock.patch.object(msg_media, "media_file_path",
                                   side_effect=lambda h, e, p="": paths[h]), \
                    mock.patch.object(ocr_search, "ping",
                                      return_value={"ok": True, "url": cfg["ocr_url"], "error": ""}), \
                    mock.patch.object(ocr_search, "_ocr_one",
                                      side_effect=lambda url, path: {"ok": True,
                                                                     "text": "编号 123" if path == p1 else "编号 456"}) as ocr:
                res = ocr_search.scan(con, cfg, limit=3)
            self.assertTrue(res["ok"])
            self.assertEqual((res["processed"], res["with_text"], res["empty"], res["failed"]),
                             (3, 2, 0, 1))
            self.assertEqual(res["errors"], ["c3c3c3c3: 图片缓存文件不在本机"])
            self.assertEqual(res["remaining"], 1)
            self.assertEqual(ocr.call_count, 2)
            stored = {r["hash"]: (r["status"], r["text"], r["engine"])
                      for r in con.execute("select hash,status,text,engine from media_ocr")}
            self.assertEqual(stored[self.h["h1"]], ("ok", "编号 123", "umi-ocr"))
            self.assertEqual(stored[self.h["h2"]], ("ok", "编号 456", "umi-ocr"))
            self.assertEqual(stored[self.h["h3"]], ("error", "", "umi-ocr"))
            self.assertEqual(ocr_search.stats(con),
                             {"total": 5, "done": 2, "with_text": 2, "failed": 2, "pending": 1})

            paths = self._scan_paths(folder, include_h3=True)
            with mock.patch.object(msg_media, "media_file_path",
                                   side_effect=lambda h, e, p="": paths[h]), \
                    mock.patch.object(ocr_search, "ping",
                                      return_value={"ok": True, "url": cfg["ocr_url"], "error": ""}), \
                    mock.patch.object(ocr_search, "_ocr_one",
                                      return_value={"ok": True, "text": "重试成功"}) as ocr2:
                res = ocr_search.scan(con, cfg, limit=10, force=True)
            self.assertTrue(res["ok"])
            self.assertEqual((res["processed"], res["with_text"], res["failed"]), (3, 3, 0))
            self.assertEqual(res["errors"], [])
            self.assertEqual(res["remaining"], 0)
            self.assertEqual(ocr2.call_count, 3)
            stored = {r["hash"]: (r["status"], r["text"])
                      for r in con.execute("select hash,status,text from media_ocr")}
            self.assertEqual(len(stored), 5)
            self.assertEqual(stored[self.h["h1"]], ("ok", "编号 123"))
            self.assertEqual(stored[self.h["h2"]], ("ok", "编号 456"))
            for key in ("h3", "h6", "h7"):
                self.assertEqual(stored[self.h[key]], ("ok", "重试成功"))
            self.assertEqual(ocr_search.stats(con),
                             {"total": 5, "done": 5, "with_text": 5, "failed": 0, "pending": 0})

    def test_scan_no_candidates_skips_ping(self):
        cfg = {"ocr_url": "http://127.0.0.1:1224"}
        con = _ocr_db()
        with mock.patch.object(ocr_search, "ping") as ping, \
                mock.patch.object(ocr_search, "_ocr_one") as ocr:
            res = ocr_search.scan(con, cfg)
        self.assertEqual(res, {"ok": True, "processed": 0, "with_text": 0, "empty": 0,
                               "failed": 0, "remaining": 0, "errors": [], "url": cfg["ocr_url"]})
        ping.assert_not_called()
        ocr.assert_not_called()


class OcrRouteTests(FeatureBase):
    def setUp(self):
        super().setUp()
        self.make_db()
        self.h = "ab" * 16
        self.img_path = os.path.join(self.folder, "img.jpg")
        with open(self.img_path, "wb") as handle:
            handle.write(b"fake-image")
        now = int(time.time())
        con = self._open_db()
        ocr_search.ensure_schema(con)
        con.execute("insert into media(hash,ext,bytes,mtime,path) values(?,?,?,?,?)",
                    (self.h, ".jpg", 10, now, ""))
        con.execute("insert into msg(rowid,code,ts,uid,text) values(1,123,?,'u1','图')", (now,))
        con.execute("insert into msg_media(rowid,idx,hash,kind,ext) values(1,0,?,'image','.jpg')",
                    (self.h,))
        con.execute("insert into grp(code,name) values(123,'测试群')")
        con.execute("insert into person(uid,nick) values('u1','甲')")
        con.commit()
        con.close()

    def _post(self, path, payload):
        return panel.local_request(
            "POST", path, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def test_scan_route_failure_success_and_missing_db(self):
        with mock.patch.object(msg_media, "media_file_path", return_value=self.img_path), \
                mock.patch.object(ocr_search, "ping",
                                  return_value={"ok": False, "url": ocr_search.DEFAULT_URL,
                                                "error": "ConnectionRefusedError: refused"}), \
                mock.patch.object(ocr_search, "_ocr_one") as ocr:
            status, _h, body = self._post("/api/ocr/scan", {"limit": 1})
        self.assertEqual(status, 502)
        data = json.loads(body.decode("utf-8"))
        self.assertFalse(data["ok"])
        self.assertEqual(data["processed"], 0)
        self.assertIn("连不上", data["error"])
        self.assertEqual(data["remaining"], 1)
        ocr.assert_not_called()

        with mock.patch.object(msg_media, "media_file_path", return_value=self.img_path), \
                mock.patch.object(ocr_search, "ping",
                                  return_value={"ok": True, "url": ocr_search.DEFAULT_URL, "error": ""}), \
                mock.patch.object(ocr_search, "_ocr_one",
                                  return_value={"ok": True, "text": "识别成功 123"}):
            status, _h, body = self._post("/api/ocr/scan", {"limit": 1})
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertEqual((data["processed"], data["with_text"], data["failed"], data["remaining"]),
                         (1, 1, 0, 0))
        con = self._open_db()
        row = con.execute("select text,status,engine from media_ocr where hash=?",
                          (self.h,)).fetchone()
        self.assertEqual(tuple(row), ("识别成功 123", "ok", "umi-ocr"))
        con.close()
        with mock.patch.object(panel, "DB", os.path.join(self.folder, "missing.sqlite")):
            status, _h, body = self._post("/api/ocr/scan", {})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body.decode("utf-8"))["error"], "还没有工作库，先完成首次导出")

    def test_ocr_get_info_search_and_ping_flag(self):
        now = int(time.time())
        con = self._open_db()
        con.execute("insert into media_ocr(hash,text,status,engine,updated) values(?,?,?,?,?)",
                    (self.h, "识别成功 123", "ok", "umi-ocr", now))
        con.commit()
        con.close()
        with mock.patch.object(ocr_search, "ping") as ping:
            status, _h, body = panel.local_request(
                "GET", "/api/ocr?days=30&q=" + quote("识别成功"))
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        ping.assert_not_called()
        self.assertEqual((data["total"], data["done"], data["with_text"], data["failed"],
                          data["pending"]), (1, 1, 1, 0, 0))
        self.assertEqual(data["url"], ocr_search.DEFAULT_URL)
        self.assertNotIn("service", data)
        self.assertEqual(len(data["items"]), 1)
        item = data["items"][0]
        self.assertEqual((item["rowid"], item["code"], item["name"], item["who"]),
                         ("1", 123, "测试群", "甲"))
        self.assertIn("识别成功", item["text"])
        with mock.patch.object(ocr_search, "ping",
                               return_value={"ok": True, "url": ocr_search.DEFAULT_URL, "error": ""}) as ping2:
            status, _h, body = panel.local_request("GET", "/api/ocr?ping=1&days=30")
        self.assertEqual(status, 200)
        data = json.loads(body.decode("utf-8"))
        self.assertTrue(data["service"]["ok"])
        self.assertEqual(ping2.call_args.kwargs["timeout"], 2)

    def test_health_reports_ocr_index_status(self):
        now = int(time.time())
        con = self._open_db()
        con.execute("insert into media_ocr(hash,text,status,engine,updated) values(?,?,?,?,?)",
                    (self.h, "", "error", "umi-ocr", now))
        con.commit()
        status = {"running": True, "last_poll": "10:00", "lag": 1, "key_present": True}
        kwargs = dict(
            q_status=mock.MagicMock(return_value=status),
            active_provider=mock.MagicMock(return_value={"base": "https://example.invalid/v1",
                                                         "model": "x"}),
            stats=mock.MagicMock(return_value={"files": 0, "bytes": 0, "limit_bytes": 1048576}),
        )
        with mock.patch.object(panel, "q_status", kwargs["q_status"]), \
                mock.patch.object(panel, "active_provider", kwargs["active_provider"]), \
                mock.patch.object(media_cache, "stats", kwargs["stats"]), \
                mock.patch.object(voice_asr, "MODEL_DIR", os.path.join(self.folder, "voice_models")):
            report = report_features.health(con, dict(rules.DEFAULT))
            img = next(c for c in report["checks"] if c["name"] == "图片文字索引")
            self.assertFalse(img["ok"])
            self.assertEqual(img["detail"], "已识别 0 / 1 张，失败 1 张")
            self.assertEqual(img["hint"], "图片墙里点「识别新图文字」可按需补齐")
            con.execute("update media_ocr set status='ok', text='识别成功' where hash=?", (self.h,))
            con.commit()
            report = report_features.health(con, dict(rules.DEFAULT))
            img = next(c for c in report["checks"] if c["name"] == "图片文字索引")
        self.assertTrue(img["ok"])
        self.assertEqual(img["detail"], "已识别 1 / 1 张")


if __name__ == "__main__":
    unittest.main()
