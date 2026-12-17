from __future__ import annotations

import asyncio
import hashlib
import hmac
import mimetypes
import random
import re
import time
from contextlib import aclosing
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote
from xml.sax.saxutils import escape, quoteattr

from aiohttp import ClientConnectionResetError, web

from .config import Config
from .cover_art import CoverThumbnailer, cover_size, original_cover
from .db import Database
from .sync import SyncService
from .telegram_adapter import RateLimitError
from .util import parse_range, safe_filename
from .web_ui import register_web_routes

CHUNK = 256 * 1024
API_VERSION = "1.16.1"
UNKNOWN_ARTIST = "未知艺人"
CLIENT_DISCONNECTS = (ClientConnectionResetError, ConnectionResetError, BrokenPipeError)
_MIME_EXT = {"audio/flac": "flac", "audio/x-flac": "flac", "audio/mpeg": "mp3",
             "audio/mp4": "m4a", "audio/x-m4a": "m4a", "audio/ogg": "ogg",
             "audio/opus": "opus", "audio/wav": "wav", "audio/x-wav": "wav",
             "audio/aac": "aac", "audio/aiff": "aiff", "audio/x-aiff": "aiff"}


def artist_id(name: str) -> str:
    return "ar-" + hashlib.sha1(name.strip().casefold().encode()).hexdigest()[:20]


def track_extension(track: dict) -> str:
    name = safe_filename(track.get("file_name") or "", fallback="track")
    if "." in name:
        ext = name.rsplit(".", 1)[1].lower()
        if re.fullmatch(r"[a-z0-9]{1,8}", ext):
            return ext
    mime = str(track.get("mime_type") or "").split(";")[0].strip().lower()
    return _MIME_EXT.get(mime, "")


def audio_mime(track: dict, document_mime: str = "") -> str:
    for v in (track.get("mime_type"), document_mime):
        m = str(v or "").split(";")[0].strip().lower()
        if m.startswith("audio/"):
            return "audio/flac" if m == "audio/x-flac" else m
    ext = track_extension(track)
    return (mimetypes.guess_type(f"t.{ext}")[0] if ext else None) or "application/octet-stream"


def _xml(name, value) -> str:
    if isinstance(value, list):
        return "".join(_xml(name, v) for v in value)
    if isinstance(value, dict):
        attrs, children, text = "", "", ""
        for k, v in value.items():
            if k == "value":
                text = escape(str(v))
            elif isinstance(v, (dict, list)):
                children += _xml(k, v)
            elif v is not None:
                v = str(v).lower() if isinstance(v, bool) else str(v)
                attrs += f" {k}={quoteattr(v)}"
        return f"<{name}{attrs}>{text}{children}</{name}>" if (text or children) else f"<{name}{attrs}/>"
    return f"<{name}>{escape(str(value))}</{name}>"


def create_app(config: Config, db: Database, telegram, sync_service=None):
    sync = sync_service or SyncService(db, telegram, config.data_dir)
    stream_sem = asyncio.Semaphore(config.max_streams)
    cover_thumbnailer = CoverThumbnailer(config.data_dir)
    doc_cache: dict = {}
    doc_inflight: dict = {}

    # ---- envelope / auth -------------------------------------------------
    def respond(params, payload=None, error=None):
        body = {"status": "failed" if error else "ok", "version": API_VERSION,
                "type": "telegram-subsonic", "serverVersion": "1.0.0", "openSubsonic": True}
        if error:
            body["error"] = {"code": error[0], "message": error[1]}
        elif payload:
            body.update(payload)
        if str(params.get("f", "xml")).lower() == "json":
            return web.json_response({"subsonic-response": body})
        xml = '<?xml version="1.0" encoding="UTF-8"?>' + _xml("subsonic-response", body)
        return web.Response(text=xml, content_type="text/xml", charset="utf-8")

    def check_auth(params):
        """Return None if ok, else (code, message). foo_navidrome uses
        token auth: u + t=md5(password+salt) + s. p (plain / enc:hex)
        is also accepted for other Subsonic clients and curl tests."""
        user = params.get("u", "")
        if not user:
            return 10, "Required parameter is missing: u"
        if not config.password:
            # Local-only no-password setup: still require the username.
            return None if user == config.subsonic_username else (40, "Wrong username or password")
        ok = False
        if params.get("t") and params.get("s"):
            expected = hashlib.md5((config.password + params.get("s")).encode()).hexdigest()
            ok = hmac.compare_digest(expected, params.get("t").lower())
        elif params.get("p") is not None:
            p = params.get("p")
            if p.startswith("enc:"):
                try:
                    p = bytes.fromhex(p[4:]).decode()
                except Exception:
                    p = ""
            ok = hmac.compare_digest(config.password, p)
        else:
            return 10, "Required parameter is missing: t/s or p"
        if user != config.subsonic_username or not ok:
            return 40, "Wrong username or password"
        return None

    async def params_of(request):
        p = {}
        for k, v in request.query.items():
            p.setdefault(k, []).append(v)
        if request.method == "POST":
            try:
                form = await request.post()
                for k, v in form.items():
                    if isinstance(v, str):
                        p.setdefault(k, []).append(v)
            except Exception:
                pass
        return p

    class P(dict):
        def get(self, k, d=None):
            v = super().get(k)
            return v[0] if v else d
        def all(self, k):
            return super().get(k, [])
        def int(self, k, d=0):
            try:
                return int(self.get(k, d))
            except (TypeError, ValueError):
                return d

    # ---- library mapping -------------------------------------------------
    def albums():
        return [a for a in db.list_albums()]

    def artist_name(a):
        return (a.get("artist") or "").strip() or UNKNOWN_ARTIST

    def states():
        return db.item_states()

    def album_obj(a, st=None):
        st = states() if st is None else st
        name = artist_name(a)
        o = {"id": f"al-{a['id']}", "name": a.get("title") or "未命名专辑",
             "artist": name, "artistId": artist_id(name),
             "displayArtist": name,
             "songCount": int(a.get("track_count") or 0),
             "duration": int(a.get("duration_seconds") or 0),
             "created": a.get("created_at") or "1970-01-01T00:00:00Z",
             "isDir": True, "parent": artist_id(name)}
        if a.get("has_cover"):
            o["coverArt"] = f"al-{a['id']}"
        s = st.get(o["id"], {})
        if s.get("starred"):
            o["starred"] = a.get("updated_at") or o["created"]
        if s.get("rating"):
            o["userRating"] = int(s["rating"])
        if s.get("play_count"):
            o["playCount"] = int(s["play_count"])
        return o

    def song_obj(t, album=None, st=None):
        st = states() if st is None else st
        a_name = (album or {}).get("title") or t.get("album_title") or ""
        artist = (t.get("artist") or "").strip() or ((album or {}).get("artist") or "").strip() or UNKNOWN_ARTIST
        album_artist = ((album or {}).get("artist") or "").strip() or artist
        ext = track_extension(t)
        o = {"id": f"tr-{t['id']}", "parent": f"al-{t['album_id']}", "isDir": False,
             "title": t.get("title") or t.get("file_name") or "未命名曲目",
             "album": a_name, "artist": artist, "albumId": f"al-{t['album_id']}",
             "artistId": artist_id(album_artist), "displayArtist": artist,
             "displayAlbumArtist": album_artist,
             "track": int(t.get("position") or 0),
             "duration": int(t.get("duration_seconds") or 0),
             "size": int(t.get("size_bytes") or 0),
             "suffix": ext, "contentType": audio_mime(t),
             "path": f"{album_artist}/{a_name}/{t.get('file_name') or t.get('title') or t['id']}",
             "type": "music", "isVideo": False,
             "created": t.get("created_at") or (album or {}).get("created_at") or "1970-01-01T00:00:00Z"}
        if t.get("has_cover") or (album or {}).get("has_cover"):
            o["coverArt"] = f"al-{t['album_id']}"
        if o["duration"] and o["size"]:
            o["bitRate"] = round(o["size"] * 8 / o["duration"] / 1000)
        # OpenSubsonic Child integers: samplingRate is Hz (96000, not 96).
        # Omit unknown values entirely rather than sending 0 or a guess.
        for wire, local in (("samplingRate", "sampling_rate"),
                            ("bitDepth", "bit_depth"),
                            ("channelCount", "channel_count")):
            try:
                value = int(t.get(local) or 0)
            except (TypeError, ValueError):
                value = 0
            if value > 0:
                o[wire] = value
        s = st.get(o["id"], {})
        o["playCount"] = int(s.get("play_count") or 0)
        if s.get("starred"):
            o["starred"] = o["created"]
        if s.get("rating"):
            o["userRating"] = int(s["rating"])
        if s.get("played_at"):
            o["played"] = s["played_at"]
        return o

    def artist_groups(items=None):
        groups: dict = {}
        for a in albums() if items is None else items:
            groups.setdefault(artist_name(a), []).append(a)
        return groups

    def artist_obj(name, items, st=None):
        o = {"id": artist_id(name), "name": name, "albumCount": len(items)}
        s = (states() if st is None else st).get(o["id"], {})
        if s.get("starred"):
            o["starred"] = "1970-01-01T00:00:00Z"
        if s.get("rating"):
            o["userRating"] = int(s["rating"])
        return o

    def find_album(raw):
        m = re.fullmatch(r"(?:al-)?(\d+)", str(raw or ""))
        return db.get_album(int(m.group(1))) if m else None

    def page(items, count, offset):
        offset = max(0, offset)
        return items[offset:offset + count] if count > 0 else []

    # ---- endpoints -------------------------------------------------------
    async def dispatch(request):
        method = request.match_info["method"]
        if method.endswith(".view"):
            method = method[:-5]
        p = P(await params_of(request))
        if method == "getOpenSubsonicExtensions":
            return respond(p, {"openSubsonicExtensions": [{"name": "formPost", "versions": [1]}]})
        err = check_auth(p)
        if err:
            return respond(p, error=err)
        st = states()

        if method in ("ping", "getLicense"):
            return respond(p, {"license": {"valid": True}} if method == "getLicense" else None)
        if method == "getMusicFolders":
            return respond(p, {"musicFolders": {"musicFolder": [{"id": 1, "name": "Telegram"}]}})
        if method == "getUser":
            return respond(p, {"user": {"username": config.subsonic_username, "adminRole": True,
                               "streamRole": True, "downloadRole": True, "scrobblingEnabled": True,
                               "folder": [1]}})
        if method in ("getArtists", "getIndexes"):
            groups = artist_groups()
            index: dict = {}
            for name in sorted(groups, key=str.casefold):
                ch = name[:1].upper()
                key = ch if ch.isascii() and ch.isalpha() else "#"
                index.setdefault(key, []).append(artist_obj(name, groups[name], st))
            idx = [{"name": k, "artist": index[k]} for k in sorted(index)]
            key = "artists" if method == "getArtists" else "indexes"
            return respond(p, {key: {"ignoredArticles": "The El La Los Las Le Les", "index": idx}})
        if method == "getArtist":
            for name, items in artist_groups().items():
                if artist_id(name) == p.get("id"):
                    o = artist_obj(name, items, st)
                    o["album"] = [album_obj(a, st) for a in items]
                    return respond(p, {"artist": o})
            return respond(p, error=(70, "Artist not found"))
        if method == "getAlbum":
            a = find_album(p.get("id"))
            if not a:
                return respond(p, error=(70, "Album not found"))
            o = album_obj(a, st)
            o["song"] = [song_obj(t, a, st) for t in a["tracks"]]
            # Never await Telegram while browsing.  A client may request
            # every album to build its library; pending FLAC headers go to
            # one deduplicated background queue and appear on a later load.
            sync.tech_metadata.schedule_album(int(a["id"]))
            return respond(p, {"album": o})
        if method == "getSong":
            m = re.fullmatch(r"(?:tr-)?(\d+)", str(p.get("id") or ""))
            t = db.get_track(int(m.group(1))) if m else None
            if not t:
                return respond(p, error=(70, "Song not found"))
            a = db.get_album(t["album_id"], track_limit=0)
            song = song_obj(t, a, st)
            sync.tech_metadata.schedule_track_ids([int(t["id"])])
            return respond(p, {"song": song})
        if method in ("getAlbumList2", "getAlbumList"):
            items = albums(); typ = p.get("type", "newest")
            if typ in ("byYear", "byGenre"):
                items = []  # Telegram metadata has no year/genre; never invent them
            elif typ == "starred":
                items = [a for a in items if st.get(f"al-{a['id']}", {}).get("starred")]
            elif typ == "random":
                random.shuffle(items)
            elif typ == "alphabeticalByArtist":
                items.sort(key=lambda a: (artist_name(a).casefold(), (a["title"] or "").casefold()))
            elif typ in ("frequent", "recent", "highest"):
                field = "rating" if typ == "highest" else "play_count"
                items.sort(key=lambda a: -int(st.get(f"al-{a['id']}", {}).get(field) or 0))
            elif typ != "alphabeticalByName":
                items.sort(key=lambda a: a.get("created_at") or "", reverse=True)
            items = page(items, min(p.int("size", 10), 500), p.int("offset", 0))
            key = "albumList2" if method == "getAlbumList2" else "albumList"
            return respond(p, {key: {"album": [album_obj(a, st) for a in items]}})
        if method in ("getStarred2", "getStarred"):
            all_al = albums()
            al = [album_obj(a, st) for a in all_al if st.get(f"al-{a['id']}", {}).get("starred")]
            so = [song_obj(t, None, st) for t in db.all_tracks() if st.get(f"tr-{t['id']}", {}).get("starred")]
            ar = [artist_obj(n, i, st) for n, i in artist_groups(all_al).items() if st.get(artist_id(n), {}).get("starred")]
            key = "starred2" if method == "getStarred2" else "starred"
            return respond(p, {key: {"artist": ar, "album": al, "song": so}})
        if method == "search3":
            q = str(p.get("query") or "").strip().strip('"').strip()
            all_al = albums()
            all_tr, groups = db.all_tracks(), artist_groups(all_al)
            if q:
                ql = q.casefold()
                groups = {n: i for n, i in groups.items() if ql in n.casefold()}
                all_al = [a for a in all_al if ql in (a["title"] or "").casefold() or ql in artist_name(a).casefold()]
                all_tr = [t for t in all_tr if ql in " ".join(str(t.get(k) or "") for k in
                          ("title", "artist", "file_name", "album_title")).casefold()]
            ar = [artist_obj(n, groups[n], st) for n in sorted(groups, key=str.casefold)]
            return respond(p, {"searchResult3": {
                "artist": page(ar, p.int("artistCount", 20), p.int("artistOffset", 0)),
                "album": [album_obj(a, st) for a in page(all_al, p.int("albumCount", 20), p.int("albumOffset", 0))],
                "song": [song_obj(t, None, st) for t in page(all_tr, p.int("songCount", 20), p.int("songOffset", 0))]}})
        if method == "getGenres":
            return respond(p, {"genres": {"genre": []}})
        if method == "getSongsByGenre":
            return respond(p, {"songsByGenre": {"song": []}})
        if method == "getRandomSongs":
            tr = db.all_tracks(); random.shuffle(tr)
            return respond(p, {"randomSongs": {"song": [song_obj(t, None, st) for t in tr[:p.int("size", 10)]]}})
        if method == "getTopSongs":
            name = str(p.get("artist") or "").casefold()
            tr = [t for t in db.all_tracks() if (t.get("artist") or "").casefold() == name]
            return respond(p, {"topSongs": {"song": [song_obj(t, None, st) for t in tr[:p.int("count", 50)]]}})
        if method in ("getSimilarSongs2", "getSimilarSongs"):
            return respond(p, {"similarSongs2" if method.endswith("2") else "similarSongs": {"song": []}})
        if method in ("getArtistInfo2", "getArtistInfo"):
            return respond(p, {"artistInfo2" if method.endswith("2") else "artistInfo": {"similarArtist": []}})
        if method in ("getAlbumInfo2", "getAlbumInfo"):
            return respond(p, {"albumInfo": {}})
        if method == "getPlaylists":
            return respond(p, {"playlists": {"playlist": []}})
        if method == "getPlaylist":
            return respond(p, error=(70, "Playlist not found"))
        if method == "getBookmarks":
            return respond(p, {"bookmarks": {"bookmark": []}})
        if method == "getInternetRadioStations":
            return respond(p, {"internetRadioStations": {"internetRadioStation": []}})
        if method == "getPodcasts":
            return respond(p, {"podcasts": {"channel": []}})
        if method == "getNowPlaying":
            return respond(p, {"nowPlaying": {"entry": []}})
        if method == "getPlayQueue":
            return respond(p, {"playQueue": {"username": config.subsonic_username, "entry": []}})
        if method == "getLyrics":
            return respond(p, {"lyrics": {}})
        if method == "getLyricsBySongId":
            return respond(p, {"lyricsList": {"structuredLyrics": []}})
        if method in ("getScanStatus", "startScan"):
            if method == "startScan":
                sync.start_background("full" if p.get("fullScan") == "true" else "incremental")
            state = db.sync_state()
            return respond(p, {"scanStatus": {"scanning": bool(sync.running or state.get("status") == "running"),
                               "count": db.track_count(), "folderCount": 1}})
        if method in ("star", "unstar"):
            ids = p.all("id") + p.all("albumId") + p.all("artistId")
            for i in ids:
                db.set_item_state(i, starred=1 if method == "star" else 0)
            return respond(p)
        if method == "setRating":
            if p.get("id"):
                db.set_item_state(p.get("id"), rating=max(0, min(5, p.int("rating", 0))))
            return respond(p)
        if method == "scrobble":
            if str(p.get("submission", "true")).lower() == "true":
                for i in p.all("id"):
                    db.record_play(i)
            return respond(p)
        if method in ("savePlayQueue", "createBookmark", "deleteBookmark",
                      "createPlaylist", "updatePlaylist", "deletePlaylist",
                      "createInternetRadioStation", "updateInternetRadioStation",
                      "deleteInternetRadioStation", "createPodcastChannel",
                      "deletePodcastChannel", "jukeboxControl"):
            # Not stored in this personal version; answer cleanly, never 500.
            return respond(p, error=(0, "Not supported by telegram-subsonic"))
        if method == "getCoverArt":
            return await cover(request, p)
        if method in ("stream", "download"):
            return await stream(request, p, download=(method == "download"))
        return respond(p, error=(0, f"Unknown method: {method}"))

    async def cover(request, p, web_request=False):
        def not_found():
            if web_request:
                return web.Response(status=404, text="没找到封面。")
            return respond(p, error=(70, "Cover art not found"))

        raw = str(p.get("id") or "")
        m = re.fullmatch(r"(?:al-)?(\d+)", raw)
        if not m:  # track id -> its album cover
            m2 = re.fullmatch(r"tr-(\d+)", raw)
            t = db.get_track(int(m2.group(1))) if m2 else None
            if not t:
                return not_found()
            album_id = t["album_id"]
        else:
            album_id = int(m.group(1))
        # Cover tiles do not need the album's track rows.
        a = db.get_album(album_id, include_internal=True, track_limit=0)
        if not a or not a.get("cover_path"):
            return not_found()
        root = config.data_dir.resolve()
        target = (root / a["cover_path"]).resolve()
        if root not in target.parents or not target.is_file():
            return not_found()
        # OpenSubsonic's optional size scales the cover.  Missing/invalid
        # size is capped at 512 px by cover_size(), rather than returning a
        # multi-megapixel Telegram original to every grid tile.  Corrupt or
        # unsupported sources fall back to their original bytes.
        result = await cover_thumbnailer.get(target, cover_size(p.get("size")))
        if result is None:
            try:
                result = original_cover(target, a.get("cover_mime") or "image/jpeg")
            except OSError:
                return not_found()
        headers = {
            "Content-Type": result.mime,
            "Cache-Control": "private, max-age=86400",
            "ETag": result.etag,
            "Last-Modified": formatdate(result.mtime, usegmt=True),
        }
        if_none_match = request.headers.get("If-None-Match")
        if if_none_match is not None:
            tags = {tag.strip().removeprefix("W/") for tag in if_none_match.split(",")}
            if "*" in tags or result.etag in tags:
                return web.Response(status=304, headers=headers)
        else:
            modified_since = request.headers.get("If-Modified-Since")
            if modified_since:
                try:
                    since = parsedate_to_datetime(modified_since).timestamp()
                except (TypeError, ValueError, OverflowError):
                    since = None
                # HTTP dates have one-second precision.
                if since is not None and int(result.mtime) <= int(since):
                    return web.Response(status=304, headers=headers)
        return web.FileResponse(result.path, headers=headers)

    async def get_document(track):
        key = (int(track["telegram_channel_id"]), int(track["telegram_message_id"]))
        c = doc_cache.get(key)
        if c and c[0] > time.monotonic():
            return c[1]
        task = doc_inflight.get(key)
        if task is None:
            async def fetch():
                try:
                    d = await telegram.get_document(*key)
                    if d is not None and d.size > 0:
                        doc_cache[key] = (time.monotonic() + 300, d)
                    return d
                finally:
                    doc_inflight.pop(key, None)
            task = asyncio.create_task(fetch())
            doc_inflight[key] = task
        return await asyncio.shield(task)

    async def stream(request, p, download=False, web_request=False):
        # format/maxBitRate/timeOffset are deliberately ignored: this server
        # never transcodes, it always forwards the original Telegram bytes.
        # The browser player calls this exact function too.
        m = re.fullmatch(r"(?:tr-)?(\d+)", str(p.get("id") or ""))
        track = db.get_track(int(m.group(1))) if m else None
        if not track:
            if web_request:
                return web.Response(status=404, text="没找到这首曲目。")
            return respond(p, error=(70, "Song not found"))
        started = time.monotonic()
        range_h = request.headers.get("Range") or "-"

        def log(status, outcome, sent=0):
            print(f"[stream] track={track['id']} method={request.method} range={range_h} "
                  f"status={status} total_ms={int((time.monotonic()-started)*1000)} "
                  f"bytes={sent} outcome={outcome}", flush=True)

        def headers_for(size, mime=""):
            rng = parse_range(request.headers.get("Range"), size)
            if rng is None:
                return None, None, bool(request.headers.get("Range"))
            s, e = rng
            h = {"Content-Type": audio_mime(track, mime), "Content-Length": str(e - s + 1),
                 "Accept-Ranges": "bytes", "Cache-Control": "private, no-store"}
            if request.headers.get("Range"):
                h["Content-Range"] = f"bytes {s}-{e}/{size}"
            if download:
                name = safe_filename(track["file_name"] or f"{track['title']}.{track_extension(track) or 'bin'}")
                h["Content-Disposition"] = "attachment; filename=\"download\"; filename*=UTF-8''" + quote(name)
            return rng, h, bool(request.headers.get("Range"))

        if request.method == "HEAD" and int(track.get("size_bytes") or 0) > 0:
            size = int(track["size_bytes"]); rng, h, partial = headers_for(size)
            if rng is None:
                return web.Response(status=416, headers={"Content-Range": f"bytes */{size}"})
            log(206 if partial else 200, "head-db")
            return web.Response(status=206 if partial else 200, headers=h)

        acquired = False
        if request.method != "HEAD":
            if stream_sem.locked():
                log(429, "busy")
                return web.Response(status=429, text="Too many simultaneous streams")
            await stream_sem.acquire(); acquired = True
        try:
            try:
                document = await get_document(track)
            except RateLimitError as exc:
                log(429, "telegram-rate-limit")
                return web.Response(status=429, text=str(exc), headers={"Retry-After": str(exc.seconds)})
            if document is None or document.size <= 0:
                if web_request:
                    return web.Response(status=404, text="Telegram 里已经没找到原始文件。")
                return respond(p, error=(70, "Original file no longer in Telegram"))
            size = int(document.size); rng, h, partial = headers_for(size, document.mime_type)
            if rng is None:
                return web.Response(status=416, headers={"Content-Range": f"bytes */{size}"})
            s, e = rng; length = e - s + 1; status = 206 if partial else 200
            if request.method == "HEAD":
                return web.Response(status=status, headers=h)
            response = web.StreamResponse(status=status, headers=h)
            aligned = (s // 4096) * 4096; skip = s - aligned; sent = 0
            try:
                await response.prepare(request)
                async with aclosing(telegram.iter_download(document, offset=aligned, request_size=CHUNK)) as chunks:
                    async for chunk in chunks:
                        chunk = bytes(chunk)
                        if skip:
                            if len(chunk) <= skip:
                                skip -= len(chunk); continue
                            chunk = chunk[skip:]; skip = 0
                        chunk = chunk[:length - sent]
                        if chunk:
                            await response.write(chunk); sent += len(chunk)
                        if sent >= length:
                            break
            except CLIENT_DISCONNECTS:
                response.force_close(); log(status, "client-disconnected", sent); return response
            except asyncio.CancelledError:
                response.force_close(); log(status, "cancelled", sent); raise
            log(status, "ok", sent)
            return response
        finally:
            if acquired:
                stream_sem.release()

    @web.middleware
    async def safe_log(request, handler):
        # Path only, never the query string: Subsonic auth lives in the query.
        try:
            r = await handler(request)
        except web.HTTPException as exc:
            print(f"[http] {request.method} {request.path} {exc.status}", flush=True)
            raise
        print(f"[http] {request.method} {request.path} {r.status}", flush=True)
        r.headers.setdefault("X-Content-Type-Options", "nosniff")
        return r

    async def web_cover(request, album_id: int):
        params = {"id": [str(album_id)]}
        if request.query.get("size") is not None:
            params["size"] = [request.query["size"]]
        return await cover(request, P(params), web_request=True)

    async def web_audio(request, track_id: int):
        return await stream(request, P({"id": [str(track_id)]}), web_request=True)

    app = web.Application(middlewares=[safe_log])
    register_web_routes(
        app, config, db, sync,
        albums=albums, artist_name=artist_name, artist_groups=artist_groups,
        artist_id=artist_id, track_extension=track_extension,
        cover_response=web_cover, audio_response=web_audio,
    )
    app.router.add_route("*", r"/rest/{method:[A-Za-z0-9_.]+}", dispatch)

    async def close_metadata(_app):
        await sync.tech_metadata.close()

    app.on_cleanup.append(close_metadata)
    return app
