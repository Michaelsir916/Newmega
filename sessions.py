"""Telegram user-session pool (MTProto uploaders) and the in-bot login flow for adding more sessions."""
import logging
from dataclasses import dataclass, field

from pyrogram import Client
from pyrogram.enums import ChatMemberStatus
from pyrogram.errors import SessionPasswordNeeded

log = logging.getLogger("sessions")


@dataclass
class Handle:
    id: int
    label: str
    client: Client
    premium: bool = False
    username: str = ""
    tg_user_id: int = 0
    tasks: list = field(default_factory=list)


class SessionPool:
    def __init__(self, cfg, db, crypto):
        self.cfg, self.db, self.crypto = cfg, db, crypto
        self.handles: dict[int, Handle] = {}
        self.on_added = None  # callback(handle)
        self.on_removed = None  # async callback(handle)

    def _new_client(self, name, session_string=None):
        return Client(
            name,
            api_id=self.cfg.api_id,
            api_hash=self.cfg.api_hash,
            session_string=session_string,
            in_memory=True,
            no_updates=True,
            max_concurrent_transmissions=self.cfg.max_concurrent_transmissions,
        )

    async def start(self):
        if self.cfg.first_session and not self.db.get_session_by_label("primary"):
            self.db.add_session("primary", self.crypto.enc(self.cfg.first_session))
        for row in self.db.list_sessions():
            try:
                await self._start_row(row)
            except Exception:
                log.exception("Could not start session %s (%s)", row["id"], row["label"])

    async def _start_row(self, row) -> Handle:
        client = self._new_client(f"user_{row['id']}", self.crypto.dec(row["session_enc"]))
        await client.start()
        me = await client.get_me()
        premium = bool(getattr(me, "is_premium", False))
        self.db.update_session_info(row["id"], me.id, me.username or "", premium)
        handle = Handle(row["id"], row["label"], client, premium, me.username or "", me.id)
        await self.warm(handle)
        self.handles[row["id"]] = handle
        log.info("Session %s ready (@%s, premium=%s)", handle.label, handle.username, premium)
        if self.on_added:
            self.on_added(handle)
        return handle

    async def warm(self, handle: Handle):
        """Fill the peer cache. In-memory sessions forget channels on restart, which would
        make sends fail with PeerIdInvalid, so we walk the dialogs once."""
        try:
            async for _ in handle.client.get_dialogs():
                pass
        except Exception as exc:
            log.warning("Dialog warm-up failed for %s: %s", handle.label, exc)

    async def warm_all(self):
        for h in list(self.handles.values()):
            await self.warm(h)

    async def add_string(self, label: str, session_string: str) -> Handle:
        sid = self.db.add_session(label, self.crypto.enc(session_string))
        try:
            return await self._start_row(self.db.get_session(sid))
        except Exception:
            self.db.del_session(sid)
            raise

    async def remove(self, sid: int) -> bool:
        handle = self.handles.pop(sid, None)
        if handle:
            if self.on_removed:
                await self.on_removed(handle)
            try:
                await handle.client.stop()
            except Exception:
                pass
        existed = self.db.get_session(sid) is not None
        self.db.del_session(sid)
        return bool(handle) or existed

    async def stop(self):
        for h in list(self.handles.values()):
            try:
                await h.client.stop()
            except Exception:
                pass

    async def check_admin(self, chat_id: int):
        """[(label, is_admin)] for every running session."""
        out = []
        for h in self.handles.values():
            try:
                member = await h.client.get_chat_member(chat_id, "me")
                ok = member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
            except Exception:
                ok = False
            out.append((h.label, ok))
        return out


class LoginFlow:
    """Phone -> code -> (optional 2FA password) -> session string, driven by chat messages."""

    def __init__(self, pool: SessionPool, user_id: int):
        self.pool = pool
        self.user_id = user_id
        self.client = None
        self.phone = ""
        self.code_hash = ""
        self.stage = "phone"

    async def submit_phone(self, phone: str):
        self.phone = phone.strip().replace(" ", "")
        self.client = self.pool._new_client(f"login_{self.user_id}")
        await self.client.connect()
        sent = await self.client.send_code(self.phone)
        self.code_hash = sent.phone_code_hash
        self.stage = "code"

    async def submit_code(self, text: str):
        """Returns (session_string, me) or None when a 2FA password is required."""
        code = "".join(ch for ch in text if ch.isdigit())
        try:
            await self.client.sign_in(self.phone, self.code_hash, code)
        except SessionPasswordNeeded:
            self.stage = "password"
            return None
        return await self._export()

    async def submit_password(self, password: str):
        await self.client.check_password(password)
        return await self._export()

    async def _export(self):
        string = await self.client.export_session_string()
        me = await self.client.get_me()
        await self.close()
        return string, me

    async def close(self):
        if self.client is not None:
            try:
                await self.client.disconnect()
            except Exception:
                pass
            self.client = None
