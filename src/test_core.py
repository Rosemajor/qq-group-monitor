"""核心规则、消息状态、报表与语音链路的离线单元测试，不碰真实 QQ 数据库。"""

import base64
import hashlib
import json
import os
import sqlite3
import struct
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import db_watch
import media_cache
import model
import msg_media
import panel
import poll_once
import report_features
import rules
import snapshot
import user_features
import voice_asr


class FunnelCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path = panel.FUNNEL_TOTALS_FILE
        self.old_totals = panel._FUNNEL_TOTALS
        self.old_refreshing = panel._FUNNEL_TOTALS_REFRESHING
        panel.FUNNEL_TOTALS_FILE = os.path.join(self.tmp.name, "funnel.json")
        panel._FUNNEL_TOTALS = {"ts": 0.0, "groups": (), "total_all": 0, "total_watch": 0,
                                "loading": False}
        panel._FUNNEL_TOTALS_REFRESHING = False

    def tearDown(self):
        panel.FUNNEL_TOTALS_FILE = self.old_path
        panel._FUNNEL_TOTALS = self.old_totals
        panel._FUNNEL_TOTALS_REFRESHING = self.old_refreshing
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

    def test_missing_cache_returns_loading_and_refreshes_in_background(self):
        class DB:
            def execute(self, *_args):
                raise AssertionError("无缓存时不应同步扫描消息表")

        with mock.patch.object(panel.threading, "Thread") as thread:
            result = panel.funnel_totals(DB(), (123,))
        self.assertTrue(result["loading"])
        self.assertEqual((result["total_all"], result["total_watch"]), (0, 0))
        thread.assert_called_once()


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
                return [(mid, 123, 1795711918, 2, 0, "u", blob)]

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


if __name__ == "__main__":
    unittest.main()
