#!/usr/bin/env python3
"""Personal Telegram Subsonic-compatible music server.

Run:  python app.py
First run logs in to Telegram in this terminal and scans your own private
broadcast channels. Audio stays in Telegram; SQLite/covers stay in data/.
"""
from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from aiohttp import web

from telegram_subsonic.config import load_config, parse_proxy_url
from telegram_subsonic.db import Database
from telegram_subsonic.sync import SyncService
from telegram_subsonic.telegram_adapter import TelethonAdapter
from telegram_subsonic.server import create_app

APP_DIR = Path(__file__).resolve().parent


async def main_async(args) -> None:
    config = load_config(args.config, app_dir=APP_DIR)
    config.validate()
    config.data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(config.data_dir / "music.db")
    proxy = parse_proxy_url(config.proxy)
    telegram = TelethonAdapter(
        config.api_id,
        config.api_hash,
        config.data_dir / "session" / config.session_name,
        proxy=proxy,
    )
    if proxy:
        print(f"Telegram 走代理：{proxy['proxy_type']}://{proxy['addr']}:{proxy['port']}")
    print("正在连接 Telegram。第一次运行会在这里让你输入手机号、验证码和二步验证（如有）。")
    await telegram.start()
    sync = SyncService(db, telegram, config.data_dir)
    try:
        if args.sync or args.reconcile:
            state = await sync.run("full" if args.reconcile else "incremental")
            print(state.get("message") or state)
            return

        app = create_app(config, db, telegram, sync)
        runner = web.AppRunner(app, access_log=None)  # our middleware logs paths only, never auth query
        await runner.setup()
        site = web.TCPSite(runner, config.host, config.port)
        await site.start()
        print(f"Subsonic 服务器已启动：http://{config.host}:{config.port}/ （浏览器和 foo_navidrome 都用这个地址，用户名 {config.subsonic_username}）")
        # Pre-load Telegram channel entities in the background: otherwise
        # the first play after a restart pays for a full dialog scan and a
        # proxy/player may give up before the first byte.
        async def _warm():
            try:
                await telegram.warm_up()
            except Exception as exc:  # first real request will retry
                print(f"Telegram 预热失败（首次播放时会重试）：{exc}")

        warm_task = asyncio.create_task(_warm())
        if config.auto_sync_on_empty and db.channel_count() == 0:
            print("数据库是空的，正在后台做第一次完整扫描；foo_navidrome 的扫描状态能看进度。")
            sync.start_background("full")
        print("Ctrl+C 停止。")
        try:
            await asyncio.Event().wait()
        finally:
            warm_task.cancel()
            await runner.cleanup()
    finally:
        await sync.tech_metadata.close()
        await telegram.close()
        db.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="个人 Telegram Subsonic 服务器")
    parser.add_argument("--config", default=str(APP_DIR / "config.json"), help="config.json 路径")
    parser.add_argument("--sync", action="store_true", help="只同步新消息，然后退出")
    parser.add_argument("--reconcile", action="store_true", help="完整核对（包括删除），然后退出")
    args = parser.parse_args()
    try:
        asyncio.run(main_async(args))
    except KeyboardInterrupt:
        print("已停止。")


if __name__ == "__main__":
    main()
