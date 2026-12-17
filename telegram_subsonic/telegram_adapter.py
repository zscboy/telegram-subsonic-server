from __future__ import annotations

import asyncio
import inspect
import mimetypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator

AUDIO_EXTENSIONS = (".flac", ".mp3", ".m4a", ".ogg", ".opus", ".wav", ".aac", ".aif", ".aiff")


class RateLimitError(Exception):
    def __init__(self, seconds: int):
        super().__init__(f"Telegram 限流，请等 {seconds} 秒后再试")
        self.seconds = int(seconds)


@dataclass
class ChannelData:
    telegram_id: int
    title: str
    description: str = ""


@dataclass
class MessageData:
    message_id: int
    kind: str  # "audio", "photo", or "other"
    track: dict = field(default_factory=dict)


@dataclass
class DocumentData:
    handle: Any
    size: int
    mime_type: str = "application/octet-stream"


def _wrap_rate_limit(exc: Exception) -> Exception:
    if exc.__class__.__name__ == "FloodWaitError":
        return RateLimitError(getattr(exc, "seconds", 60))
    return exc


async def _close_iterator(iterator: Any) -> None:
    """Close an async iterator whatever shape its library gave it.

    Telethon's real ``_DirectDownloadIter`` has no ``aclose()`` at all;
    it has an async ``close()``. ``contextlib.aclosing()`` therefore
    raised AttributeError on the real machine (simulated async
    generators have aclose, so tests missed it). Accept aclose or
    close, sync or returning an awaitable. Cleanup failures are
    swallowed so they never mask the real iteration error, a client
    disconnect, or a cancellation.
    """
    closer = getattr(iterator, "aclose", None) or getattr(iterator, "close", None)
    if closer is None:
        return
    try:
        result = closer()
        if inspect.isawaitable(result):
            await result
    except Exception:
        pass


def parse_message(msg: Any) -> MessageData:
    """Extract only metadata already present on a Telegram message.

    This never downloads audio and never invents codec/bit-depth/sample-rate.
    """
    message_id = int(getattr(msg, "id"))
    doc = getattr(msg, "document", None)
    if doc is not None:
        mime = getattr(doc, "mime_type", "") or ""
        name = title = performer = ""
        duration = 0
        for attr in getattr(doc, "attributes", []) or []:
            cls = attr.__class__.__name__
            if cls == "DocumentAttributeFilename":
                name = getattr(attr, "file_name", "") or ""
            elif cls == "DocumentAttributeAudio":
                title = getattr(attr, "title", "") or ""
                performer = getattr(attr, "performer", "") or ""
                duration = int(getattr(attr, "duration", 0) or 0)
        if mime.startswith("audio/") or name.lower().endswith(AUDIO_EXTENSIONS):
            if not mime.startswith("audio/"):
                mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
            return MessageData(
                message_id,
                "audio",
                {
                    "telegram_message_id": message_id,
                    "telegram_document_id": getattr(doc, "id", None),
                    "title": title or Path(name).stem or name,
                    "artist": performer,
                    "file_name": name,
                    "mime_type": mime,
                    "size_bytes": int(getattr(doc, "size", 0) or 0),
                    "duration_seconds": duration,
                },
            )
    if getattr(msg, "photo", None) is not None:
        return MessageData(message_id, "photo")
    return MessageData(message_id, "other")


class TelethonAdapter:
    """Real Telegram connection. Telethon is imported lazily for tests."""

    def __init__(self, api_id: int, api_hash: str, session_path: str | Path, proxy: dict | None = None):
        from telethon import TelegramClient

        session_path = Path(session_path)
        session_path.parent.mkdir(parents=True, exist_ok=True)
        self.client = TelegramClient(str(session_path), api_id, api_hash, proxy=proxy)
        self._entities: dict[int, Any] = {}
        self._entities_lock = asyncio.Lock()
        self._entities_loaded = False

    async def start(self) -> None:
        # First run: Telethon asks for phone / code / 2FA in this terminal.
        await self.client.start()

    async def close(self) -> None:
        await self.client.disconnect()

    async def list_own_channels(self) -> list[ChannelData]:
        from telethon.tl.types import Channel

        found: dict[int, Any] = {}
        try:
            async for dialog in self.client.iter_dialogs():
                ent = dialog.entity
                # Personal library only: broadcast channels Chen created and
                # which have no public username.
                if (
                    isinstance(ent, Channel)
                    and getattr(ent, "broadcast", False)
                    and getattr(ent, "creator", False)
                    and not getattr(ent, "username", None)
                ):
                    found[int(ent.id)] = ent
        except Exception as exc:
            raise _wrap_rate_limit(exc) from exc
        self._entities = found
        self._entities_loaded = True
        return [
            ChannelData(int(ent.id), getattr(ent, "title", "") or "", getattr(ent, "about", "") or "")
            for ent in found.values()
        ]

    async def _entity(self, telegram_channel_id: int):
        if telegram_channel_id in self._entities:
            return self._entities[telegram_channel_id]
        # Fast path first: Telethon's session already caches entities seen
        # during sync, so a known channel usually resolves directly.
        # This matters because the background warm-up holds the entities
        # lock for a full dialog scan; without this, the first play after
        # a restart queued behind that scan for as long as it took.
        try:
            from telethon.tl.types import PeerChannel

            ent = await self.client.get_entity(PeerChannel(int(telegram_channel_id)))
        except Exception:
            ent = None
        if (
            ent is not None
            and int(getattr(ent, "id", 0) or 0) == int(telegram_channel_id)
            and getattr(ent, "broadcast", False)
            and getattr(ent, "creator", False)
            and not getattr(ent, "username", None)
        ):
            self._entities[int(telegram_channel_id)] = ent
            return ent
        # Fallback: one shared dialog scan. Without this lock, every
        # concurrent foobar2000 probe started its own full scan and they
        # all timed out together.
        async with self._entities_lock:
            if telegram_channel_id not in self._entities and not self._entities_loaded:
                await self.list_own_channels()
        return self._entities.get(telegram_channel_id)

    async def warm_up(self) -> None:
        """Load channel entities at startup so the first play is not slow."""
        async with self._entities_lock:
            if not self._entities_loaded:
                await self.list_own_channels()

    async def iter_messages(
        self, telegram_channel_id: int, min_id: int = 0
    ) -> AsyncIterator[MessageData]:
        ent = await self._entity(telegram_channel_id)
        if ent is None:
            return
        try:
            async for msg in self.client.iter_messages(ent, reverse=True, min_id=int(min_id or 0)):
                yield parse_message(msg)
        except Exception as exc:
            raise _wrap_rate_limit(exc) from exc

    async def _message(self, telegram_channel_id: int, message_id: int):
        ent = await self._entity(telegram_channel_id)
        if ent is None:
            return None
        try:
            return await self.client.get_messages(ent, ids=int(message_id))
        except Exception as exc:
            raise _wrap_rate_limit(exc) from exc

    async def download_cover(self, telegram_channel_id: int, message_id: int) -> bytes | None:
        msg = await self._message(telegram_channel_id, message_id)
        if msg is None or getattr(msg, "photo", None) is None:
            return None
        try:
            data = await self.client.download_media(msg.photo, file=bytes)
        except Exception as exc:
            raise _wrap_rate_limit(exc) from exc
        return data if isinstance(data, (bytes, bytearray)) and data else None

    async def get_document(self, telegram_channel_id: int, message_id: int) -> DocumentData | None:
        msg = await self._message(telegram_channel_id, message_id)
        doc = getattr(msg, "document", None) if msg is not None else None
        if doc is None:
            return None
        return DocumentData(doc, int(getattr(doc, "size", 0) or 0), getattr(doc, "mime_type", "") or "")

    async def iter_download(self, document: DocumentData, offset: int, request_size: int):
        # Not aclosing(): Telethon's _DirectDownloadIter has only an
        # async close(), no aclose(). The finally covers normal end,
        # early break / client disconnect (GeneratorExit at the yield)
        # and cancellation; real Telegram errors still propagate.
        chunks = self.client.iter_download(
            document.handle, offset=int(offset), request_size=int(request_size)
        )
        try:
            async for chunk in chunks:
                yield chunk
        except Exception as exc:
            raise _wrap_rate_limit(exc) from exc
        finally:
            await _close_iterator(chunks)
