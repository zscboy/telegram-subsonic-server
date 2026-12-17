from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from .util import like_pattern, now_iso

SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS channels (
    id INTEGER PRIMARY KEY,
    telegram_channel_id INTEGER NOT NULL UNIQUE,
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    last_message_id INTEGER NOT NULL DEFAULT 0,
    last_scanned_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS albums (
    id INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL UNIQUE REFERENCES channels(id) ON DELETE CASCADE,
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    cover_path TEXT,
    cover_mime TEXT,
    cover_message_id INTEGER,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tracks (
    id INTEGER PRIMARY KEY,
    album_id INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
    channel_id INTEGER NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    telegram_message_id INTEGER NOT NULL,
    telegram_document_id INTEGER,
    title TEXT NOT NULL DEFAULT '',
    artist TEXT NOT NULL DEFAULT '',
    file_name TEXT NOT NULL DEFAULT '',
    mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    duration_seconds INTEGER NOT NULL DEFAULT 0,
    position INTEGER NOT NULL DEFAULT 0,
    sampling_rate INTEGER,
    bit_depth INTEGER,
    channel_count INTEGER,
    tech_metadata_status TEXT NOT NULL DEFAULT '',
    tech_metadata_checked_at TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    last_seen_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(channel_id, telegram_message_id)
);
CREATE INDEX IF NOT EXISTS idx_tracks_album ON tracks(album_id, status, position);
CREATE INDEX IF NOT EXISTS idx_tracks_title ON tracks(title);
CREATE TABLE IF NOT EXISTS item_state (
    item_id TEXT PRIMARY KEY,
    starred INTEGER NOT NULL DEFAULT 0,
    rating INTEGER NOT NULL DEFAULT 0,
    play_count INTEGER NOT NULL DEFAULT 0,
    played_at TEXT
);
CREATE TABLE IF NOT EXISTS sync_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    status TEXT NOT NULL DEFAULT 'idle',
    mode TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL DEFAULT '',
    started_at TEXT,
    finished_at TEXT,
    channels_total INTEGER NOT NULL DEFAULT 0,
    channels_done INTEGER NOT NULL DEFAULT 0,
    tracks_seen INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT ''
);
"""


class Database:
    """Small synchronous SQLite layer.

    Queries are tiny (one user, metadata only), so keeping this synchronous
    and serialising access with one lock is simpler and safer than adding an
    async database dependency. Audio bytes never pass through here.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.migrate()

    def migrate(self) -> None:
        with self._lock, self.conn:
            self.conn.executescript(_SCHEMA)
            # Backward-compatible v2 migration: old databases keep every
            # album/track/session-related row; new columns start pending.
            columns = {r[1] for r in self.conn.execute("PRAGMA table_info(tracks)")}
            for name, definition in {
                "sampling_rate": "INTEGER",
                "bit_depth": "INTEGER",
                "channel_count": "INTEGER",
                "tech_metadata_status": "TEXT NOT NULL DEFAULT ''",
                "tech_metadata_checked_at": "TEXT",
            }.items():
                if name not in columns:
                    self.conn.execute(f"ALTER TABLE tracks ADD COLUMN {name} {definition}")
            row = self.conn.execute("SELECT version FROM schema_version").fetchone()
            if row is None:
                self.conn.execute(
                    "INSERT INTO schema_version(version) VALUES (?)", (SCHEMA_VERSION,)
                )
            elif int(row[0] or 0) < SCHEMA_VERSION:
                self.conn.execute("UPDATE schema_version SET version=?", (SCHEMA_VERSION,))
            self.conn.execute("INSERT OR IGNORE INTO sync_state(id) VALUES (1)")
            # A process killed mid-sync must not leave the UI stuck on "running".
            self.conn.execute(
                "UPDATE sync_state SET status='idle', message='上次同步被中断，可重新同步' "
                "WHERE id=1 AND status='running'"
            )

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    # -- channels / albums -------------------------------------------------
    def upsert_channel(self, telegram_id: int, title: str, description: str = "") -> dict:
        ts = now_iso()
        with self._lock, self.conn:
            self.conn.execute(
                """
                INSERT INTO channels(telegram_channel_id,title,description,status,created_at,updated_at)
                VALUES (?,?,?,'active',?,?)
                ON CONFLICT(telegram_channel_id) DO UPDATE SET
                    title=excluded.title, description=excluded.description,
                    status='active', updated_at=excluded.updated_at
                """,
                (telegram_id, title, description, ts, ts),
            )
            ch = self._one(
                "SELECT * FROM channels WHERE telegram_channel_id=?", (telegram_id,)
            )
            self.conn.execute(
                """
                INSERT INTO albums(channel_id,title,description,status,created_at,updated_at)
                VALUES (?,?,?,'active',?,?)
                ON CONFLICT(channel_id) DO UPDATE SET
                    title=excluded.title, description=excluded.description,
                    status='active', updated_at=excluded.updated_at
                """,
                (ch["id"], title, description, ts, ts),
            )
        return self.get_channel(ch["id"])

    def get_channel(self, channel_id: int) -> dict | None:
        with self._lock:
            return self._one("SELECT * FROM channels WHERE id=?", (channel_id,))

    def mark_channels_inaccessible(self, seen_telegram_ids: set[int]) -> None:
        ts = now_iso()
        with self._lock, self.conn:
            rows = self.conn.execute(
                "SELECT id, telegram_channel_id FROM channels WHERE status='active'"
            ).fetchall()
            for row in rows:
                if row["telegram_channel_id"] not in seen_telegram_ids:
                    self.conn.execute(
                        "UPDATE channels SET status='inaccessible', updated_at=? WHERE id=?",
                        (ts, row["id"]),
                    )
                    self.conn.execute(
                        "UPDATE albums SET status='inaccessible', updated_at=? WHERE channel_id=?",
                        (ts, row["id"]),
                    )

    def finish_channel_scan(self, channel_id: int, last_message_id: int) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "UPDATE channels SET last_message_id=MAX(last_message_id,?), "
                "last_scanned_at=?, updated_at=? WHERE id=?",
                (last_message_id, now_iso(), now_iso(), channel_id),
            )

    def set_cover(self, channel_id: int, rel_path: str, mime: str, message_id: int) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "UPDATE albums SET cover_path=?, cover_mime=?, cover_message_id=?, updated_at=? "
                "WHERE channel_id=?",
                (rel_path, mime, message_id, now_iso(), channel_id),
            )

    def album_for_channel(self, channel_id: int) -> dict | None:
        with self._lock:
            return self._one("SELECT * FROM albums WHERE channel_id=?", (channel_id,))

    # -- tracks ------------------------------------------------------------
    def upsert_track(self, channel_id: int, album_id: int, track: dict) -> None:
        ts = now_iso()
        values = (
            album_id,
            channel_id,
            int(track["telegram_message_id"]),
            track.get("telegram_document_id"),
            track.get("title") or track.get("file_name") or "",
            track.get("artist") or "",
            track.get("file_name") or "",
            track.get("mime_type") or "application/octet-stream",
            int(track.get("size_bytes") or 0),
            int(track.get("duration_seconds") or 0),
            int(track.get("position") or 0),
            ts,
            ts,
            ts,
        )
        with self._lock, self.conn:
            existing = self._one(
                "SELECT telegram_document_id,file_name,mime_type,size_bytes FROM tracks "
                "WHERE channel_id=? AND telegram_message_id=?",
                (channel_id, int(track["telegram_message_id"])),
            )
            self.conn.execute(
                """
                INSERT INTO tracks(album_id,channel_id,telegram_message_id,telegram_document_id,
                    title,artist,file_name,mime_type,size_bytes,duration_seconds,position,
                    status,last_seen_at,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,'active',?,?,?)
                ON CONFLICT(channel_id,telegram_message_id) DO UPDATE SET
                    album_id=excluded.album_id,
                    telegram_document_id=excluded.telegram_document_id,
                    title=excluded.title, artist=excluded.artist,
                    file_name=excluded.file_name, mime_type=excluded.mime_type,
                    size_bytes=excluded.size_bytes,
                    duration_seconds=excluded.duration_seconds,
                    position=excluded.position, status='active',
                    last_seen_at=excluded.last_seen_at, updated_at=excluded.updated_at
                """,
                values,
            )
            if existing and (
                existing.get("telegram_document_id") != track.get("telegram_document_id")
                or int(existing.get("size_bytes") or 0) != int(track.get("size_bytes") or 0)
                or (existing.get("file_name") or "") != (track.get("file_name") or "")
                or (existing.get("mime_type") or "") != (track.get("mime_type") or "application/octet-stream")
            ):
                # Same Telegram message, different file: cached FLAC specs
                # no longer describe it.  Unchanged full scans preserve them.
                self.conn.execute(
                    "UPDATE tracks SET sampling_rate=NULL,bit_depth=NULL,channel_count=NULL,"
                    "tech_metadata_status='',tech_metadata_checked_at=NULL "
                    "WHERE channel_id=? AND telegram_message_id=?",
                    (channel_id, int(track["telegram_message_id"])),
                )

    def tracks_needing_tech_metadata(self, album_id: int | None = None,
                                     track_ids: list[int] | None = None) -> list[dict]:
        sql = (
            "SELECT t.*, c.telegram_channel_id FROM tracks t "
            "JOIN channels c ON c.id=t.channel_id JOIN albums a ON a.id=t.album_id "
            "WHERE t.status='active' AND a.status='active' "
            "AND COALESCE(t.tech_metadata_status,'')=''"
        )
        params: list = []
        if album_id is not None:
            sql += " AND t.album_id=?"; params.append(int(album_id))
        if track_ids is not None:
            ids = [int(x) for x in track_ids]
            if not ids:
                return []
            sql += " AND t.id IN (" + ",".join("?" for _ in ids) + ")"; params.extend(ids)
        sql += " ORDER BY t.album_id,t.position,t.telegram_message_id"
        with self._lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def set_tech_metadata(self, track_id: int, *, sampling_rate: int,
                          bit_depth: int, channel_count: int) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "UPDATE tracks SET sampling_rate=?,bit_depth=?,channel_count=?,"
                "tech_metadata_status='ok',tech_metadata_checked_at=? WHERE id=?",
                (int(sampling_rate), int(bit_depth), int(channel_count), now_iso(), int(track_id)),
            )

    def set_tech_metadata_status(self, track_id: int, status: str) -> None:
        if status not in {"unsupported", "invalid"}:
            raise ValueError("unknown tech metadata status")
        with self._lock, self.conn:
            self.conn.execute(
                "UPDATE tracks SET sampling_rate=NULL,bit_depth=NULL,channel_count=NULL,"
                "tech_metadata_status=?,tech_metadata_checked_at=? WHERE id=?",
                (status, now_iso(), int(track_id)),
            )

    def mark_missing_tracks(self, channel_id: int, seen_message_ids: set[int]) -> int:
        """Soft-delete tracks absent from a complete channel scan."""
        changed = 0
        with self._lock, self.conn:
            rows = self.conn.execute(
                "SELECT id, telegram_message_id FROM tracks WHERE channel_id=? AND status='active'",
                (channel_id,),
            ).fetchall()
            for row in rows:
                if row["telegram_message_id"] not in seen_message_ids:
                    self.conn.execute(
                        "UPDATE tracks SET status='missing', updated_at=? WHERE id=?",
                        (now_iso(), row["id"]),
                    )
                    changed += 1
        return changed

    # -- queries -----------------------------------------------------------
    _ALBUM_SELECT = """
        SELECT a.id, a.title, a.description, a.cover_path, a.cover_mime,
               a.channel_id, a.created_at, a.updated_at, c.telegram_channel_id,
               COUNT(t.id) AS track_count,
               COALESCE(SUM(t.duration_seconds),0) AS duration_seconds,
               (SELECT t2.artist FROM tracks t2
                 WHERE t2.album_id=a.id AND t2.status='active' AND t2.artist<>''
                 ORDER BY t2.position, t2.id LIMIT 1) AS artist
        FROM albums a
        JOIN channels c ON c.id=a.channel_id
        LEFT JOIN tracks t ON t.album_id=a.id AND t.status='active'
    """

    def list_albums(self, limit: int | None = None, offset: int = 0) -> list[dict]:
        sql = (
            self._ALBUM_SELECT
            + " WHERE a.status='active' GROUP BY a.id "
              "ORDER BY a.title COLLATE NOCASE, a.id"
        )
        params: tuple = ()
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params = (max(0, int(limit)), max(0, int(offset)))
        with self._lock:
            rows = self.conn.execute(sql, params).fetchall()
            return [self._album_public(r) for r in rows]

    def album_count(self) -> int:
        with self._lock:
            return int(self.conn.execute(
                "SELECT COUNT(*) FROM albums WHERE status='active'"
            ).fetchone()[0])

    def album_artists(self) -> list[str]:
        """One (possibly empty) album-artist value per active album.

        This is the same first-non-empty-track-artist rule as _ALBUM_SELECT,
        without loading every album row just to count artists on the web
        home page.
        """
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT (SELECT t.artist FROM tracks t
                         WHERE t.album_id=a.id AND t.status='active'
                           AND t.artist<>''
                         ORDER BY t.position, t.id LIMIT 1) AS artist
                FROM albums a WHERE a.status='active'
                """
            ).fetchall()
            return [r["artist"] or "" for r in rows]

    def get_album(self, album_id: int, include_internal: bool = False,
                  track_limit: int | None = None, track_offset: int = 0) -> dict | None:
        with self._lock:
            row = self.conn.execute(
                self._ALBUM_SELECT + " WHERE a.id=? AND a.status='active' GROUP BY a.id",
                (album_id,),
            ).fetchone()
            if not row:
                return None
            album = dict(row) if include_internal else self._album_public(row)
            sql = (
                "SELECT * FROM tracks WHERE album_id=? AND status='active' "
                "ORDER BY position, telegram_message_id"
            )
            params: tuple = (album_id,)
            if track_limit is not None:
                # Web album pages only; Subsonic callers omit track_limit
                # and still receive the complete album.
                sql += " LIMIT ? OFFSET ?"
                params += (max(0, int(track_limit)), max(0, int(track_offset)))
            tracks = self.conn.execute(sql, params).fetchall()
            album["tracks"] = [self._track_public(t) for t in tracks]
            return album

    def album_queue(self, album_id: int) -> list[dict]:
        """Lightweight whole-album playback queue (id/title/order only).

        The web page renders one page of track rows, but previous/next and
        automatic advance still follow the whole album.  No file details or
        Telegram identifiers are included.
        """
        with self._lock:
            rows = self.conn.execute(
                "SELECT id, title, file_name, position FROM tracks "
                "WHERE album_id=? AND status='active' "
                "ORDER BY position, telegram_message_id",
                (album_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_track(self, track_id: int) -> dict | None:
        with self._lock:
            return self._one(
                """
                SELECT t.*, c.telegram_channel_id, a.title AS album_title
                FROM tracks t JOIN channels c ON c.id=t.channel_id
                JOIN albums a ON a.id=t.album_id
                WHERE t.id=? AND t.status='active' AND a.status='active'
                """,
                (track_id,),
            )

    def search(self, query: str, limit: int = 100) -> dict:
        q = query.strip()
        if not q:
            return {"albums": [], "tracks": []}
        pattern = like_pattern(q)
        limit = max(1, min(int(limit), 300))
        with self._lock:
            album_rows = self.conn.execute(
                self._ALBUM_SELECT
                + """
                WHERE a.status='active' AND (
                    a.title LIKE ? ESCAPE '\\' OR a.description LIKE ? ESCAPE '\\'
                    OR EXISTS (SELECT 1 FROM tracks x WHERE x.album_id=a.id
                               AND x.status='active' AND x.artist LIKE ? ESCAPE '\\'))
                GROUP BY a.id ORDER BY a.title COLLATE NOCASE LIMIT ?
                """,
                (pattern, pattern, pattern, limit),
            ).fetchall()
            track_rows = self.conn.execute(
                """
                SELECT t.*, a.title AS album_title
                FROM tracks t JOIN albums a ON a.id=t.album_id
                WHERE t.status='active' AND a.status='active' AND (
                    t.title LIKE ? ESCAPE '\\' OR t.artist LIKE ? ESCAPE '\\'
                    OR t.file_name LIKE ? ESCAPE '\\' OR a.title LIKE ? ESCAPE '\\')
                ORDER BY a.title COLLATE NOCASE, t.position LIMIT ?
                """,
                (pattern, pattern, pattern, pattern, limit),
            ).fetchall()
        tracks = []
        for row in track_rows:
            item = self._track_public(row)
            item["album_title"] = row["album_title"]
            tracks.append(item)
        return {"albums": [self._album_public(r) for r in album_rows], "tracks": tracks}

    def all_tracks(self) -> list[dict]:
        with self._lock:
            rows=self.conn.execute(
                "SELECT t.*, a.title AS album_title, a.cover_path AS album_cover_path "
                "FROM tracks t JOIN albums a ON a.id=t.album_id "
                "WHERE t.status='active' AND a.status='active' "
                "ORDER BY a.title COLLATE NOCASE, t.position, t.telegram_message_id").fetchall()
            out=[]
            for r in rows:
                d=self._track_public(r); d["album_title"]=r["album_title"]; d["has_cover"]=bool(r["album_cover_path"]); d["created_at"]=r["created_at"]; out.append(d)
            return out

    def item_states(self) -> dict:
        with self._lock:
            return {r["item_id"]: dict(r) for r in self.conn.execute("SELECT * FROM item_state")}

    def set_item_state(self, item_id: str, **fields) -> None:
        allowed={"starred","rating","play_count","played_at"}
        items=[(k,v) for k,v in fields.items() if k in allowed]
        with self._lock, self.conn:
            self.conn.execute("INSERT OR IGNORE INTO item_state(item_id) VALUES (?)",(item_id,))
            if items:
                self.conn.execute("UPDATE item_state SET "+", ".join(f"{k}=?" for k,_ in items)+" WHERE item_id=?",[v for _,v in items]+[item_id])

    def record_play(self, item_id: str) -> None:
        with self._lock, self.conn:
            self.conn.execute("INSERT OR IGNORE INTO item_state(item_id) VALUES (?)",(item_id,))
            self.conn.execute("UPDATE item_state SET play_count=play_count+1, played_at=? WHERE item_id=?",(now_iso(),item_id))

    def track_count(self) -> int:
        with self._lock:
            return int(self.conn.execute("SELECT COUNT(*) FROM tracks WHERE status='active'").fetchone()[0])

    def channel_count(self) -> int:
        with self._lock:
            return int(self.conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0])

    # -- sync state --------------------------------------------------------
    def set_sync_state(self, **fields) -> None:
        allowed = {
            "status", "mode", "message", "started_at", "finished_at",
            "channels_total", "channels_done", "tracks_seen", "error",
        }
        items = [(k, v) for k, v in fields.items() if k in allowed]
        if not items:
            return
        sql = "UPDATE sync_state SET " + ", ".join(f"{k}=?" for k, _ in items) + " WHERE id=1"
        with self._lock, self.conn:
            self.conn.execute(sql, [v for _, v in items])

    def sync_state(self) -> dict:
        with self._lock:
            return self._one("SELECT * FROM sync_state WHERE id=1") or {"status": "idle"}

    # -- helpers -----------------------------------------------------------
    def _one(self, sql: str, params=()) -> dict | None:
        row = self.conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _album_public(row) -> dict:
        d = dict(row)
        return {
            "id": d["id"],
            "title": d["title"],
            "description": d.get("description") or "",
            "artist": d.get("artist") or "",
            "track_count": d.get("track_count") or 0,
            "duration_seconds": d.get("duration_seconds") or 0,
            "has_cover": bool(d.get("cover_path")),
            "created_at": d.get("created_at") or "",
            "updated_at": d.get("updated_at") or "",
        }

    @staticmethod
    def _track_public(row) -> dict:
        d = dict(row)
        return {
            "id": d["id"],
            "album_id": d["album_id"],
            "title": d["title"],
            "artist": d["artist"],
            "file_name": d["file_name"],
            "mime_type": d["mime_type"],
            "size_bytes": d["size_bytes"],
            "duration_seconds": d["duration_seconds"],
            "position": d["position"],
            "sampling_rate": d.get("sampling_rate"),
            "bit_depth": d.get("bit_depth"),
            "channel_count": d.get("channel_count"),
        }
