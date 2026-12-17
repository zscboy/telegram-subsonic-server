"""Same-process, same-port web UI for the personal Telegram Subsonic server.

The browser pages share the Subsonic server's SQLite database, Telegram
session and original-byte Range stream.  There is deliberately no separate
web service, no external CDN/font/image, and no multi-user/share feature.

Authentication uses the single Subsonic username/password from config.json,
but neither the password nor any Subsonic token/salt is ever put in a URL,
HTML, JavaScript or log line.  The browser only receives a signed, HttpOnly
SameSite cookie whose secret lives in data/ (and therefore never in a ZIP).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import time
from pathlib import Path

from aiohttp import web

from .audio_metadata import format_tech_metadata

COOKIE_NAME = "telegram_subsonic_web"
ALBUMS_PER_PAGE = 24
TRACKS_PER_PAGE = 20
SESSION_SECONDS = 14 * 24 * 60 * 60
SECRET_FILE = ".web-cookie-secret"

_CSS = """
:root{color-scheme:light dark;--bg:#f5f5f2;--card:#fff;--text:#1d1d1b;--muted:#6b6b66;
--line:#dddcd4;--accent:#176b5b;--accent-text:#fff;--soft:#ecece5;--danger:#9b2c2c}
@media(prefers-color-scheme:dark){:root{--bg:#171816;--card:#222320;--text:#eeeeea;
--muted:#aaa9a1;--line:#383a35;--accent:#3d9b84;--accent-text:#08110e;--soft:#2b2d29;--danger:#ff9c9c}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);
font-family:system-ui,-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;line-height:1.5}
a{color:inherit}header{position:sticky;top:0;z-index:5;background:var(--card);
border-bottom:1px solid var(--line)} .bar{max-width:1180px;margin:auto;padding:12px 18px;
display:flex;gap:16px;align-items:center;flex-wrap:wrap}.brand{font-weight:700;text-decoration:none;
margin-right:4px}nav{display:flex;gap:14px}nav a{text-decoration:none;color:var(--muted)}
nav a:hover{color:var(--text)}.search{margin-left:auto;display:flex;gap:6px}
input,button{font:inherit}input[type=search],input[type=text],input[type=password]{
background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:8px 10px}
button{background:var(--accent);color:var(--accent-text);border:0;border-radius:8px;
padding:8px 13px;cursor:pointer}button.secondary{background:var(--soft);color:var(--text)}
button:disabled{opacity:.55;cursor:default}main{max-width:1180px;margin:auto;padding:24px 18px 56px}
h1{font-size:28px;margin:0 0 8px}h2{font-size:20px;margin:28px 0 12px}.muted{color:var(--muted)}
.panel{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px;margin:18px 0}
.status{display:flex;gap:16px;align-items:center;justify-content:space-between;flex-wrap:wrap}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:18px;margin-top:18px}
.album{background:var(--card);border:1px solid var(--line);border-radius:14px;overflow:hidden}
.album a{text-decoration:none;display:block}.cover{aspect-ratio:1;width:100%;object-fit:cover;display:block;
background:var(--soft)}.no-cover{aspect-ratio:1;display:grid;place-items:center;background:var(--soft);
color:var(--muted)}.album-text{padding:12px}.album-title{font-weight:650;overflow-wrap:anywhere}
.small{font-size:14px}.list{background:var(--card);border:1px solid var(--line);border-radius:14px;
overflow:hidden}.row{display:flex;gap:12px;align-items:center;padding:12px 14px;border-top:1px solid var(--line)}
.row:first-child{border-top:0}.row a{text-decoration:none}.grow{flex:1;min-width:0}.ellipsis{
white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.track{width:100%;text-align:left;background:none;
color:var(--text);border-radius:0;padding:12px 14px;display:flex;gap:12px;align-items:center;
border-top:1px solid var(--line)}.track:first-child{border-top:0}.track:hover{background:var(--soft)}
.track.current{background:var(--soft);box-shadow:inset 3px 0 var(--accent)}.num{color:var(--muted);
min-width:2em;text-align:right}.album-head{display:grid;grid-template-columns:240px 1fr;gap:24px;
align-items:start}.album-head .cover,.album-head .no-cover{border-radius:14px;border:1px solid var(--line)}
audio{width:100%;margin:12px 0}.controls{display:flex;gap:8px;flex-wrap:wrap}.error{color:var(--danger)}
.login{max-width:420px;margin:9vh auto}.login label{display:block;margin:14px 0 5px}.login input{width:100%}
.login button{width:100%;margin-top:18px}.notice{border-left:4px solid var(--accent)}
.pagination{display:flex;gap:14px;align-items:center;justify-content:center;margin:18px 0 4px}
.pagination a,.pagination .page-disabled{background:var(--card);border:1px solid var(--line);
border-radius:8px;padding:9px 16px;text-decoration:none;min-height:42px;display:inline-flex;align-items:center}
.pagination a:hover{border-color:var(--accent)}.pagination .page-disabled{color:var(--muted);opacity:.55}
.pagination .page-current{color:var(--muted);white-space:nowrap}
[hidden]{display:none!important}body.has-player{padding-bottom:132px}
#global-player{position:fixed;left:0;right:0;bottom:0;z-index:10;background:var(--card);
border-top:1px solid var(--line);box-shadow:0 -4px 18px rgba(0,0,0,.08)}
.player-inner{max-width:1180px;margin:auto;padding:10px 18px;display:flex;gap:14px;
align-items:center;flex-wrap:wrap}.player-info{min-width:170px;max-width:300px}
#now-playing{font-weight:650;overflow-wrap:anywhere}
#player-album-link{color:var(--accent);font-size:14px}
#global-player audio{flex:1;min-width:220px;width:auto;margin:0}
#global-player .controls{flex-wrap:nowrap}#play-hint{flex-basis:100%;margin:0}
#play-hint:empty{display:none}.track.target{box-shadow:inset 3px 0 var(--muted)}
@media(max-width:640px){.bar{padding:10px 12px}.search{margin-left:0;width:100%}.search input{flex:1;min-width:0}
main{padding:18px 12px 44px}.grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
.album-head{grid-template-columns:1fr}.album-head .cover,.album-head .no-cover{max-width:320px}
.track{align-items:flex-start}.file-info{display:none}
body.has-player{padding-bottom:214px}.player-inner{padding:10px 12px;gap:8px}
.player-info{flex-basis:100%;max-width:none}#global-player audio{flex-basis:100%;min-width:0}}
"""

_GLOBAL_JS = r"""
<script>
(function(){
  'use strict';
  var main=document.getElementById('app-main');
  var bar=document.getElementById('global-player');
  var audio=document.getElementById('player');
  if(!main || !bar || !audio) return;
  var label=document.getElementById('now-playing');
  var albumLink=document.getElementById('player-album-link');
  var hint=document.getElementById('play-hint');
  var queue=[], queueAlbum=null, current=-1;
  var navSeq=0, syncTimer=null, syncPosting=false;
  // Only these same-origin HTML pages are ever swapped in place.  Audio,
  // covers, /web/status, /rest/, /login and /logout are not in this list.
  var NAV_PATHS=[/^\/$/, /^\/artists$/, /^\/artist\/ar-[0-9a-f]{20}$/,
                 /^\/album\/\d+$/, /^\/search$/];

  function pageData(){
    var el=document.getElementById('album-data');
    if(!el) return null;
    try{ return JSON.parse(el.textContent); }catch(e){ return null; }
  }
  function highlight(){
    var data=pageData(), index=current;
    var same=!!(data && queueAlbum && Number(data.albumId)===Number(queueAlbum.id));
    Array.prototype.slice.call(document.querySelectorAll('.track')).forEach(function(b){
      b.classList.toggle('current', same && Number(b.dataset.index)===index);
    });
  }
  function load(index, autoplay){
    if(!queueAlbum || index<0 || index>=queue.length) return;
    current=index;
    var track=queue[index];
    // Same track already loaded: never touch src, so returning to the
    // album (or clicking the playing row) keeps the position.
    if(audio.dataset.trackId !== String(track.id)){
      audio.src=track.src;
      audio.dataset.trackId=String(track.id);
      hint.textContent='';
    }
    label.textContent='正在播放：'+track.title;
    albumLink.href='/album/'+queueAlbum.id+'?track='+track.id+'#track-'+track.id;
    albumLink.textContent='回到专辑：'+queueAlbum.title+
      (queueAlbum.artist ? ' · '+queueAlbum.artist : '');
    bar.hidden=false;
    document.body.classList.add('has-player');
    highlight();
    if(autoplay){
      var p=audio.play();
      if(p && p.catch) p.catch(function(){
        hint.textContent='浏览器没有开始播放。可能是它不支持这个原始文件格式（例如 FLAC），请换浏览器或用 foobar2000。';
      });
    }
  }
  function setQueue(data){
    queue=data.tracks || [];
    queueAlbum={id:data.albumId, title:data.albumTitle, artist:data.artist};
  }

  // ---- sync status polling (never reloads the document) ----------------
  function scheduleSyncPoll(delay){
    if(syncTimer) clearTimeout(syncTimer);
    syncTimer=setTimeout(pollSync, delay);
  }
  async function pollSync(){
    syncTimer=null;
    var box=document.getElementById('sync-status');
    if(!box) return;
    var wasRunning=box.dataset.running==='1';
    try{
      var r=await fetch('/web/status',{credentials:'same-origin',cache:'no-store'});
      if(!r.ok) return;
      var s=await r.json();
      box=document.getElementById('sync-status');
      if(!box) return;
      box.textContent=s.text;
      box.dataset.running=s.running ? '1' : '0';
      var b=document.getElementById('sync-button');
      if(b) b.disabled=!!s.running || syncPosting;
      if(wasRunning && !s.running){
        // Refresh just the main content in place; music keeps playing.
        navigate(location.href,{push:false,preserveScroll:true,fallback:false});
        return;
      }
      if(s.running) scheduleSyncPoll(3000);
    }catch(e){ if(wasRunning) scheduleSyncPoll(5000); }
  }

  // ---- per-page setup after every swap ----------------------------------
  function initPage(){
    var box=document.getElementById('sync-status');
    if(box && box.dataset.running==='1') scheduleSyncPoll(1500);
    var data=pageData(), row=null;
    if(data && data.initial>=0 && data.tracks && data.tracks[data.initial]){
      var target=data.tracks[data.initial];
      row=document.getElementById('track-'+target.id);
      if(queueAlbum && Number(queueAlbum.id)===Number(data.albumId) &&
         audio.dataset.trackId===String(target.id)){
        current=data.initial;  // already playing this track: locate only
      }else if(!audio.dataset.trackId){
        setQueue(data);
        load(data.initial, false);  // preselect, never autoplay
      }else if(row){
        row.classList.add('target');  // other music loaded: do not interrupt
      }
    }
    highlight();
    return row;
  }

  // ---- in-place navigation ----------------------------------------------
  function swap(doc, finalUrl, opts, savedScroll){
    main.innerHTML=doc.getElementById('app-main').innerHTML;
    document.title=doc.title || document.title;
    if(opts.push) history.pushState({scrollY:0}, '', finalUrl.href);
    var input=document.querySelector('.search input[name="q"]');
    if(input && finalUrl.pathname==='/search')
      input.value=finalUrl.searchParams.get('q') || '';
    var row=initPage();
    if(opts.preserveScroll) window.scrollTo(0, savedScroll);
    else if(typeof opts.scrollY==='number') window.scrollTo(0, opts.scrollY);
    else if(row) row.scrollIntoView({block:'center'});
    else if(finalUrl.hash && document.getElementById(finalUrl.hash.slice(1)))
      document.getElementById(finalUrl.hash.slice(1)).scrollIntoView({block:'center'});
    else window.scrollTo(0, 0);
  }
  function usable(r, doc){
    if(!r.ok && r.status!==404) return false;
    var type=(r.headers.get('content-type') || '');
    if(type.indexOf('text/html')<0) return false;
    // A login page (expired session) has no global player: not swappable.
    return !!(doc.getElementById('app-main') && doc.getElementById('global-player'));
  }
  async function navigate(url, opts){
    opts=opts || {};
    var seq=++navSeq, savedScroll=window.scrollY;
    if(opts.push){
      try{ history.replaceState({scrollY:savedScroll}, '', location.href); }catch(e){}
    }
    function fallback(){ if(opts.fallback!==false) window.location.href=url; }
    try{
      var r=await fetch(url,{credentials:'same-origin',cache:'no-store',
                             headers:{'Accept':'text/html'}});
      var text=await r.text();
      if(seq!==navSeq) return;  // a newer navigation already won
      var doc=new DOMParser().parseFromString(text,'text/html');
      if(!usable(r, doc)){ fallback(); return; }
      var requested=new URL(url, location.href);
      var finalUrl=new URL(r.url || url, location.href);
      if(requested.hash && !finalUrl.hash) finalUrl.hash=requested.hash;
      swap(doc, finalUrl, opts, savedScroll);
    }catch(e){ if(seq===navSeq) fallback(); }
  }
  async function submitSync(form){
    if(syncPosting) return;  // double clicks cannot start sync twice
    syncPosting=true;
    var button=document.getElementById('sync-button');
    if(button) button.disabled=true;
    var seq=++navSeq, savedScroll=window.scrollY;
    try{ history.replaceState({scrollY:savedScroll}, '', location.href); }catch(e){}
    try{
      var r=await fetch(form.action,{method:'POST',body:new FormData(form),
        credentials:'same-origin',cache:'no-store',headers:{'Accept':'text/html'}});
      var text=await r.text();
      syncPosting=false;
      if(seq!==navSeq) return;  // user moved on; do not yank them back
      var doc=new DOMParser().parseFromString(text,'text/html');
      if(!doc.getElementById('global-player')){
        window.location.href=r.url || '/login'; return;  // session expired
      }
      if(!usable(r, doc)){ scheduleSyncPoll(500); return; }
      swap(doc, new URL(r.url || location.href, location.href),
           {push:true, preserveScroll:true}, savedScroll);
    }catch(e){
      // The server may already have received it: never resubmit, just poll.
      syncPosting=false;
      var box=document.getElementById('sync-status');
      if(box) box.textContent='同步请求结果不确定，正在查状态……';
      scheduleSyncPoll(500);
    }
  }

  document.addEventListener('click', function(event){
    if(!event.target.closest) return;
    var trackButton=event.target.closest('.track');
    if(trackButton){
      var data=pageData();
      if(data){ setQueue(data); load(Number(trackButton.dataset.index), true); }
      return;
    }
    if(event.defaultPrevented || event.button!==0 || event.metaKey ||
       event.ctrlKey || event.shiftKey || event.altKey) return;
    var a=event.target.closest('a[href]');
    if(!a) return;
    if((a.target && a.target!=='_self') || a.hasAttribute('download')) return;
    var url;
    try{ url=new URL(a.href, location.href); }catch(e){ return; }
    if(url.origin!==location.origin) return;
    if(!NAV_PATHS.some(function(p){ return p.test(url.pathname); })) return;
    if(url.pathname===location.pathname && url.search===location.search && url.hash) return;
    event.preventDefault();
    navigate(url.href, {push:true});
  });
  document.addEventListener('submit', function(event){
    var form=event.target;
    if(form.classList && form.classList.contains('search')){
      event.preventDefault();
      var url=new URL('/search', location.href);
      var input=form.querySelector('input[name="q"]');
      if(input && input.value) url.searchParams.set('q', input.value);
      navigate(url.href, {push:true});
    }else if(form.id==='sync-form'){
      event.preventDefault();
      submitSync(form);
    }
    // Logout and anything else keep their ordinary full-page submit.
  });
  window.addEventListener('popstate', function(event){
    var y=(event.state && typeof event.state.scrollY==='number')
      ? event.state.scrollY : null;
    navigate(location.href, {push:false, scrollY:y});
  });

  document.getElementById('previous').addEventListener('click', function(){
    load(current<=0 ? 0 : current-1, true);
  });
  document.getElementById('next').addEventListener('click', function(){
    load(current<0 ? 0 : current+1, true);
  });
  audio.addEventListener('ended', function(){
    if(current+1<queue.length) load(current+1, true);
  });
  audio.addEventListener('error', function(){
    if(current>=0) hint.textContent='浏览器播不了这个原始文件，或线路中断了。FLAC 支持取决于浏览器；可换浏览器或用 foobar2000。';
  });

  if('scrollRestoration' in history) history.scrollRestoration='manual';
  try{ history.replaceState({scrollY:window.scrollY}, '', location.href); }catch(e){}
  var initialRow=initPage();
  if(initialRow && location.hash) initialRow.scrollIntoView({block:'center'});
})();
</script>
"""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _load_or_create_secret(data_dir: Path) -> bytes:
    data_dir.mkdir(parents=True, exist_ok=True)
    target = data_dir / SECRET_FILE
    try:
        existing = target.read_bytes()
    except FileNotFoundError:
        existing = b""
    if len(existing) >= 32:
        return existing
    secret = secrets.token_bytes(32)
    # Write via a private temporary file, then replace.  This also repairs a
    # truncated secret by invalidating old browser sessions, never by using
    # a weak/known fallback.
    tmp = data_dir / f"{SECRET_FILE}.tmp-{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, secret)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    tmp.replace(target)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return secret


def _esc(value) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def _duration(seconds) -> str:
    try:
        total = int(seconds or 0)
    except (TypeError, ValueError):
        total = 0
    if total <= 0:
        return "时长未知"
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _size(value) -> str:
    try:
        size = int(value or 0)
    except (TypeError, ValueError):
        size = 0
    if size <= 0:
        return "大小未知"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB"
    if size < 1024 * 1024 * 1024:
        return f"{size / 1024 / 1024:.1f} MB"
    return f"{size / 1024 / 1024 / 1024:.2f} GB"


def register_web_routes(app, config, db, sync, *, albums, artist_name,
                        artist_groups, artist_id, track_extension,
                        cover_response, audio_response) -> None:
    secret = _load_or_create_secret(Path(config.data_dir))
    login_failures: dict[str, list[float]] = {}

    # ---- signed browser session -----------------------------------------
    def auth_fingerprint() -> str:
        raw = f"{config.subsonic_username}\0{config.password}".encode("utf-8")
        return hmac.new(secret, raw, hashlib.sha256).hexdigest()[:32]

    def make_cookie() -> str:
        payload = {
            "u": config.subsonic_username,
            "exp": int(time.time()) + SESSION_SECONDS,
            "csrf": secrets.token_urlsafe(24),
            "auth": auth_fingerprint(),
        }
        body = _b64(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        sig = _b64(hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest())
        return f"{body}.{sig}"

    def session(request) -> dict | None:
        if not config.password:
            return None
        value = request.cookies.get(COOKIE_NAME, "")
        try:
            body, sig = value.split(".", 1)
            expected = _b64(hmac.new(secret, body.encode("ascii"), hashlib.sha256).digest())
            if not hmac.compare_digest(expected, sig):
                return None
            payload = json.loads(_unb64(body).decode("utf-8"))
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        if payload.get("u") != config.subsonic_username:
            return None
        if payload.get("auth") != auth_fingerprint():
            return None  # password/username changed: old sessions die
        if not payload.get("csrf") or int(payload.get("exp") or 0) <= int(time.time()):
            return None
        return payload

    def is_https(request) -> bool:
        forwarded = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
        return bool(request.secure or forwarded == "https")

    def require_page(request) -> dict:
        payload = session(request)
        if payload is None:
            raise web.HTTPFound("/login")
        return payload

    def csrf_ok(payload: dict, form) -> bool:
        supplied = str(form.get("csrf") or "")
        return bool(supplied) and hmac.compare_digest(
            str(payload.get("csrf") or "").encode(), supplied.encode()
        )

    # ---- HTML -------------------------------------------------------------
    def page(title: str, body: str, payload: dict | None = None,
             status: int = 200) -> web.Response:
        header = ""
        player = ""
        script = ""
        if payload is not None:
            header = f"""
<header><div class="bar">
<a class="brand" href="/">Telegram 音乐</a>
<nav><a href="/">全部专辑</a><a href="/artists">艺人</a></nav>
<form class="search" action="/search" method="get">
<input type="search" name="q" maxlength="200" placeholder="搜索专辑、艺人、曲目" aria-label="搜索">
<button type="submit">搜索</button></form>
<form action="/logout" method="post">
<input type="hidden" name="csrf" value="{_esc(payload['csrf'])}">
<button class="secondary" type="submit">退出</button></form>
</div></header>"""
            # The one audio element lives outside <main>: in-place
            # navigation only ever replaces the main content, so playback,
            # position and queue survive returning, paging and searching.
            player = """
<footer id="global-player" hidden><div class="player-inner">
<div class="player-info"><div id="now-playing">点一首歌开始播放。</div>
<a id="player-album-link" href="/">回到专辑</a></div>
<audio id="player" controls preload="none"></audio>
<div class="controls"><button class="secondary" id="previous" type="button">上一首</button>
<button class="secondary" id="next" type="button">下一首</button></div>
<p class="muted small" id="play-hint"></p>
</div></footer>"""
            script = _GLOBAL_JS
        document = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(title)}</title><style>{_CSS}</style></head>
<body>{header}<main id="app-main">{body}</main>{player}{script}</body></html>"""
        return web.Response(
            text=document, status=status, content_type="text/html", charset="utf-8",
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": (
                    "default-src 'self'; img-src 'self'; media-src 'self'; "
                    "style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                    "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
                ),
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "DENY",
            },
        )

    def cover_html(album: dict, size: int = 384) -> str:
        if album.get("has_cover"):
            return (f'<img class="cover" loading="lazy" alt="" '
                    f'src="/web/cover/{int(album["id"])}?size={int(size)}">')
        return '<div class="no-cover" aria-label="无封面">无封面</div>'

    def album_card(album: dict) -> str:
        count = int(album.get("track_count") or 0)
        return f"""
<article class="album"><a href="/album/{int(album['id'])}">{cover_html(album)}
<div class="album-text"><div class="album-title">{_esc(album.get('title') or '未命名专辑')}</div>
<div class="muted small">{_esc(artist_name(album))}</div>
<div class="muted small">{count} 首 · {_esc(_duration(album.get('duration_seconds')))}</div>
</div></a></article>"""

    def album_grid(items: list[dict]) -> str:
        if not items:
            return '<div class="panel">曲库还是空的。点“同步 Telegram”，等扫描完成后再看。</div>'
        return '<section class="grid">' + "".join(album_card(a) for a in items) + "</section>"

    def status_data() -> dict:
        state = db.sync_state()
        running = bool(sync.running or state.get("status") == "running")
        album_total = db.album_count()
        artist_count = len({artist_name({"artist": name}) for name in db.album_artists()})
        message = str(state.get("message") or "").strip()
        if running:
            label = "正在同步"
        elif state.get("status") == "error":
            label = "上次同步失败"
        else:
            label = "同步空闲"
        text = f"{album_total} 张专辑 · {db.track_count()} 首曲目 · {artist_count} 位艺人 · {label}"
        if message:
            text += f" · {message}"
        if state.get("finished_at") and not running:
            text += f" · 完成于 {state['finished_at']}"
        return {
            "running": running,
            "status": state.get("status") or "idle",
            "message": message,
            "album_count": album_total,
            "track_count": db.track_count(),
            "artist_count": artist_count,
            "finished_at": state.get("finished_at") or "",
            "text": text,
        }

    # ---- login / logout ---------------------------------------------------
    async def login_page(request, error: str = "", status: int = 200):
        if session(request) is not None:
            raise web.HTTPFound("/")
        if not config.password:
            body = """
<section class="panel login"><h1>Telegram 音乐</h1>
<p class="error">网页登录还没有启用：请先在 config.json 设置 subsonic_password，再重启服务器。</p>
</section>"""
            return page("登录", body, status=503)
        error_html = f'<p class="error">{_esc(error)}</p>' if error else ""
        body = f"""
<section class="panel login"><h1>Telegram 音乐</h1>
<p class="muted">用 config.json 里的 Subsonic 用户名和密码登录。</p>{error_html}
<form action="/login" method="post" autocomplete="on">
<label for="username">用户名</label>
<input id="username" name="username" type="text" autocomplete="username" maxlength="200" required>
<label for="password">密码</label>
<input id="password" name="password" type="password" autocomplete="current-password" maxlength="1000" required>
<button type="submit">登录</button></form>
<p class="muted small">普通 HTTP 不是加密连接；公网使用请走 Tailscale、SSH 隧道或 HTTPS。</p>
</section>"""
        return page("登录", body, status=status)

    async def login(request):
        if request.method == "GET":
            return await login_page(request)
        if not config.password:
            return await login_page(request)
        remote = request.remote or "unknown"
        now = time.monotonic()
        attempts = [t for t in login_failures.get(remote, []) if now - t < 300]
        login_failures[remote] = attempts
        if len(attempts) >= 10:
            return await login_page(request, "登录失败次数太多，请等几分钟再试。", status=429)
        form = await request.post()
        username = str(form.get("username") or "")[:200]
        password = str(form.get("password") or "")[:1000]
        ok_user = hmac.compare_digest(config.subsonic_username.encode(), username.encode())
        ok_password = hmac.compare_digest(config.password.encode(), password.encode())
        if not (ok_user and ok_password):
            attempts.append(now)
            await asyncio.sleep(0.25)
            return await login_page(request, "用户名或密码不对。", status=401)
        login_failures.pop(remote, None)
        response = web.HTTPFound("/")
        response.set_cookie(
            COOKIE_NAME, make_cookie(), max_age=SESSION_SECONDS, path="/",
            httponly=True, samesite="Lax", secure=is_https(request),
        )
        raise response

    async def logout(request):
        payload = session(request)
        if payload is not None:
            form = await request.post()
            if not csrf_ok(payload, form):
                return web.Response(status=403, text="请求校验失败，请刷新页面再试。")
        response = web.HTTPFound("/login")
        response.del_cookie(COOKIE_NAME, path="/")
        raise response

    # ---- browsing ---------------------------------------------------------
    def requested_page(raw) -> int:
        try:
            number = int(str(raw or "").strip())
        except (TypeError, ValueError):
            return 1
        return number if number >= 1 else 1

    def pagination_html(current: int, total_pages: int, base: str = "/",
                        label: str = "专辑分页") -> str:
        if current > 1:
            previous = f'<a href="{base}?page={current - 1}" rel="prev">上一页</a>'
        else:
            previous = '<span class="page-disabled" aria-disabled="true">上一页</span>'
        if current < total_pages:
            following = f'<a href="{base}?page={current + 1}" rel="next">下一页</a>'
        else:
            following = '<span class="page-disabled" aria-disabled="true">下一页</span>'
        return (
            f'<nav class="pagination" aria-label="{label}">{previous}'
            f'<span class="page-current">第 {current} / {total_pages} 页</span>'
            f"{following}</nav>"
        )

    async def home(request):
        payload = require_page(request)
        state = status_data()
        notices = {
            "started": "同步已经在后台开始，状态会自动刷新。",
            "already": "同步已经在运行，不会重复启动。",
        }
        notice = notices.get(request.query.get("sync", ""), "")
        notice_html = f'<div class="panel notice">{_esc(notice)}</div>' if notice else ""
        disabled = " disabled" if state["running"] else ""
        total = int(state["album_count"])
        total_pages = max(1, (total + ALBUMS_PER_PAGE - 1) // ALBUMS_PER_PAGE)
        current = min(requested_page(request.query.get("page")), total_pages)
        items = db.list_albums(
            limit=ALBUMS_PER_PAGE, offset=(current - 1) * ALBUMS_PER_PAGE
        )
        pagination = pagination_html(current, total_pages)
        body = f"""
<h1>全部专辑</h1>
<p class="muted">网页和 foo_navidrome 共用同一个服务器；播放时才从 Telegram 拉原始文件，不转码。</p>
{notice_html}
<section class="panel status"><div id="sync-status" data-running="{1 if state['running'] else 0}">{_esc(state['text'])}</div>
<form id="sync-form" action="/sync" method="post">
<input type="hidden" name="csrf" value="{_esc(payload['csrf'])}">
<input type="hidden" name="page" value="{current}">
<button id="sync-button" type="submit"{disabled}>同步 Telegram</button></form></section>
{pagination}
{album_grid(items)}
{pagination}"""
        return page("全部专辑", body, payload)

    async def artists_page(request):
        payload = require_page(request)
        groups = artist_groups()
        if not groups:
            content = '<div class="panel">曲库还是空的。回全部专辑页点“同步 Telegram”。</div>'
        else:
            rows = []
            for name in sorted(groups, key=str.casefold):
                items = groups[name]
                tracks = sum(int(a.get("track_count") or 0) for a in items)
                rows.append(
                    f'<div class="row"><div class="grow"><a href="/artist/{artist_id(name)}">'
                    f'<strong>{_esc(name)}</strong></a></div>'
                    f'<span class="muted">{len(items)} 张专辑 · {tracks} 首</span></div>'
                )
            content = '<section class="list">' + "".join(rows) + "</section>"
        return page("艺人", f"<h1>艺人</h1>{content}", payload)

    async def artist_page(request):
        payload = require_page(request)
        wanted = request.match_info["artist_id"]
        for name, items in artist_groups().items():
            if hmac.compare_digest(artist_id(name), wanted):
                body = f"<h1>{_esc(name)}</h1><p class=\"muted\">{len(items)} 张专辑</p>{album_grid(items)}"
                return page(name, body, payload)
        return page("没找到艺人", '<h1>没找到这位艺人</h1><p><a href="/artists">回艺人列表</a></p>',
                    payload, status=404)

    async def album_page(request):
        payload = require_page(request)
        album_id = int(request.match_info["album_id"])
        # First read the album summary (full count/duration) with no track
        # rows, then fetch only the requested page below.
        album = db.get_album(album_id, track_limit=0)
        if not album:
            return page("没找到专辑", '<h1>没找到这张专辑</h1><p><a href="/">回全部专辑</a></p>',
                        payload, status=404)
        queue = db.album_queue(album_id)
        total_tracks = int(album.get("track_count") or 0)
        total_pages = max(1, (total_tracks + TRACKS_PER_PAGE - 1) // TRACKS_PER_PAGE)
        wanted = request.query.get("track", "")
        initial = -1
        if wanted.isdigit():
            for index, item in enumerate(queue):
                if int(item["id"]) == int(wanted):
                    initial = index
                    break
        if "page" in request.query:
            current = min(requested_page(request.query.get("page")), total_pages)
        elif initial >= 0:
            # Search results link to ?track=<id>: land on that track's page.
            current = initial // TRACKS_PER_PAGE + 1
        else:
            current = 1
        offset = (current - 1) * TRACKS_PER_PAGE
        tracks = db.get_album(
            album_id, track_limit=TRACKS_PER_PAGE, track_offset=offset
        ).get("tracks") or []
        # Render SQLite immediately.  Only this page's pending headers are
        # queued in the background; cached specs show now, new ones on a
        # later visit.  Browsing never waits for Telegram.
        sync.tech_metadata.schedule_track_ids([int(t["id"]) for t in tracks])
        pagination = pagination_html(
            current, total_pages, base=f"/album/{album_id}", label="歌曲分页"
        )
        name = artist_name(album)
        description = str(album.get("description") or "").strip()
        description_html = f'<p class="muted">{_esc(description)}</p>' if description else ""

        # Lightweight whole-album queue: id/title/src only, so previous,
        # next and automatic advance cross page boundaries without sending
        # every track row as HTML.
        track_data = [{
            "id": int(item["id"]),
            "title": item.get("title") or item.get("file_name") or "未命名曲目",
            "src": f"/web/audio/{int(item['id'])}",
        } for item in queue]
        rows = []
        for page_index, track in enumerate(tracks):
            index = offset + page_index
            title = track.get("title") or track.get("file_name") or "未命名曲目"
            ext = track_extension(track)
            info = " · ".join(x for x in (
                ext.upper() if ext else str(track.get("mime_type") or ""),
                format_tech_metadata(track),
                _size(track.get("size_bytes")),
                str(track.get("file_name") or ""),
            ) if x)
            rows.append(f"""
<button class="track" type="button" data-index="{index}" id="track-{int(track['id'])}">
<span class="num">{index + 1}</span>
<span class="grow"><span class="ellipsis" style="display:block">{_esc(title)}</span>
<span class="muted small file-info">{_esc(info)}</span></span>
<span class="muted">{_esc(_duration(track.get('duration_seconds')))}</span></button>""")

        if tracks:
            # No player here any more: the global bottom player owns the
            # audio element and queue.  This JSON is the whole album's
            # lightweight queue plus which track ?track= asked for.
            album_data = {
                "albumId": album_id,
                "albumTitle": album.get("title") or "未命名专辑",
                "artist": name,
                "initial": initial,
                "tracks": track_data,
            }
            safe_json = (json.dumps(album_data, ensure_ascii=False)
                         .replace("<", "\\u003c").replace(">", "\\u003e")
                         .replace("&", "\\u0026"))
            player = (
                '<script type="application/json" id="album-data">'
                + safe_json + "</script>"
                '<p class="muted small">点一首歌在底部播放器播放；站内返回、翻页、'
                "搜索都不会停，播放器里的“回到专辑”能直接回到这首歌所在页。"
                "手动刷新、关闭标签或退出登录会停。网页直接播 Telegram 原始文件，"
                "不转码；FLAC 能不能播取决于浏览器，iPhone Safari 尚未真机验证，"
                "播不了时请用 foobar2000。</p>"
            )
            track_list = (pagination + '<section class="list">' + "".join(rows)
                          + "</section>" + pagination)
        else:
            player = '<div class="panel">这张专辑还没有扫到曲目。</div>'
            track_list = ""

        body = f"""
<section class="album-head"><div>{cover_html(album, 640)}</div><div>
<h1>{_esc(album.get('title') or '未命名专辑')}</h1>
<p><a href="/artist/{artist_id(name)}">{_esc(name)}</a></p>
<p class="muted">{total_tracks} 首 · {_esc(_duration(album.get('duration_seconds')))}</p>
{description_html}</div></section>
{player}{track_list}"""
        return page(album.get("title") or "专辑", body, payload)

    async def search_page(request):
        payload = require_page(request)
        query = str(request.query.get("q") or "").strip()[:200]
        if not query:
            return page("搜索", '<h1>搜索</h1><div class="panel">在上方输入专辑、艺人或曲目名。</div>', payload)
        found = db.search(query)
        ql = query.casefold()
        matched_artists = [
            (name, items) for name, items in artist_groups().items() if ql in name.casefold()
        ]
        parts = [f"<h1>搜索：{_esc(query)}</h1>"]
        if matched_artists:
            rows = "".join(
                f'<div class="row"><div class="grow"><a href="/artist/{artist_id(name)}">'
                f'<strong>{_esc(name)}</strong></a></div><span class="muted">{len(items)} 张专辑</span></div>'
                for name, items in sorted(matched_artists, key=lambda x: x[0].casefold())
            )
            parts.append(f'<h2>艺人</h2><section class="list">{rows}</section>')
        if found.get("albums"):
            parts.append("<h2>专辑</h2>" + album_grid(found["albums"]))
        if found.get("tracks"):
            rows = []
            for track in found["tracks"]:
                title = track.get("title") or track.get("file_name") or "未命名曲目"
                href = f"/album/{int(track['album_id'])}?track={int(track['id'])}#track-{int(track['id'])}"
                rows.append(
                    f'<div class="row"><div class="grow"><a href="{href}"><strong>{_esc(title)}</strong></a>'
                    f'<div class="muted small">{_esc(track.get("artist") or "未知艺人")} · '
                    f'{_esc(track.get("album_title") or "")}</div></div>'
                    f'<span class="muted">{_esc(_duration(track.get("duration_seconds")))}</span></div>'
                )
            parts.append('<h2>曲目</h2><section class="list">' + "".join(rows) + "</section>")
        if len(parts) == 1:
            parts.append('<div class="panel">没搜到。换个短一点的词再试。</div>')
        return page("搜索", "".join(parts), payload)

    # ---- sync / media -----------------------------------------------------
    async def start_sync(request):
        payload = session(request)
        if payload is None:
            raise web.HTTPFound("/login")
        form = await request.post()
        if not csrf_ok(payload, form):
            return web.Response(status=403, text="请求校验失败，请刷新页面再试。")
        started = sync.start_background("incremental")
        result = "started" if started else "already"
        # Stay on the album page the user was looking at.  The home handler
        # clamps an out-of-range page, and status polling reloads this same
        # URL when sync finishes.
        current = requested_page(form.get("page"))
        target = f"/?sync={result}" if current == 1 else f"/?page={current}&sync={result}"
        raise web.HTTPFound(target)

    async def status(request):
        if session(request) is None:
            return web.json_response({"error": "unauthorized"}, status=401,
                                     headers={"Cache-Control": "no-store"})
        return web.json_response(status_data(), headers={"Cache-Control": "no-store"})

    async def cover(request):
        if session(request) is None:
            return web.Response(status=401, text="请先登录。")
        return await cover_response(request, int(request.match_info["album_id"]))

    async def audio(request):
        if session(request) is None:
            return web.Response(status=401, text="请先登录。")
        return await audio_response(request, int(request.match_info["track_id"]))

    app.router.add_get("/", home)
    app.router.add_route("GET", "/login", login)
    app.router.add_route("POST", "/login", login)
    app.router.add_post("/logout", logout)
    app.router.add_get("/artists", artists_page)
    app.router.add_get(r"/artist/{artist_id:ar-[0-9a-f]{20}}", artist_page)
    app.router.add_get(r"/album/{album_id:\d+}", album_page)
    app.router.add_get("/search", search_page)
    app.router.add_post("/sync", start_sync)
    app.router.add_get("/web/status", status)
    app.router.add_get(r"/web/cover/{album_id:\d+}", cover)
    app.router.add_get(r"/web/audio/{track_id:\d+}", audio)
