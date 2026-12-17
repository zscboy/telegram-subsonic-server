from __future__ import annotations

import asyncio
from pathlib import Path

from .audio_metadata import TechMetadataService
from .db import Database
from .telegram_adapter import RateLimitError
from .util import now_iso


class SyncService:
    def __init__(self, db: Database, telegram, data_dir: str | Path):
        self.db = db
        self.telegram = telegram
        self.data_dir = Path(data_dir)
        self.covers_dir = self.data_dir / "covers"
        self.covers_dir.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self.tech_metadata = TechMetadataService(db, telegram)

    @property
    def running(self) -> bool:
        return self._lock.locked()

    def start_background(self, mode: str = "incremental") -> bool:
        if self.running or (self._task and not self._task.done()):
            return False
        async def _background():
            try:
                await self.run(mode)
            except Exception as exc:
                print(f"同步失败：{exc.__class__.__name__}: {exc}")
        self._task = asyncio.create_task(_background())
        return True

    async def run(self, mode: str = "incremental") -> dict:
        if mode not in ("incremental", "full"):
            raise ValueError("mode must be incremental or full")
        if self._lock.locked():
            return self.db.sync_state()
        async with self._lock:
            self.db.set_sync_state(
                status="running", mode=mode, message="正在列出私有专辑频道…",
                started_at=now_iso(), finished_at=None, channels_total=0,
                channels_done=0, tracks_seen=0, error="",
            )
            tracks_seen = 0
            try:
                channels = await self.telegram.list_own_channels()
                self.db.mark_channels_inaccessible({c.telegram_id for c in channels})
                self.db.set_sync_state(channels_total=len(channels))
                for index, remote in enumerate(channels, 1):
                    channel = self.db.upsert_channel(
                        remote.telegram_id, remote.title, remote.description
                    )
                    album = self.db.album_for_channel(channel["id"])
                    full = mode == "full" or not channel["last_message_id"]
                    min_id = 0 if full else int(channel["last_message_id"])
                    self.db.set_sync_state(
                        message=f"正在同步 {index}/{len(channels)}：{remote.title}"
                    )
                    seen_audio: set[int] = set()
                    max_message_id = int(channel["last_message_id"] or 0)
                    position = 0
                    cover_message_id = None

                    if not full:
                        # New tracks continue after the existing album.
                        existing = self.db.get_album(album["id"])
                        position = len(existing["tracks"]) if existing else 0

                    async for msg in self.telegram.iter_messages(remote.telegram_id, min_id=min_id):
                        max_message_id = max(max_message_id, msg.message_id)
                        if msg.kind == "audio":
                            position += 1
                            track = dict(msg.track)
                            track["position"] = position
                            self.db.upsert_track(channel["id"], album["id"], track)
                            seen_audio.add(msg.message_id)
                            tracks_seen += 1
                        elif msg.kind == "photo" and cover_message_id is None:
                            cover_message_id = msg.message_id

                    if full:
                        self.db.mark_missing_tracks(channel["id"], seen_audio)
                    if cover_message_id is not None:
                        await self._save_cover(remote.telegram_id, channel["id"], cover_message_id, full)
                    self.db.finish_channel_scan(channel["id"], max_message_id)
                    self.db.set_sync_state(channels_done=index, tracks_seen=tracks_seen)

                # Existing tracks are not in an incremental message scan,
                # so explicitly backfill pending FLAC headers here.  This
                # joins the same single background queue browsing uses,
                # commits per track, and never duplicates a queued read.
                # Browsing itself never waits; playback has its own stream
                # semaphore.  FloodWait pauses metadata only.
                def metadata_progress(stats):
                    self.db.set_sync_state(
                        message=(f"正在读取 FLAC 规格 {stats['done']}/{stats['total']}"
                                 "（每首只读文件头，可中断后继续）")
                    )

                metadata = await self.tech_metadata.backfill_all(metadata_progress)
                suffix = ""
                if metadata["total"]:
                    suffix = f"；FLAC 规格新读 {metadata['ok']} 首"
                    if metadata["rate_limited"]:
                        suffix += "，Telegram 限流后已暂停，下次同步继续"
                    elif metadata["failed"] or metadata["missing"] or metadata["pending"]:
                        suffix += "，少数未读到的下次同步再试"
                self.db.set_sync_state(
                    status="idle",
                    message=f"同步完成：{len(channels)} 个频道，本次看到 {tracks_seen} 首曲目{suffix}",
                    finished_at=now_iso(), tracks_seen=tracks_seen, error="",
                )
            except RateLimitError as exc:
                # Respect Telegram's wait. Do not retry in a loop.
                self.db.set_sync_state(
                    status="error", message=str(exc), finished_at=now_iso(),
                    tracks_seen=tracks_seen, error=str(exc),
                )
            except Exception as exc:  # keep the web UI informative, no secrets in message
                self.db.set_sync_state(
                    status="error", message="同步失败，请看终端日志后重试",
                    finished_at=now_iso(), tracks_seen=tracks_seen,
                    error=f"{exc.__class__.__name__}: {exc}"[:500],
                )
                raise
            return self.db.sync_state()

    async def _save_cover(self, telegram_id: int, channel_id: int, message_id: int, full: bool) -> None:
        album = self.db.album_for_channel(channel_id)
        if album and album.get("cover_path") and not full:
            return
        if album and album.get("cover_message_id") == message_id and album.get("cover_path"):
            if (self.data_dir / album["cover_path"]).exists():
                return
        data = await self.telegram.download_cover(telegram_id, message_id)
        if not data:
            return
        # Telegram photos are normally JPEG. Sniff the common cases instead
        # of trusting a remote file name.
        if data.startswith(b"\x89PNG"):
            ext, mime = "png", "image/png"
        elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            ext, mime = "webp", "image/webp"
        else:
            ext, mime = "jpg", "image/jpeg"
        rel = f"covers/channel-{channel_id}.{ext}"
        target = self.data_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_bytes(bytes(data))
        tmp.replace(target)
        self.db.set_cover(channel_id, rel, mime, message_id)
