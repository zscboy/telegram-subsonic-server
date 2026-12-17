"""Real technical audio metadata from bounded file prefixes.

Only FLAC is parsed for now.  RFC 9639 requires STREAMINFO to be the first
metadata block; it contains a 20-bit sample rate, 3-bit (channels - 1), and
5-bit (bits per sample - 1).  Unknown/malformed formats return no values:
this server never guesses a sample rate from bitrate or a file name.
"""
from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from contextlib import aclosing

from .telegram_adapter import RateLimitError

PREFIX_BYTES = 4096
_FLAC_MIMES = {"audio/flac", "audio/x-flac"}


def is_flac(track: dict) -> bool:
    mime = str(track.get("mime_type") or "").split(";")[0].strip().lower()
    name = str(track.get("file_name") or "").lower()
    return mime in _FLAC_MIMES or name.endswith(".flac")


def _id3v2_end(data: bytes) -> int | None:
    """End offset of an unofficial ID3v2 tag before fLaC, if well formed."""
    if len(data) < 10 or data[:3] != b"ID3":
        return None
    size_bytes = data[6:10]
    if any(b & 0x80 for b in size_bytes):
        return None
    size = 0
    for b in size_bytes:
        size = (size << 7) | b
    # ID3v2.4 footer flag adds another 10 bytes.
    return 10 + size + (10 if data[5] & 0x10 else 0)


def parse_flac_streaminfo(data: bytes) -> dict | None:
    """Parse FLAC STREAMINFO from bytes starting at (or containing) fLaC."""
    data = bytes(data or b"")
    start = 0
    if data[:3] == b"ID3":
        end = _id3v2_end(data)
        if end is None or end > len(data):
            return None
        start = end
    data = data[start:]
    # fLaC(4) + block header(4) + STREAMINFO(34).  The packed fields end
    # at byte 26, but require the complete mandatory block so a truncated
    # prefix is never treated as verified metadata.
    if len(data) < 42 or data[:4] != b"fLaC":
        return None
    if data[4] & 0x7F != 0:  # first block must be STREAMINFO (type 0)
        return None
    if int.from_bytes(data[5:8], "big") != 34:
        return None
    packed = int.from_bytes(data[18:26], "big")
    sampling_rate = packed >> 44
    channel_count = ((packed >> 41) & 0x7) + 1
    bit_depth = ((packed >> 36) & 0x1F) + 1
    if not (1 <= sampling_rate <= 1_048_575):
        return None
    if not (1 <= channel_count <= 8 and 4 <= bit_depth <= 32):
        return None
    return {
        "sampling_rate": int(sampling_rate),
        "bit_depth": int(bit_depth),
        "channel_count": int(channel_count),
    }


def format_tech_metadata(track: dict) -> str:
    """Human web display, e.g. 24-bit/96 kHz or 16-bit/44.1 kHz."""
    try:
        rate = int(track.get("sampling_rate") or 0)
        depth = int(track.get("bit_depth") or 0)
    except (TypeError, ValueError):
        return ""
    if rate <= 0:
        return ""
    khz = f"{rate / 1000:.3f}".rstrip("0").rstrip(".")
    return f"{depth}-bit/{khz} kHz" if depth > 0 else f"{khz} kHz"


class TechMetadataService:
    """One deduplicated, sequential FLAC-header queue.

    Browsing must never wait for Telegram: a client loading 137 albums
    would otherwise turn into up to 2031 serial header reads before the
    library appeared.  Browse handlers therefore only enqueue pending
    track ids and answer from SQLite.  Explicit sync/rescan joins the
    same jobs instead of starting a second fetcher, so a track is never
    queued or fetched twice at once.

    There is at most one worker task and one Telegram metadata read at a
    time.  Playback keeps its own stream semaphore; the worker also
    yields between tracks.  Every completed row is committed immediately.
    FloodWait stops the worker, drops the pending queue (the rows stay
    pending in SQLite) and suppresses new metadata work until Telegram's
    wait has elapsed, rather than hammering it on every browse request.
    """

    def __init__(self, db, telegram):
        self.db = db
        self.telegram = telegram
        self._pending: deque[int] = deque()
        self._jobs: dict[int, asyncio.Future[str]] = {}
        self._worker: asyncio.Task | None = None
        self._paused_until = 0.0
        self._closing = False

    def _rate_limit_remaining(self) -> float:
        return max(0.0, self._paused_until - time.monotonic())

    def _start_worker(self) -> None:
        if self._closing or not self._pending:
            return
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._worker_loop())

    def _enqueue(self, track_id: int) -> asyncio.Future[str] | None:
        track_id = int(track_id)
        existing = self._jobs.get(track_id)
        if existing is not None:
            return existing
        if self._closing or self._rate_limit_remaining() > 0:
            return None
        future = asyncio.get_running_loop().create_future()
        self._jobs[track_id] = future
        self._pending.append(track_id)
        self._start_worker()
        return future

    def schedule_tracks(self, tracks: list[dict]) -> int:
        """Enqueue pending tracks without waiting; return newly queued count."""
        queued = 0
        for track in tracks:
            if track.get("tech_metadata_status"):
                continue
            track_id = int(track["id"])
            already_queued = track_id in self._jobs
            if self._enqueue(track_id) is not None and not already_queued:
                queued += 1
        return queued

    def schedule_album(self, album_id: int) -> int:
        return self.schedule_tracks(
            self.db.tracks_needing_tech_metadata(album_id=int(album_id))
        )

    def schedule_track_ids(self, track_ids: list[int]) -> int:
        return self.schedule_tracks(
            self.db.tracks_needing_tech_metadata(track_ids=track_ids)
        )

    async def _read_bounded(self, document, offset: int, limit: int = PREFIX_BYTES) -> bytes:
        out = bytearray()
        async with aclosing(
            self.telegram.iter_download(document, offset=int(offset), request_size=PREFIX_BYTES)
        ) as chunks:
            async for chunk in chunks:
                out.extend(bytes(chunk)[: limit - len(out)])
                if len(out) >= limit:
                    break
        return bytes(out)

    async def _fetch_one(self, track_id: int) -> str:
        # Read the row again in the worker: the file may have changed, been
        # cached, or disappeared while this id waited in the queue.
        track = self.db.get_track(int(track_id))
        if not track:
            return "missing"
        if track.get("tech_metadata_status"):
            return str(track["tech_metadata_status"])
        if not is_flac(track):
            self.db.set_tech_metadata_status(track_id, "unsupported")
            return "unsupported"
        document = await self.telegram.get_document(
            int(track["telegram_channel_id"]), int(track["telegram_message_id"])
        )
        if document is None or int(document.size or 0) <= 0:
            return "missing"  # leave pending; a later browse/sync can retry
        prefix = await self._read_bounded(document, 0)
        metadata = parse_flac_streaminfo(prefix)
        if metadata is None and prefix[:3] == b"ID3":
            end = _id3v2_end(prefix)
            if end is not None and end > len(prefix) and end < int(document.size):
                # Unofficial large ID3 cover before fLaC: one more
                # 4 KiB-aligned bounded read, never the whole file.
                aligned = (end // PREFIX_BYTES) * PREFIX_BYTES
                block = await self._read_bounded(document, aligned)
                metadata = parse_flac_streaminfo(block[end - aligned:])
        if metadata is None:
            # A short network read of a larger file is transient, not
            # proof that the FLAC is malformed.
            if len(prefix) < min(PREFIX_BYTES, int(document.size)):
                return "pending"
            self.db.set_tech_metadata_status(track_id, "invalid")
            return "invalid"
        self.db.set_tech_metadata(track_id, **metadata)
        return "ok"

    def _finish(self, track_id: int, result: str) -> None:
        future = self._jobs.pop(int(track_id), None)
        if future is not None and not future.done():
            future.set_result(result)

    async def _worker_loop(self) -> None:
        try:
            while self._pending and not self._closing:
                track_id = self._pending.popleft()
                if track_id not in self._jobs:
                    continue
                try:
                    result = await self._fetch_one(track_id)
                except RateLimitError as exc:
                    self._paused_until = time.monotonic() + max(0, int(exc.seconds))
                    self._finish(track_id, "rate_limited")
                    while self._pending:
                        self._finish(self._pending.popleft(), "rate_limited")
                    print(f"[metadata] Telegram 限流，FLAC 规格后台补全暂停 "
                          f"{max(0, int(exc.seconds))} 秒", flush=True)
                    break
                except Exception as exc:  # one bad track must not stop the queue
                    print(f"[metadata] track={track_id} failed: "
                          f"{exc.__class__.__name__}: {exc}", flush=True)
                    result = "failed"
                self._finish(track_id, result)
                # Give playback and browse handlers a turn between headers.
                await asyncio.sleep(0)
        finally:
            if self._worker is asyncio.current_task():
                self._worker = None

    async def close(self) -> None:
        """Stop the worker cleanly; unfinished rows remain pending in SQLite."""
        self._closing = True
        self._pending.clear()
        worker = self._worker
        if worker is not None and not worker.done():
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        for track_id in list(self._jobs):
            self._finish(track_id, "pending")

    async def ensure_track(self, track: dict) -> str:
        track_id = int(track["id"])
        fresh = self.db.get_track(track_id)
        if not fresh:
            return "missing"
        if fresh.get("tech_metadata_status"):
            return str(fresh["tech_metadata_status"])
        future = self._enqueue(track_id)
        if future is None:
            return "rate_limited" if self._rate_limit_remaining() > 0 else "pending"
        # Shield the shared job: cancelling an explicit sync caller must
        # not cancel background work other callers may be joined to.
        return await asyncio.shield(future)

    async def ensure_tracks(self, tracks: list[dict], *, swallow_errors: bool = True) -> dict:
        stats = {"ok": 0, "unsupported": 0, "invalid": 0, "pending": 0,
                 "missing": 0, "failed": 0, "rate_limited": 0}
        for track in tracks:
            result = await self.ensure_track(track)
            stats[result if result in stats else "pending"] += 1
            if result == "rate_limited":
                if not swallow_errors:
                    raise RateLimitError(max(1, math.ceil(self._rate_limit_remaining())))
                break  # respect FloodWait; do not hammer the rest
            if result == "failed" and not swallow_errors:
                raise RuntimeError(f"FLAC metadata failed for track {track.get('id')}")
        return stats

    async def ensure_album(self, album_id: int) -> dict:
        return await self.ensure_tracks(self.db.tracks_needing_tech_metadata(album_id=album_id))

    async def ensure_track_ids(self, track_ids: list[int]) -> dict:
        return await self.ensure_tracks(
            self.db.tracks_needing_tech_metadata(track_ids=track_ids)
        )

    async def backfill_all(self, progress=None) -> dict:
        tracks = self.db.tracks_needing_tech_metadata()
        stats = {"total": len(tracks), "done": 0, "ok": 0, "unsupported": 0,
                 "invalid": 0, "pending": 0, "missing": 0, "failed": 0,
                 "rate_limited": 0}
        for track in tracks:
            # Join the single background queue one track at a time.  Work
            # already queued by browsing is shared, never duplicated; if
            # it finished meanwhile, ensure_track sees the cached DB row.
            one = await self.ensure_tracks([track])
            for key, value in one.items():
                stats[key] += value
            stats["done"] += 1
            if progress and (stats["done"] % 25 == 0 or stats["done"] == stats["total"]):
                progress(stats)
            if one["rate_limited"]:
                break
        return stats
