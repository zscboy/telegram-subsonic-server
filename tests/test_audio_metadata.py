from __future__ import annotations

import asyncio
import hashlib
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from telegram_subsonic.audio_metadata import (  # noqa: E402
    TechMetadataService, format_tech_metadata, parse_flac_streaminfo,
)
from telegram_subsonic.config import Config  # noqa: E402
from telegram_subsonic.db import Database  # noqa: E402
from telegram_subsonic.server import create_app  # noqa: E402
from telegram_subsonic.sync import SyncService  # noqa: E402
from telegram_subsonic.telegram_adapter import DocumentData, RateLimitError  # noqa: E402
from test_subsonic import PW, auth  # noqa: E402


def flac(rate=96000, depth=24, channels=2, tail=b""):
    packed = (rate << 44) | ((channels - 1) << 41) | ((depth - 1) << 36) | 123456
    body = (4096).to_bytes(2, "big") * 2 + b"\0" * 6 + packed.to_bytes(8, "big") + b"\0" * 16
    assert len(body) == 34
    return b"fLaC" + bytes([0]) + (34).to_bytes(3, "big") + body + tail


def id3(size):
    return b"ID3\x04\0\0" + bytes([(size >> 21) & 127, (size >> 14) & 127,
                                    (size >> 7) & 127, size & 127]) + b"x" * size


class FakeTelegram:
    def __init__(self, files):
        self.files = files
        self.doc_calls = 0
        self.calls = []
        self.reads = []
        self.rate_limit = False
        self.block_event = None
        self.started_event = None
        self.failures = set()

    async def get_document(self, cid, mid):
        self.doc_calls += 1
        self.calls.append((cid, mid))
        if self.started_event is not None:
            self.started_event.set()
        if self.block_event is not None:
            await self.block_event.wait()
        if (cid, mid) in self.failures:
            raise RuntimeError("synthetic Telegram failure")
        if self.rate_limit:
            raise RateLimitError(60)
        data = self.files.get((cid, mid))
        return DocumentData(data, len(data), "audio/flac") if data else None

    async def iter_download(self, doc, offset, request_size):
        pos = offset
        while pos < len(doc.handle):
            chunk = doc.handle[pos:pos + request_size]
            self.reads.append((offset, request_size, len(chunk)))
            yield chunk
            pos += len(chunk)


def seed(db, *, name="song.flac", mime="audio/flac", size=100000, message=2):
    channel = db.upsert_channel(111, "Album")
    album = db.album_for_channel(channel["id"])
    db.upsert_track(channel["id"], album["id"], {
        "telegram_message_id": message, "telegram_document_id": 9000 + message,
        "title": "Song", "artist": "Artist", "file_name": name,
        "mime_type": mime, "size_bytes": size, "duration_seconds": 199,
        "position": 1,
    })
    return album, db.get_album(album["id"])["tracks"][0]


def add_track(db, album, *, message=3, position=2):
    db.upsert_track(album["channel_id"], album["id"], {
        "telegram_message_id": message, "telegram_document_id": 9000 + message,
        "title": f"Song {message}", "artist": "Artist",
        "file_name": f"song-{message}.flac", "mime_type": "audio/flac",
        "size_bytes": 100000, "duration_seconds": 199, "position": position,
    })
    return db.get_album(album["id"])["tracks"][-1]


class ParserTests(unittest.TestCase):
    def test_representative_flac_specs_and_human_format(self):
        for rate, depth, channels, human in [
            (44100, 16, 2, "16-bit/44.1 kHz"), (48000, 24, 2, "24-bit/48 kHz"),
            (88200, 24, 2, "24-bit/88.2 kHz"), (96000, 24, 2, "24-bit/96 kHz"),
            (176400, 24, 6, "24-bit/176.4 kHz"), (192000, 32, 1, "32-bit/192 kHz"),
        ]:
            got = parse_flac_streaminfo(flac(rate, depth, channels))
            self.assertEqual(got, {"sampling_rate": rate, "bit_depth": depth,
                                   "channel_count": channels})
            self.assertEqual(format_tech_metadata(got), human)

    def test_malformed_truncated_and_id3(self):
        self.assertIsNone(parse_flac_streaminfo(b""))
        self.assertIsNone(parse_flac_streaminfo(flac()[:41]))
        self.assertIsNone(parse_flac_streaminfo(b"fLaC" + b"\0" * 38))
        bad = bytearray(flac()); bad[4] = 1
        self.assertIsNone(parse_flac_streaminfo(bytes(bad)))
        self.assertIsNone(parse_flac_streaminfo(flac(rate=0)))
        self.assertEqual(parse_flac_streaminfo(id3(20) + flac())["sampling_rate"], 96000)


class MigrationAndServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_old_schema_migration_preserves_track(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "music.db"
            conn = sqlite3.connect(path)
            conn.executescript("""
                CREATE TABLE schema_version(version INTEGER NOT NULL);
                INSERT INTO schema_version VALUES(1);
                CREATE TABLE tracks(id INTEGER PRIMARY KEY, album_id INTEGER NOT NULL,
                  channel_id INTEGER NOT NULL, telegram_message_id INTEGER NOT NULL,
                  telegram_document_id INTEGER, title TEXT NOT NULL DEFAULT '',
                  artist TEXT NOT NULL DEFAULT '', file_name TEXT NOT NULL DEFAULT '',
                  mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
                  size_bytes INTEGER NOT NULL DEFAULT 0,
                  duration_seconds INTEGER NOT NULL DEFAULT 0,
                  position INTEGER NOT NULL DEFAULT 0,
                  status TEXT NOT NULL DEFAULT 'active', last_seen_at TEXT,
                  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                  UNIQUE(channel_id,telegram_message_id));
                INSERT INTO tracks(id,album_id,channel_id,telegram_message_id,title,
                  file_name,mime_type,size_bytes,created_at,updated_at)
                  VALUES(7,1,1,2,'Old','old.flac','audio/flac',123,'x','x');
            """)
            conn.commit(); conn.close()
            db = Database(path)
            row = dict(db.conn.execute("SELECT * FROM tracks WHERE id=7").fetchone())
            self.assertEqual((row["title"], row["tech_metadata_status"]), ("Old", ""))
            self.assertIsNone(row["sampling_rate"])
            self.assertEqual(db.conn.execute("SELECT version FROM schema_version").fetchone()[0], 2)
            db.close()

    async def test_existing_album_bounded_backfill_then_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "music.db")
            album, track = seed(db, size=1_000_000)
            fake = FakeTelegram({(111, 2): flac(tail=b"z" * 1_000_000)})
            service = TechMetadataService(db, fake)
            self.assertEqual((await service.ensure_album(album["id"]))["ok"], 1)
            self.assertEqual(fake.reads, [(0, 4096, 4096)])  # never whole file
            self.assertEqual(db.get_track(track["id"])["sampling_rate"], 96000)
            self.assertEqual((await service.ensure_album(album["id"]))["ok"], 0)
            self.assertEqual(fake.doc_calls, 1)  # cached
            # Unchanged full-scan upsert preserves specs; a changed file clears them.
            same = {"telegram_message_id": 2, "telegram_document_id": 9002,
                    "title": "Song", "artist": "Artist", "file_name": "song.flac",
                    "mime_type": "audio/flac", "size_bytes": 1_000_000,
                    "duration_seconds": 199, "position": 1}
            db.upsert_track(album["channel_id"], album["id"], same)
            self.assertEqual(db.get_track(track["id"])["sampling_rate"], 96000)
            db.upsert_track(album["channel_id"], album["id"], {**same, "size_bytes": 999})
            self.assertEqual(db.get_track(track["id"])["tech_metadata_status"], "")
            self.assertIsNone(db.get_track(track["id"])["sampling_rate"])
            db.close()

    async def test_large_id3_unsupported_invalid_and_rate_limit_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "music.db")
            album, track = seed(db)
            fake = FakeTelegram({(111, 2): id3(9000) + flac(88200)})
            service = TechMetadataService(db, fake)
            await service.ensure_album(album["id"])
            self.assertEqual(db.get_track(track["id"])["sampling_rate"], 88200)
            self.assertLessEqual(sum(x[2] for x in fake.reads), 8192)
            db.close()

        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "music.db")
            album, track = seed(db, name="song.mp3", mime="audio/mpeg")
            fake = FakeTelegram({})
            stats = await TechMetadataService(db, fake).ensure_album(album["id"])
            self.assertEqual((stats["unsupported"], fake.doc_calls), (1, 0))
            self.assertIsNone(db.get_track(track["id"])["sampling_rate"])
            db.close()

        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "music.db")
            album, track = seed(db)
            fake = FakeTelegram({(111, 2): flac()}); fake.rate_limit = True
            service = TechMetadataService(db, fake)
            self.assertEqual((await service.ensure_album(album["id"]))["rate_limited"], 1)
            self.assertEqual(db.get_track(track["id"])["tech_metadata_status"], "")
            fake.rate_limit = False
            service._paused_until = 0  # simulate Telegram's wait elapsing
            self.assertEqual((await service.ensure_album(album["id"]))["ok"], 1)
            db.close()


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_lazy_album_json_xml_search_and_web(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"; db = Database(data / "music.db")
            album, track = seed(db)
            fake = FakeTelegram({(111, 2): flac()})
            sync = SyncService(db, fake, data)
            cfg = Config(data_dir=data, password=PW, subsonic_username="chen")
            client = TestClient(TestServer(create_app(cfg, db, fake, sync)))
            await client.start_server()
            try:
                r = await client.get("/rest/getAlbum.view", params=auth(id=f"al-{album['id']}"))
                song = (await r.json())["subsonic-response"]["album"]["song"][0]
                self.assertNotIn("samplingRate", song)  # browsing never waits
                await sync.tech_metadata.ensure_album(album["id"])
                r = await client.get("/rest/getAlbum.view", params=auth(id=f"al-{album['id']}"))
                song = (await r.json())["subsonic-response"]["album"]["song"][0]
                self.assertEqual((song["samplingRate"], song["bitDepth"], song["channelCount"]),
                                 (96000, 24, 2))
                self.assertTrue(all(isinstance(song[k], int) for k in
                                    ("samplingRate", "bitDepth", "channelCount")))
                r = await client.get("/rest/search3.view", params=auth(query="Song"))
                song = (await r.json())["subsonic-response"]["searchResult3"]["song"][0]
                self.assertEqual(song["samplingRate"], 96000)
                params = auth(id=f"tr-{track['id']}"); params.pop("f")
                xml = await (await client.get("/rest/getSong.view", params=params)).text()
                self.assertIn('samplingRate="96000"', xml)
                self.assertIn('bitDepth="24"', xml)
                self.assertIn('channelCount="2"', xml)
                await client.post("/login", data={"username": "chen", "password": PW},
                                  allow_redirects=False)
                page = await (await client.get(f"/album/{album['id']}")).text()
                self.assertIn("FLAC · 24-bit/96 kHz", page)
                self.assertEqual(fake.doc_calls, 1)
            finally:
                await client.close(); db.close()



class BackgroundQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_browsing_returns_while_header_blocked_then_deduped_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"; db = Database(data / "music.db")
            album, track = seed(db)
            fake = FakeTelegram({(111, 2): flac()})
            fake.block_event = asyncio.Event()
            fake.started_event = asyncio.Event()
            sync = SyncService(db, fake, data)
            cfg = Config(data_dir=data, password=PW, subsonic_username="chen")
            client = TestClient(TestServer(create_app(cfg, db, fake, sync)))
            await client.start_server()
            try:
                # The fake Telegram read stays blocked until this test releases
                # it.  Every browse path must still answer from SQLite; the
                # timeout is only a failure guard, not a timing assertion.
                r = await asyncio.wait_for(
                    client.get("/rest/getAlbum.view", params=auth(id=f"al-{album['id']}")), 2)
                song = (await r.json())["subsonic-response"]["album"]["song"][0]
                self.assertNotIn("samplingRate", song)
                await asyncio.wait_for(fake.started_event.wait(), 2)

                r = await asyncio.wait_for(
                    client.get("/rest/getSong.view", params=auth(id=f"tr-{track['id']}")), 2)
                self.assertNotIn(
                    "samplingRate", (await r.json())["subsonic-response"]["song"])
                await client.post("/login", data={"username": "chen", "password": PW},
                                  allow_redirects=False)
                page = await asyncio.wait_for(client.get(f"/album/{album['id']}"), 2)
                self.assertEqual(page.status, 200)
                self.assertNotIn("24-bit/96 kHz", await page.text())
                self.assertEqual(sync.tech_metadata.schedule_album(album["id"]), 0)
                self.assertEqual(fake.doc_calls, 1)  # one shared job, no duplicates

                # Explicit sync joins that same blocked job rather than
                # starting another Telegram read or deadlocking.
                explicit = asyncio.create_task(sync.tech_metadata.ensure_album(album["id"]))
                await asyncio.sleep(0)
                self.assertFalse(explicit.done())
                fake.block_event.set()
                self.assertEqual((await asyncio.wait_for(explicit, 2))["ok"], 1)
                self.assertEqual(fake.doc_calls, 1)
                self.assertEqual(db.get_track(track["id"])["sampling_rate"], 96000)

                r = await client.get("/rest/getAlbum.view", params=auth(id=f"al-{album['id']}"))
                song = (await r.json())["subsonic-response"]["album"]["song"][0]
                self.assertEqual(song["samplingRate"], 96000)
            finally:
                fake.block_event.set()
                await client.close(); db.close()

    async def test_individual_failure_does_not_stop_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "music.db")
            album, first = seed(db)
            second = add_track(db, album)
            fake = FakeTelegram({(111, 2): flac(), (111, 3): flac(48000)})
            fake.failures = {(111, 2)}
            service = TechMetadataService(db, fake)
            self.assertEqual(service.schedule_album(album["id"]), 2)
            stats = await service.ensure_album(album["id"])
            self.assertEqual((stats["failed"], stats["ok"]), (1, 1))
            self.assertEqual(fake.calls, [(111, 2), (111, 3)])
            self.assertEqual(db.get_track(first["id"])["tech_metadata_status"], "")
            self.assertEqual(db.get_track(second["id"])["sampling_rate"], 48000)
            await service.close(); db.close()

    async def test_floodwait_stops_queue_and_cooldown_suppresses_requeue(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "music.db")
            album, _first = seed(db)
            add_track(db, album)
            fake = FakeTelegram({(111, 2): flac(), (111, 3): flac(48000)})
            fake.rate_limit = True
            service = TechMetadataService(db, fake)
            self.assertEqual(service.schedule_album(album["id"]), 2)
            stats = await service.ensure_album(album["id"])
            self.assertEqual(stats["rate_limited"], 1)
            self.assertEqual(fake.calls, [(111, 2)])  # second track not hammered
            self.assertEqual(service.schedule_album(album["id"]), 0)
            self.assertEqual((await service.ensure_album(album["id"]))["rate_limited"], 1)
            self.assertEqual(fake.doc_calls, 1)

            fake.rate_limit = False
            service._paused_until = 0  # simulate the FloodWait elapsing
            self.assertEqual((await service.ensure_album(album["id"]))["ok"], 2)
            await service.close(); db.close()

    async def test_close_cancels_blocked_worker_and_leaves_row_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "music.db")
            album, track = seed(db)
            fake = FakeTelegram({(111, 2): flac()})
            fake.block_event = asyncio.Event()
            fake.started_event = asyncio.Event()
            service = TechMetadataService(db, fake)
            service.schedule_album(album["id"])
            await asyncio.wait_for(fake.started_event.wait(), 2)
            await asyncio.wait_for(service.close(), 2)
            self.assertIsNone(service._worker)
            self.assertEqual(service._jobs, {})
            self.assertEqual(db.get_track(track["id"])["tech_metadata_status"], "")
            db.close()

    async def test_specs_persist_in_track_fields_across_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "music.db"
            db = Database(path)
            album, track = seed(db)
            fake = FakeTelegram({(111, 2): flac(96000, 24, 2)})
            service = TechMetadataService(db, fake)
            service.schedule_album(album["id"])
            self.assertEqual((await service.ensure_album(album["id"]))["ok"], 1)
            await service.close(); db.close()

            # A fresh process/service reads the completed track's own SQLite
            # fields.  The new fake has no file at all, proving no re-read.
            reopened = Database(path)
            row = reopened.get_track(track["id"])
            self.assertEqual(
                (row["sampling_rate"], row["bit_depth"], row["channel_count"],
                 row["tech_metadata_status"]),
                (96000, 24, 2, "ok"),
            )
            no_telegram = FakeTelegram({})
            service = TechMetadataService(reopened, no_telegram)
            self.assertEqual(service.schedule_album(album["id"]), 0)
            self.assertEqual((await service.ensure_album(album["id"]))["ok"], 0)
            self.assertEqual(no_telegram.doc_calls, 0)
            await service.close(); reopened.close()

if __name__ == "__main__":
    unittest.main()
