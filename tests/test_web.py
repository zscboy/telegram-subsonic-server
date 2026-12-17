from __future__ import annotations

import asyncio
import hashlib
import io
import re
import shutil
import subprocess
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from telegram_subsonic.config import Config  # noqa: E402
from telegram_subsonic.db import Database  # noqa: E402
from telegram_subsonic.server import artist_id, create_app  # noqa: E402
from telegram_subsonic.sync import SyncService  # noqa: E402
from test_subsonic import AUDIO, PW, Fake, auth  # noqa: E402


class WebTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        self.db = Database(self.data / "music.db")
        self.fake = Fake()
        self.sync = SyncService(self.db, self.fake, self.data)
        self.cfg = Config(data_dir=self.data, password=PW,
                          subsonic_username="chen", max_streams=2)
        self.client = TestClient(TestServer(create_app(self.cfg, self.db, self.fake, self.sync)))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.db.close()
        self.tmp.cleanup()

    async def login(self, **headers):
        response = await self.client.post(
            "/login", data={"username": "chen", "password": PW},
            headers=headers or None, allow_redirects=False,
        )
        self.assertEqual(response.status, 302)
        self.assertEqual(response.headers["Location"], "/")
        return response

    @staticmethod
    def csrf_from(html_text: str) -> str:
        match = re.search(r'name="csrf" value="([^"]+)"', html_text)
        if not match:
            raise AssertionError("CSRF token not found")
        return match.group(1)

    async def test_login_required_wrong_password_and_empty_library(self):
        response = await self.client.get("/", allow_redirects=False)
        self.assertEqual((response.status, response.headers["Location"]), (302, "/login"))

        response = await self.client.get("/login")
        text = await response.text()
        self.assertEqual(response.status, 200)
        self.assertIn("用 config.json 里的 Subsonic 用户名和密码登录", text)
        self.assertNotIn(PW, text)

        for path in ("/web/cover/1", "/web/audio/1", "/web/status"):
            response = await self.client.get(path)
            self.assertEqual(response.status, 401, path)
            await response.read()

        response = await self.client.post(
            "/login", data={"username": "chen", "password": "wrong-password"},
            allow_redirects=False,
        )
        self.assertEqual(response.status, 401)
        self.assertIn("用户名或密码不对", await response.text())

        response = await self.login()
        cookie = response.headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        self.assertNotIn("Secure", cookie)  # plain HTTP must still be usable
        self.assertNotIn(PW, cookie)

        response = await self.client.get("/")
        text = await response.text()
        self.assertEqual(response.status, 200)
        self.assertIn("曲库还是空的", text)
        self.assertIn("同步 Telegram", text)
        self.assertIn("0 张专辑", text)
        self.assertNotIn(PW, text)

        response = await self.client.get("/artists")
        self.assertIn("曲库还是空的", await response.text())
        response = await self.client.get("/search", params={"q": "nothing"})
        self.assertIn("没搜到", await response.text())

    async def test_browse_search_album_player_media_and_logout(self):
        await self.sync.run("full")
        await self.login()
        albums = {a["title"]: a for a in self.db.list_albums()}
        album = albums["奮鬥"]

        text = await (await self.client.get("/")).text()
        self.assertIn("奮鬥", text)
        self.assertIn("No Artist Album", text)
        self.assertIn(f'/web/cover/{album["id"]}', text)
        self.assertIn("无封面", text)
        self.assertIn("2 张专辑", text)
        csrf = self.csrf_from(text)

        text = await (await self.client.get("/artists")).text()
        self.assertIn("甄妮", text)
        self.assertIn("未知艺人", text)
        text = await (await self.client.get(f"/artist/{artist_id('甄妮')}")).text()
        self.assertIn("奮鬥", text)

        text = await (await self.client.get("/search", params={"q": "First"})).text()
        self.assertIn("曲目", text)
        self.assertIn("First", text)
        text = await (await self.client.get("/search", params={"q": "甄妮"})).text()
        self.assertIn("艺人", text)
        self.assertIn("奮鬥", text)

        detail = self.db.get_album(album["id"])
        first = detail["tracks"][0]
        text = await (await self.client.get(f"/album/{album['id']}")).text()
        self.assertLess(text.index("First"), text.index("Second"))
        self.assertIn("2:03", text)
        self.assertIn("FLAC", text)
        self.assertIn('<audio id="player" controls preload="none">', text)
        self.assertIn("上一首", text)
        self.assertIn("下一首", text)
        self.assertIn("ended", text)  # automatic next track
        self.assertIn(f'/web/audio/{first["id"]}', text)
        self.assertIn("iPhone Safari 尚未真机验证", text)
        self.assertNotIn("samplingRate", text)
        self.assertNotIn(PW, text)

        response = await self.client.get(f"/web/cover/{album['id']}")
        self.assertEqual(response.status, 200)
        self.assertTrue((await response.read()).startswith(b"\xff\xd8"))

        response = await self.client.get(
            f"/web/audio/{first['id']}", headers={"Range": "bytes=5000-5999"}
        )
        self.assertEqual(response.status, 206)
        self.assertEqual(await response.read(), AUDIO[5000:6000])
        self.assertEqual(response.headers["Content-Range"], f"bytes 5000-5999/{len(AUDIO)}")
        self.assertEqual(response.headers["Content-Type"], "audio/flac")

        for path in ("/album/not-a-number", "/web/cover/1%2F..%2Fmusic.db",
                     "/web/audio/..%2Fmusic.db", "/album/9999"):
            response = await self.client.get(path)
            self.assertEqual(response.status, 404, path)
            await response.read()

        response = await self.client.post("/logout", data={"csrf": "wrong"},
                                          allow_redirects=False)
        self.assertEqual(response.status, 403)
        response = await self.client.post("/logout", data={"csrf": csrf},
                                          allow_redirects=False)
        self.assertEqual((response.status, response.headers["Location"]), (302, "/login"))
        response = await self.client.get("/", allow_redirects=False)
        self.assertEqual(response.status, 302)
        response = await self.client.get(f"/web/audio/{first['id']}")
        self.assertEqual(response.status, 401)

    async def test_manual_sync_duplicate_guard_and_no_secrets(self):
        out = io.StringIO()
        with redirect_stdout(out):
            login = await self.login()
            cookie_header = login.headers["Set-Cookie"]
            cookie_value = cookie_header.split(";", 1)[0].split("=", 1)[1]
            text = await (await self.client.get("/")).text()
            csrf = self.csrf_from(text)

            # A second click while sync holds its lock must not start another.
            await self.sync._lock.acquire()
            try:
                response = await self.client.post(
                    "/sync", data={"csrf": csrf}, allow_redirects=False
                )
                self.assertEqual(response.headers["Location"], "/?sync=already")
            finally:
                self.sync._lock.release()

            response = await self.client.post(
                "/sync", data={"csrf": csrf}, allow_redirects=False
            )
            self.assertEqual(response.headers["Location"], "/?sync=started")
            for _ in range(100):
                status = await (await self.client.get("/web/status")).json()
                if not status["running"] and status["album_count"] == 2:
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(status["album_count"], 2)
            self.assertEqual(status["track_count"], 3)
            text = await (await self.client.get("/")).text()
            self.assertIn("奮鬥", text)

        log = out.getvalue()
        subsonic_token = hashlib.md5((PW + "abc123").encode()).hexdigest()
        secret_path = self.data / ".web-cookie-secret"
        self.assertTrue(secret_path.is_file())
        self.assertEqual(stat.S_IMODE(secret_path.stat().st_mode), 0o600)
        for secret in (PW, cookie_value, csrf, subsonic_token,
                       secret_path.read_bytes().hex()):
            self.assertNotIn(secret, log)
            self.assertNotIn(secret, text if secret != csrf else "")

    async def test_https_cookie_tampering_and_metadata_escaping(self):
        await self.sync.run("full")
        with self.db._lock, self.db.conn:
            self.db.conn.execute(
                "UPDATE albums SET title=? WHERE title=?",
                ("<script>alert(1)</script>", "奮鬥"),
            )
        response = await self.login(**{"X-Forwarded-Proto": "https"})
        self.assertIn("Secure", response.headers["Set-Cookie"])

        # The Secure cookie is for the HTTPS deployment; log in again over
        # this test's plain HTTP to inspect the page itself.
        self.client.session.cookie_jar.clear()
        await self.login()
        text = await (await self.client.get("/")).text()
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", text)
        self.assertNotIn("<script>alert(1)</script>", text)

        self.client.session.cookie_jar.clear()
        response = await self.client.get(
            "/", headers={"Cookie": "telegram_subsonic_web=tampered.value"},
            allow_redirects=False,
        )
        self.assertEqual((response.status, response.headers["Location"]), (302, "/login"))


    async def test_home_pagination_137_albums(self):
        await self.login()

        # Empty library: one page, both directions disabled, no error.
        response = await self.client.get("/", params={"page": "99"})
        text = await response.text()
        self.assertEqual(response.status, 200)
        self.assertIn("曲库还是空的", text)
        self.assertIn("第 1 / 1 页", text)
        self.assertEqual(text.count('<article class="album">'), 0)

        for number in range(1, 138):
            channel = self.db.upsert_channel(10000 + number, f"Album {number:03d}")
            album = self.db.album_for_channel(channel["id"])
            self.db.upsert_track(channel["id"], album["id"], {
                "telegram_message_id": 1,
                "title": f"Track {number:03d}",
                "artist": f"Artist {number:03d}",
                "file_name": f"{number:03d}.flac",
                "mime_type": "audio/flac",
                "size_bytes": 1000,
                "duration_seconds": 60,
                "position": 1,
            })

        # Page 1: exactly 24 cards in the HTML, full-library statistics.
        text = await (await self.client.get("/")).text()
        self.assertEqual(text.count('<article class="album">'), 24)
        self.assertIn("Album 001", text)
        self.assertIn("Album 024", text)
        self.assertNotIn("Album 025", text)
        self.assertIn("137 张专辑 · 137 首曲目 · 137 位艺人", text)
        self.assertIn("第 1 / 6 页", text)
        self.assertIn('<span class="page-disabled" aria-disabled="true">上一页</span>', text)
        self.assertIn('<a href="/?page=2" rel="next">下一页</a>', text)
        self.assertEqual(text.count('class="pagination"'), 2)  # above and below
        csrf = self.csrf_from(text)

        # Last page: 137 = 5*24 + 17.
        text = await (await self.client.get("/", params={"page": "6"})).text()
        self.assertEqual(text.count('<article class="album">'), 17)
        self.assertIn("Album 121", text)
        self.assertIn("Album 137", text)
        self.assertNotIn("Album 120", text)
        self.assertIn("137 张专辑 · 137 首曲目 · 137 位艺人", text)
        self.assertIn("第 6 / 6 页", text)
        self.assertIn('<a href="/?page=5" rel="prev">上一页</a>', text)
        self.assertIn('<span class="page-disabled" aria-disabled="true">下一页</span>', text)
        self.assertIn('name="page" value="6"', text)

        # Bad / out-of-range page numbers clamp instead of failing.
        for raw, marker, cards in (
            ("abc", "第 1 / 6 页", 24),
            ("0", "第 1 / 6 页", 24),
            ("-3", "第 1 / 6 页", 24),
            ("2.5", "第 1 / 6 页", 24),
            ("999", "第 6 / 6 页", 17),
        ):
            response = await self.client.get("/", params={"page": raw})
            text = await response.text()
            self.assertEqual(response.status, 200, raw)
            self.assertIn(marker, text, raw)
            self.assertEqual(text.count('<article class="album">'), cards, raw)

        # Starting sync from page 3 returns to page 3; status polling then
        # reloads that same URL.
        await self.sync._lock.acquire()
        try:
            response = await self.client.post(
                "/sync", data={"csrf": csrf, "page": "3"}, allow_redirects=False
            )
            self.assertEqual(response.headers["Location"], "/?page=3&sync=already")
        finally:
            self.sync._lock.release()


    async def test_album_track_pagination_78_songs(self):
        await self.login()
        empty_channel = self.db.upsert_channel(30000, "Empty Album")
        empty = self.db.album_for_channel(empty_channel["id"])
        response = await self.client.get(f"/album/{empty['id']}", params={"page": "99"})
        self.assertEqual(response.status, 200)
        self.assertIn("还没有扫到曲目", await response.text())

        channel = self.db.upsert_channel(31000, "Big Album")
        album = self.db.album_for_channel(channel["id"])
        for number in range(1, 79):
            self.db.upsert_track(channel["id"], album["id"], {
                "telegram_message_id": number,
                "title": f"Song {number:03d}" + (" <b>&" if number == 78 else ""),
                "artist": "Singer",
                "file_name": f"{number:03d}.flac",
                "mime_type": "audio/flac",
                "size_bytes": 1000,
                "duration_seconds": 60,
                "position": number,
            })
        aid = album["id"]

        text = await (await self.client.get(f"/album/{aid}")).text()
        self.assertEqual(text.count('<button class="track"'), 20)
        self.assertIn("78 首 · 1:18:00", text)
        self.assertIn("001.flac", text)
        self.assertNotIn("021.flac", text)  # row HTML is one page only
        self.assertIn("第 1 / 4 页", text)
        self.assertEqual(text.count('class="pagination"'), 2)
        self.assertIn('<span class="page-disabled" aria-disabled="true">上一页</span>', text)
        self.assertIn(f'<a href="/album/{aid}?page=2" rel="next">下一页</a>', text)
        # Lightweight whole-album queue crosses pages, with safe JSON escaping.
        self.assertIn('"Song 078 \\u003cb\\u003e\\u0026"', text)
        self.assertIn("Number(b.dataset.index)===index", text)
        self.assertIn("audio.addEventListener('ended'", text)
        self.assertNotIn("telegram_message_id", text)

        text = await (await self.client.get(f"/album/{aid}", params={"page": "4"})).text()
        self.assertEqual(text.count('<button class="track"'), 18)
        self.assertIn('<span class="num">61</span>', text)
        self.assertIn('<span class="num">78</span>', text)
        self.assertIn("78 首 · 1:18:00", text)
        self.assertIn("第 4 / 4 页", text)
        self.assertIn(f'<a href="/album/{aid}?page=3" rel="prev">上一页</a>', text)
        self.assertIn('<span class="page-disabled" aria-disabled="true">下一页</span>', text)

        for raw, marker, rows in (
            ("abc", "第 1 / 4 页", 20), ("0", "第 1 / 4 页", 20),
            ("-2", "第 1 / 4 页", 20), ("999", "第 4 / 4 页", 18),
        ):
            response = await self.client.get(f"/album/{aid}", params={"page": raw})
            text = await response.text()
            self.assertEqual(response.status, 200, raw)
            self.assertIn(marker, text, raw)
            self.assertEqual(text.count('<button class="track"'), rows, raw)

        # A search link to track 65 lands on page 4 and preselects it.
        track65 = self.db.album_queue(aid)[64]
        text = await (await self.client.get(
            f"/album/{aid}", params={"track": str(track65["id"])} )).text()
        self.assertIn("第 4 / 4 页", text)
        self.assertIn('"initial": 64', text)

        # Subsonic is not paginated with the web page.
        response = await self.client.get(
            "/rest/getAlbum.view", params=auth(id=f"al-{aid}"))
        body = (await response.json())["subsonic-response"]
        self.assertEqual(len(body["album"]["song"]), 78)


    async def test_global_player_in_place_navigation_and_album_entry(self):
        # No player before login.
        text = await (await self.client.get("/login")).text()
        self.assertNotIn('id="global-player"', text)
        self.assertNotIn("<audio", text)

        await self.login()
        channel = self.db.upsert_channel(41000, "Big Album")
        album = self.db.album_for_channel(channel["id"])
        for number in range(1, 79):
            self.db.upsert_track(channel["id"], album["id"], {
                "telegram_message_id": number,
                "title": f"Song {number:03d}",
                "artist": "Singer",
                "file_name": f"{number:03d}.flac",
                "mime_type": "audio/flac",
                "size_bytes": 1000,
                "duration_seconds": 60,
                "position": number,
            })
        aid = album["id"]

        # Every logged-in page carries exactly one audio element, in the
        # fixed bottom player outside the replaceable <main>.
        for path in ("/", "/artists", f"/album/{aid}", "/search?q=Song"):
            text = await (await self.client.get(path)).text()
            self.assertEqual(text.count('<audio id="player"'), 1, path)
            self.assertIn('<main id="app-main">', text, path)
            self.assertLess(text.index("</main>"),
                            text.index('id="global-player"'), path)
            self.assertIn('id="player-album-link"', text, path)
            self.assertIn("回到专辑", text, path)
            self.assertIn("body.has-player{padding-bottom:", text, path)
            self.assertNotIn("location.reload", text, path)
            self.assertNotIn("当前播放会停", text, path)

        text = await (await self.client.get("/")).text()
        self.assertIn('<form id="sync-form" action="/sync" method="post">', text)

        # In-place navigation, history, race guard, safe-link rules, sync
        # without reload, and a queue that lives outside the page content.
        for marker in (
            "new DOMParser()", "history.pushState", "'popstate'",
            "seq!==navSeq", "event.ctrlKey", "event.metaKey",
            "event.shiftKey", "a.hasAttribute('download')",
            "url.origin!==location.origin", "NAV_PATHS",
            "form.classList.contains('search')", "form.id==='sync-form'",
            "if(syncPosting) return", "never resubmit",
            "preserveScroll", "scrollRestoration",
            "audio.addEventListener('ended'",
            "window.location.href=url",  # ordinary-navigation fallback
        ):
            self.assertIn(marker, text, marker)
        # Logout / audio / covers / API are not swappable navigation.
        nav = re.search(r"var NAV_PATHS=\[(.*?)\];", text, re.S).group(1)
        for forbidden in ("logout", "web", "rest", "login", "sync"):
            self.assertNotIn(forbidden, nav)

        # Back-to-album entry: built from the current track every load, so
        # previous/next/automatic advance move it too; the same track is
        # never reloaded, so src and position survive the trip.
        self.assertIn("'/album/'+queueAlbum.id+'?track='+track.id+'#track-'+track.id", text)
        self.assertIn("audio.dataset.trackId !== String(track.id)", text)
        self.assertIn("already playing this track: locate only", text)
        self.assertIn("preselect, never autoplay", text)
        self.assertIn("do not interrupt", text)
        self.assertIn("row.scrollIntoView({block:'center'})", text)

        # A track from the last page (65 of 78) lands on page 4 with its
        # row present and the whole queue still attached.
        track65 = self.db.album_queue(aid)[64]
        text = await (await self.client.get(
            f"/album/{aid}", params={"track": str(track65["id"])} )).text()
        self.assertIn("第 4 / 4 页", text)
        self.assertIn('"initial": 64', text)
        self.assertIn(f'id="track-{track65["id"]}"', text)
        self.assertIn('"albumTitle": "Big Album"', text)
        self.assertIn('"artist": "Singer"', text)
        self.assertEqual(text.count('<button class="track"'), 18)

        # The shipped JavaScript must at least parse.
        node = shutil.which("node")
        if node:
            script = re.search(r"<script>\n(.*?)</script>\n</body>",
                               text, re.S).group(1)
            target = Path(self.tmp.name) / "global.js"
            target.write_text(script)
            result = subprocess.run([node, "--check", str(target)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
