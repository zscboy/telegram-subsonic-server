from __future__ import annotations

import asyncio
import io
import os
import random
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from PIL import Image  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from telegram_subsonic import cover_art  # noqa: E402
from telegram_subsonic.config import Config  # noqa: E402
from telegram_subsonic.cover_art import CoverThumbnailer, cover_size  # noqa: E402
from telegram_subsonic.db import Database  # noqa: E402
from telegram_subsonic.server import create_app  # noqa: E402
from telegram_subsonic.sync import SyncService  # noqa: E402
from test_subsonic import PW, Fake, auth  # noqa: E402


def noisy_image(size=(1600, 900), seed=7):
    rng = random.Random(seed)
    return Image.frombytes("RGB", size, rng.randbytes(size[0] * size[1] * 3))


class CoverTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"
        self.db = Database(self.data / "music.db")
        self.fake = Fake()
        self.sync = SyncService(self.db, self.fake, self.data)
        await self.sync.run("full")
        self.album = next(a for a in self.db.list_albums() if a.get("has_cover"))
        internal = self.db.get_album(self.album["id"], include_internal=True)
        self.source = self.data / internal["cover_path"]
        cfg = Config(data_dir=self.data, password=PW, subsonic_username="chen")
        self.client = TestClient(TestServer(create_app(cfg, self.db, self.fake, self.sync)))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.db.close()
        self.tmp.cleanup()

    async def cover(self, **params):
        return await self.client.get(
            "/rest/getCoverArt.view",
            params=auth(id=f"al-{self.album['id']}", **params),
        )

    def test_size_bounds(self):
        self.assertEqual(cover_size(None), 512)
        self.assertEqual(cover_size("nonsense"), 512)
        self.assertEqual(cover_size("0"), 512)
        self.assertEqual(cover_size("1"), 16)
        self.assertEqual(cover_size("99999"), 1200)
        self.assertEqual(cover_size("300"), 300)

    async def test_default_explicit_aspect_cache_and_conditional(self):
        noisy_image().save(self.source, format="JPEG", quality=95)
        original_bytes = self.source.stat().st_size

        response = await self.cover()
        body = await response.read()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Content-Type"], "image/jpeg")
        self.assertIn("private", response.headers["Cache-Control"])
        with Image.open(io.BytesIO(body)) as image:
            self.assertEqual(image.size, (512, 288))
        self.assertLess(len(body), original_bytes)
        etag = response.headers["ETag"]
        cache_files = list((self.data / "cover-thumbnails").glob("*"))
        self.assertEqual(len(cache_files), 1)
        cache_mtime = cache_files[0].stat().st_mtime_ns

        response = await self.cover()
        self.assertEqual(await response.read(), body)
        self.assertEqual(response.headers["ETag"], etag)
        self.assertEqual(cache_files[0].stat().st_mtime_ns, cache_mtime)

        response = await self.client.get(
            "/rest/getCoverArt.view",
            params=auth(id=f"al-{self.album['id']}"),
            headers={"If-None-Match": etag},
        )
        self.assertEqual(response.status, 304)
        self.assertEqual(await response.read(), b"")

        response = await self.cover(size=200)
        with Image.open(io.BytesIO(await response.read())) as image:
            self.assertEqual(image.size[0], 200)
            self.assertEqual(image.size, (200, 113))

    async def test_cache_invalidation_transparency_and_corrupt_fallback(self):
        Image.new("RGB", (900, 900), "red").save(self.source, format="JPEG")
        first = await self.cover(size=128)
        first_etag = first.headers["ETag"]
        await first.read()

        old = self.source.stat()
        Image.new("RGB", (900, 900), "blue").save(self.source, format="JPEG")
        os.utime(self.source, ns=(old.st_atime_ns, old.st_mtime_ns + 1_000_000))
        second = await self.cover(size=128)
        self.assertNotEqual(second.headers["ETag"], first_etag)
        with Image.open(io.BytesIO(await second.read())) as image:
            red, _green, blue = image.convert("RGB").getpixel((64, 64))
            self.assertGreater(blue, red)

        transparent = Image.new("RGBA", (800, 400), (10, 20, 30, 0))
        transparent.paste((200, 30, 40, 180), (100, 50, 700, 350))
        transparent.save(self.source, format="PNG")
        response = await self.cover(size=256)
        self.assertEqual(response.headers["Content-Type"], "image/png")
        with Image.open(io.BytesIO(await response.read())) as image:
            self.assertEqual(image.size, (256, 128))
            self.assertEqual(image.mode, "RGBA")
            low, high = image.getchannel("A").getextrema()
            self.assertEqual(low, 0)
            self.assertGreater(high, 150)
            self.assertLess(high, 255)

        corrupt = b"\xff\xd8\xff\xe0not really a jpeg"
        self.source.write_bytes(corrupt)
        response = await self.cover(size=128)
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.read(), corrupt)

    async def test_concurrent_duplicate_requests_share_one_cache_file(self):
        noisy_image((1000, 1000), seed=11).save(self.source, format="JPEG", quality=92)
        thumbnailer = CoverThumbnailer(self.data)
        results = await asyncio.gather(
            *(thumbnailer.get(self.source, 300) for _ in range(12))
        )
        self.assertEqual(len({result.path for result in results}), 1)
        self.assertEqual(len(list((self.data / "cover-thumbnails").glob("*"))), 1)

    async def test_missing_pillow_falls_back_instead_of_crashing(self):
        # systemd starts app.py directly, skipping start.sh's pip install, so
        # an update adding Pillow must not take the whole server down: the
        # thumbnailer returns None and the caller serves the original cover.
        original = self.source.read_bytes()
        with unittest.mock.patch.object(cover_art, "PILLOW_AVAILABLE", False):
            thumbnailer = CoverThumbnailer(self.data)
            self.assertIsNone(await thumbnailer.get(self.source, 512))
        response = await self.cover()
        self.assertEqual(response.status, 200)
        self.assertTrue(await response.read())

    async def test_web_grid_and_detail_thumbnail_urls(self):
        Image.new("RGB", (900, 900), "purple").save(self.source, format="JPEG")
        response = await self.client.post(
            "/login", data={"username": "chen", "password": PW},
            allow_redirects=False,
        )
        self.assertEqual(response.status, 302)
        home = await (await self.client.get("/")).text()
        self.assertIn(f"/web/cover/{self.album['id']}?size=384", home)
        detail = await (await self.client.get(f"/album/{self.album['id']}")).text()
        self.assertIn(f"/web/cover/{self.album['id']}?size=640", detail)

        response = await self.client.get(
            f"/web/cover/{self.album['id']}", params={"size": "384"}
        )
        with Image.open(io.BytesIO(await response.read())) as image:
            self.assertEqual(image.size, (384, 384))


if __name__ == "__main__":
    unittest.main()
