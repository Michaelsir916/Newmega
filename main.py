"""Entry point: wires the bot, session pool, MEGA pool and pipeline together."""
import asyncio
import logging

import config
import handlers
from crypto import Crypto
from db import DB
from manager import Manager
from mega import MegaPool
from pyrogram import Client, idle
from pyrogram.enums import ParseMode
from sessions import SessionPool


async def main():
    cfg = config.load()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("pyrogram").setLevel(logging.WARNING)
    log = logging.getLogger("main")

    crypto = Crypto(cfg.encryption_key)
    db = DB(cfg.db_path)
    bot = Client(
        "bot",
        api_id=cfg.api_id,
        api_hash=cfg.api_hash,
        bot_token=cfg.bot_token,
        workdir=cfg.data_dir,
        parse_mode=ParseMode.HTML,
    )
    pool = SessionPool(cfg, db, crypto)
    mega = MegaPool(cfg, db, crypto)
    mgr = Manager(cfg, db, pool, mega, bot)
    handlers.register(bot, cfg, db, crypto, pool, mega, mgr)

    await bot.start()
    await pool.start()
    await mgr.start()
    # Wire runtime callbacks only now: mgr.start() already spawned workers for the sessions above.
    pool.on_added = mgr.add_handle
    pool.on_removed = mgr.remove_handle

    if not pool.handles:
        log.warning("No Telegram session is running. Set SESSION_STRING or use /addsession in the bot.")
    me = await bot.get_me()
    log.info("Bot @%s is up with %d upload session(s)", me.username, len(pool.handles))

    await idle()

    log.info("Shutting down")
    await mgr.stop()
    await pool.stop()
    await bot.stop()


if __name__ == "__main__":
    asyncio.run(main())
