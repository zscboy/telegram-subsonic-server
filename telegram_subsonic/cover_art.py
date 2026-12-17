from __future__ import annotations

import asyncio
import hashlib
import os
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path

try:
    from PIL import Image, ImageOps, UnidentifiedImageError

    PILLOW_AVAILABLE = True
except ImportError:  # Pillow only makes thumbnails; never let it kill the server.
    Image = ImageOps = None  # type: ignore[assignment]
    UnidentifiedImageError = OSError  # type: ignore[assignment,misc]
    PILLOW_AVAILABLE = False

DEFAULT_COVER_SIZE = 512
MIN_COVER_SIZE = 16
MAX_COVER_SIZE = 1200
_CACHE_VERSION = "v1-q82"
# Album covers are not posters.  This still allows roughly a 6000x6000
# source while refusing decompression bombs that could exhaust a small VPS.
_MAX_SOURCE_PIXELS = 40_000_000


def cover_size(value, default: int = DEFAULT_COVER_SIZE) -> int:
    """Return a sane Subsonic cover size.

    OpenSubsonic only says that ``size`` scales the image.  Invalid or
    missing values use 512 px here: about twice the Panels UI grid tile in
    Chen's screenshot and enough for its normal now-playing cover, without
    making foobar2000 decode a multi-megapixel original for every album.
    Explicit requests are clamped rather than rejected, so an unusual
    client still gets a usable cover.
    """
    try:
        size = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    if size <= 0:
        return default
    return max(MIN_COVER_SIZE, min(MAX_COVER_SIZE, size))


@dataclass(frozen=True)
class CoverFile:
    path: Path
    mime: str
    etag: str
    mtime: float


class CoverThumbnailer:
    """Disk-cached, bounded-concurrency cover thumbnails.

    The cache key contains the source path relative to data/, its byte size
    and nanosecond mtime, plus the requested size and encoder version.  A
    replaced source therefore gets a different cache file.  Generation is
    done in worker threads, at most two at a time, and simultaneous requests
    for the same key share one task.
    """

    def __init__(self, data_dir: str | Path, max_workers: int = 2):
        self.data_dir = Path(data_dir)
        self.cache_dir = self.data_dir / "cover-thumbnails"
        self._semaphore = asyncio.Semaphore(max(1, max_workers))
        self._inflight: dict[str, asyncio.Task[CoverFile | None]] = {}
        self._inflight_lock = asyncio.Lock()
        if not PILLOW_AVAILABLE:
            # systemd starts app.py directly and skips start.sh's pip install,
            # so an update that adds a dependency can land here.  Serve the
            # original covers (and any thumbnails already cached) instead of
            # refusing to start; one line in the journal says how to fix it.
            print(
                "[cover] 没装 Pillow，封面先按原图发送（可能较慢）。"
                "在服务器运行 .venv/bin/python -m pip install -r requirements.txt 后重启即可恢复缩略图。",
                flush=True,
            )
            return
        # Pillow's limit is process-global.  Set it once, before any worker
        # opens an image, rather than mutating it concurrently per request.
        if Image.MAX_IMAGE_PIXELS is None or Image.MAX_IMAGE_PIXELS > _MAX_SOURCE_PIXELS:
            Image.MAX_IMAGE_PIXELS = _MAX_SOURCE_PIXELS

    def _key(self, source: Path, size: int, stat: os.stat_result) -> str:
        try:
            identity = str(source.resolve().relative_to(self.data_dir.resolve()))
        except ValueError:
            identity = str(source.resolve())
        raw = "\0".join(
            (_CACHE_VERSION, identity, str(stat.st_size), str(stat.st_mtime_ns), str(size))
        )
        return hashlib.sha256(raw.encode()).hexdigest()

    @staticmethod
    def _result(path: Path, key: str) -> CoverFile:
        stat = path.stat()
        mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
        return CoverFile(path=path, mime=mime, etag=f'"{key}"', mtime=stat.st_mtime)

    def _cached(self, key: str) -> CoverFile | None:
        for suffix in (".jpg", ".png"):
            path = self.cache_dir / f"{key}{suffix}"
            try:
                if path.is_file() and path.stat().st_size > 0:
                    return self._result(path, key)
            except OSError:
                continue
        return None

    def _generate(self, source: Path, size: int, key: str) -> CoverFile | None:
        if not PILLOW_AVAILABLE:
            return None  # caller falls back to the original cover bytes
        cached = self._cached(key)
        if cached is not None:
            return cached
        try:
            with Image.open(source) as opened:
                # Animated WebP/GIF: album grids need the first frame, not a
                # large animation.  load() also turns truncated/corrupt
                # files into an exception here, where the caller can fall
                # back to the original bytes.
                opened.seek(0)
                image = ImageOps.exif_transpose(opened)
                image.load()

                has_alpha = image.mode in ("RGBA", "LA") or (
                    image.mode == "P" and "transparency" in image.info
                )
                if has_alpha:
                    image = image.convert("RGBA")
                    # A fully opaque PNG photo is much smaller as JPEG.
                    if image.getchannel("A").getextrema()[0] == 255:
                        has_alpha = False
                        image = image.convert("RGB")
                elif image.mode != "RGB":
                    # Covers CMYK, grayscale, palette and 16-bit sources.
                    image = image.convert("RGB")

                # thumbnail() preserves aspect ratio and never upscales.
                image.thumbnail((size, size), Image.Resampling.LANCZOS)

                self.cache_dir.mkdir(parents=True, exist_ok=True)
                suffix = ".png" if has_alpha else ".jpg"
                target = self.cache_dir / f"{key}{suffix}"
                temporary = self.cache_dir / (
                    f".{key}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp"
                )
                try:
                    if has_alpha:
                        image.save(temporary, format="PNG", optimize=True)
                    else:
                        image.save(
                            temporary,
                            format="JPEG",
                            quality=82,
                            optimize=True,
                            progressive=True,
                        )
                    os.replace(temporary, target)
                finally:
                    try:
                        temporary.unlink()
                    except FileNotFoundError:
                        pass
                return self._result(target, key)
        except (
            OSError,
            ValueError,
            SyntaxError,
            UnidentifiedImageError,
            Image.DecompressionBombError,
        ):
            return None

    async def get(self, source: Path, size: int) -> CoverFile | None:
        try:
            stat = source.stat()
        except OSError:
            return None
        key = self._key(source, size, stat)
        cached = self._cached(key)
        if cached is not None:
            return cached

        async with self._inflight_lock:
            task = self._inflight.get(key)
            if task is None:
                async def generate() -> CoverFile | None:
                    try:
                        async with self._semaphore:
                            return await asyncio.to_thread(
                                self._generate, source, size, key
                            )
                    finally:
                        async with self._inflight_lock:
                            if self._inflight.get(key) is asyncio.current_task():
                                self._inflight.pop(key, None)

                task = asyncio.create_task(generate())
                self._inflight[key] = task
        return await asyncio.shield(task)


def original_cover(source: Path, mime: str) -> CoverFile:
    """Describe an unprocessable original for conditional HTTP serving."""
    stat = source.stat()
    raw = f"original\0{source.resolve()}\0{stat.st_size}\0{stat.st_mtime_ns}"
    key = hashlib.sha256(raw.encode()).hexdigest()
    return CoverFile(path=source, mime=mime or "image/jpeg",
                     etag=f'"{key}"', mtime=stat.st_mtime)
