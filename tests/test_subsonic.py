from __future__ import annotations
import asyncio, hashlib, io, sys, tempfile, unittest
from contextlib import redirect_stdout
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT))
from aiohttp.test_utils import TestClient, TestServer
from telegram_subsonic.config import Config
from telegram_subsonic.db import Database
from telegram_subsonic.sync import SyncService
from telegram_subsonic.telegram_adapter import ChannelData, DocumentData, MessageData, _close_iterator
from telegram_subsonic.server import create_app

AUDIO = bytes((i * 37 + 11) % 256 for i in range(20000))
PW = "correct-horse-battery"

def msg(mid, title, artist="甄妮", size=len(AUDIO), name=None):
    return MessageData(mid, "audio", {"telegram_message_id": mid, "telegram_document_id": 9000+mid,
        "title": title, "artist": artist, "file_name": name or f"{title}.flac",
        "mime_type": "audio/flac", "size_bytes": size, "duration_seconds": 123})

class Fake:
    def __init__(self):
        self.channels = [ChannelData(111, "奮鬥"), ChannelData(222, "No Artist Album")]
        self.messages = {111: [MessageData(1, "photo"), msg(2, "First"), msg(3, "Second")],
                         222: [msg(5, "", artist="", name="orphan.flac")]}
        self.files = {(111,2): AUDIO, (111,3): AUDIO, (222,5): AUDIO}
        self.closed = 0; self.reset = False
    async def list_own_channels(self): return list(self.channels)
    async def iter_messages(self, cid, min_id=0):
        for m in self.messages.get(cid, []):
            if m.message_id > min_id: yield m
    async def download_cover(self, cid, mid): return b"\xff\xd8\xff\xe0jpeg"
    async def get_document(self, cid, mid):
        d = self.files.get((cid, mid)); return DocumentData(d, len(d), "audio/flac") if d else None
    async def iter_download(self, doc, offset, request_size):
        pos = offset
        try:
            while pos < len(doc.handle):
                c = doc.handle[pos:pos+1000]; pos += len(c); yield c
                if self.reset: raise ConnectionResetError()
        finally: self.closed += 1

def auth(**extra):
    salt = "abc123"
    p = {"u": "chen", "t": hashlib.md5((PW+salt).encode()).hexdigest(), "s": salt,
         "v": "1.16.1", "c": "foo_navidrome", "f": "json"}
    p.update(extra); return p

class Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.data = Path(self.tmp.name)/"data"
        self.db = Database(self.data/"music.db"); self.fake = Fake()
        self.sync = SyncService(self.db, self.fake, self.data)
        self.cfg = Config(data_dir=self.data, password=PW, subsonic_username="chen", max_streams=2)
        self.client = TestClient(TestServer(create_app(self.cfg, self.db, self.fake, self.sync)))
        await self.client.start_server()
    async def asyncTearDown(self):
        await self.client.close(); self.db.close(); self.tmp.cleanup()
    async def get(self, m, **kw):
        r = await self.client.get(f"/rest/{m}.view", params=auth(**kw))
        return r, (await r.json())["subsonic-response"]

    async def test_empty_then_sync_and_plugin_flow(self):
        _, b = await self.get("getArtists"); self.assertEqual(b["artists"]["index"], [])
        await self.sync.run("full")
        # foo_navidrome order: ping -> extensions -> folders -> artists -> artist -> album -> cover -> stream
        _, b = await self.get("ping"); self.assertEqual((b["status"], b["version"], b["openSubsonic"]), ("ok","1.16.1",True))
        _, b = await self.get("getOpenSubsonicExtensions"); self.assertEqual(b["openSubsonicExtensions"][0]["name"], "formPost")
        _, b = await self.get("getMusicFolders"); self.assertEqual(b["musicFolders"]["musicFolder"][0]["id"], 1)
        _, b = await self.get("getArtists")
        artists = [a for i in b["artists"]["index"] for a in i["artist"]]
        self.assertEqual({a["name"] for a in artists}, {"甄妮", "未知艺人"})
        aid = [a for a in artists if a["name"]=="甄妮"][0]["id"]
        _, b = await self.get("getArtist", id=aid)
        album = b["artist"]["album"][0]; self.assertEqual(album["name"], "奮鬥"); self.assertTrue(album["coverArt"])
        _, b = await self.get("getAlbum", id=album["id"])
        songs = b["album"]["song"]; self.assertEqual([s["title"] for s in songs], ["First","Second"])
        self.assertEqual((songs[0]["suffix"], songs[0]["contentType"], songs[0]["track"]), ("flac","audio/flac",1))
        self.assertNotIn("samplingRate", songs[0]); self.assertNotIn("year", b["album"])
        r = await self.client.get("/rest/getCoverArt.view", params=auth(id=album["coverArt"]))
        self.assertEqual(r.status, 200); self.assertTrue((await r.read()).startswith(b"\xff\xd8"))
        r = await self.client.get("/rest/stream.view", params=auth(id=songs[0]["id"], format="raw"),
                                  headers={"Range": "bytes=5000-5999"})
        self.assertEqual(r.status, 206); self.assertEqual(await r.read(), AUDIO[5000:6000])
        self.assertEqual(r.headers["Content-Range"], f"bytes 5000-5999/{len(AUDIO)}")
        self.assertEqual(r.headers["Accept-Ranges"], "bytes")

    async def test_auth_failures_and_xml_and_no_secret_log(self):
        out = io.StringIO()
        with redirect_stdout(out):
            r = await self.client.get("/rest/ping.view", params=auth(t="0"*32))
            b = (await r.json())["subsonic-response"]; self.assertEqual(b["error"]["code"], 40)
            r = await self.client.get("/rest/ping.view", params={"f":"json"})
            self.assertEqual((await r.json())["subsonic-response"]["error"]["code"], 10)
            r = await self.client.get("/rest/ping.view", params={k:v for k,v in auth().items() if k!="f"})
            self.assertIn("<subsonic-response", await r.text())
            _, b = await self.get("ping")
        log = out.getvalue()
        for secret in (PW, "abc123", auth()["t"], "u=chen"): self.assertNotIn(secret, log)

    async def test_search_all_songs_lists_and_empty_endpoints(self):
        await self.sync.run("full")
        _, b = await self.get("search3", query="", songCount=2, songOffset=0, artistCount=0, albumCount=0)
        self.assertEqual(len(b["searchResult3"]["song"]), 2)
        _, b = await self.get("search3", query="", songCount=500, songOffset=2)
        self.assertEqual(len(b["searchResult3"]["song"]), 1)
        _, b = await self.get("search3", query="First")
        self.assertEqual(b["searchResult3"]["song"][0]["title"], "First")
        for m, kw in [("getAlbumList2",{"type":"newest","size":10}),("getAlbumList2",{"type":"byYear","fromYear":2020,"toYear":2029}),
                      ("getStarred2",{}),("getGenres",{}),("getPlaylists",{}),("getBookmarks",{}),
                      ("getInternetRadioStations",{}),("getPodcasts",{}),("getNowPlaying",{}),
                      ("getRandomSongs",{"size":2}),("getScanStatus",{}),("getLyrics",{"artist":"x","title":"y"})]:
            _, b = await self.get(m, **kw); self.assertEqual(b["status"], "ok", m)
        _, b = await self.get("getAlbum", id="al-9999"); self.assertEqual(b["error"]["code"], 70)

    async def test_star_rating_scrobble_head_download(self):
        await self.sync.run("full")
        _, b = await self.get("search3", query="First"); sid = b["searchResult3"]["song"][0]["id"]
        await self.get("star", id=sid); await self.get("setRating", id=sid, rating=5)
        await self.get("scrobble", id=sid, submission="true")
        _, b = await self.get("getSong", id=sid)
        self.assertEqual((b["song"]["userRating"], b["song"]["playCount"]), (5,1)); self.assertIn("starred", b["song"])
        r = await self.client.head("/rest/stream.view", params=auth(id=sid))
        self.assertEqual((r.status, r.headers["Content-Length"]), (200, str(len(AUDIO))))
        r = await self.client.get("/rest/download.view", params=auth(id=sid))
        self.assertEqual(await r.read(), AUDIO); self.assertIn("attachment", r.headers["Content-Disposition"])
        # transcode request still returns original bytes, never converted
        r = await self.client.get("/rest/stream.view", params=auth(id=sid, format="mp3", maxBitRate=128),
                                  headers={"Range":"bytes=0-99"})
        self.assertEqual(await r.read(), AUDIO[:100])

    async def test_client_disconnect_releases_stream(self):
        await self.sync.run("full"); self.fake.reset = True
        r = await self.client.get("/rest/stream.view", params=auth(id="tr-1"))
        try: await r.read()
        except Exception: pass
        self.fake.reset = False
        r = await self.client.get("/rest/stream.view", params=auth(id="tr-1"), headers={"Range":"bytes=0-9"})
        self.assertEqual(await r.read(), AUDIO[:10])

    async def test_telethon_close_shape(self):
        class It:
            def __init__(self): self.n=0
            async def close(self): self.n+=1
        it=It(); await _close_iterator(it); self.assertEqual(it.n,1)

    def test_config_safety(self):
        with self.assertRaises(SystemExit): Config(host="0.0.0.0", password="short").validate(require_telegram=False)
        Config(host="0.0.0.0", password=PW).validate(require_telegram=False)
        self.assertEqual(Config().port, 4533)

if __name__ == "__main__": unittest.main()
