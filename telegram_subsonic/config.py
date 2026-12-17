from __future__ import annotations

import json
import os
from urllib.parse import unquote, urlparse
from dataclasses import dataclass
from pathlib import Path

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


@dataclass
class Config:
    api_id: int = 0
    api_hash: str = ""
    host: str = "127.0.0.1"
    port: int = 4533
    password: str = ""
    subsonic_username: str = "chen"
    data_dir: Path = Path("data")
    max_streams: int = 4
    session_name: str = "telegram_music_site_session"
    auto_sync_on_empty: bool = True
    proxy: str = ""

    @property
    def is_local(self) -> bool:
        return self.host in LOCAL_HOSTS

    def validate(self, require_telegram: bool = True) -> None:
        if require_telegram and (not self.api_id or not self.api_hash):
            raise SystemExit(
                "config.json 里 api_id / api_hash 还没填。照 README 填好再运行；"
                "这两个值只留在你自己的机器上，不要发给任何人。"
            )
        if not self.subsonic_username.strip():
            raise SystemExit("config.json 里 subsonic_username 不能为空。")
        if not self.is_local and len(self.password) < 12:
            raise SystemExit(
                f"拒绝启动：host={self.host!r} 不是本机地址，subsonic_password 至少要 12 个字符。"
                "请设置一个长密码，或把 host 改回 127.0.0.1。"
            )
        if not (1 <= int(self.port) <= 65535):
            raise SystemExit("port 必须在 1 到 65535 之间。")
        if int(self.max_streams) < 1:
            raise SystemExit("max_streams 至少为 1。")
        parse_proxy_url(self.proxy)



def parse_proxy_url(value: str) -> dict | None:
    """Turn socks5://user:pass@host:port / http://host:port into Telethon's dict.

    Empty string means direct connection. socks5h = resolve DNS at the proxy.
    """
    value = (value or "").strip()
    if not value:
        return None
    parsed = urlparse(value if "://" in value else f"socks5://{value}")
    scheme = parsed.scheme.lower()
    if scheme not in {"socks5", "socks5h", "socks4", "http"}:
        raise SystemExit(f"proxy 协议不支持：{scheme}。请用 socks5://、socks5h://、socks4:// 或 http://。")
    if not parsed.hostname or not parsed.port:
        raise SystemExit("proxy 格式不对。例子：socks5://127.0.0.1:7890 或 http://127.0.0.1:7890")
    proxy = {
        "proxy_type": "socks5" if scheme in {"socks5", "socks5h"} else scheme,
        "addr": parsed.hostname,
        "port": int(parsed.port),
        "rdns": scheme == "socks5h",
    }
    if parsed.username:
        proxy["username"] = unquote(parsed.username)
    if parsed.password:
        proxy["password"] = unquote(parsed.password)
    return proxy


def proxy_from_env() -> str:
    for name in ("TELEGRAM_PROXY", "ALL_PROXY", "all_proxy", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""

def load_config(path: str | Path, app_dir: str | Path | None = None) -> Config:
    path = Path(path).expanduser()
    if not path.exists():
        raise SystemExit(
            f"找不到配置文件：{path}\n请先把 config.example.json 复制成 config.json 并填写。"
        )
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise SystemExit("config.json 顶层必须是 JSON 对象。")

    base = Path(app_dir) if app_dir else path.resolve().parent
    data_dir = Path(str(raw.get("data_dir") or "data")).expanduser()
    if not data_dir.is_absolute():
        data_dir = base / data_dir

    cfg = Config(
        api_id=int(str(raw.get("api_id") or 0).strip() or 0),
        api_hash=str(raw.get("api_hash") or ""),
        # Accept the old prototype's web_host / web_port / web_token names too.
        host=str(raw.get("host") or raw.get("web_host") or "127.0.0.1"),
        port=int(raw.get("port") or raw.get("web_port") or 4533),
        password=str(
            raw.get("subsonic_password") or raw.get("password") or raw.get("access_password") or raw.get("web_token") or ""
        ),
        subsonic_username=str(raw.get("subsonic_username") or raw.get("username") or "chen"),
        data_dir=data_dir,
        max_streams=int(raw.get("max_streams") or 4),
        session_name=str(raw.get("session_name") or "telegram_music_site_session"),
        auto_sync_on_empty=bool(raw.get("auto_sync_on_empty", True)),
        proxy=str(raw.get("proxy") or proxy_from_env()),
    )
    return cfg
