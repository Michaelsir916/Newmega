"""Bot commands and the MEGA-link -> channel selection -> job flow."""
import json
import logging
import os
import sqlite3
import time
import uuid

import menu
import picker
from mega import MegaError, find_links
from pyrogram import filters
from pyrogram.errors import MessageNotModified
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sessions import LoginFlow
from utils import esc, human_size, human_time, mask_email, path_sort_key

log = logging.getLogger("handlers")

HELP = """<b>MEGA → Telegram uploader</b>

Send a MEGA file or folder link, pick the channel(s) and press Start.
Everything below is also available as buttons: send /menu.

<b>Jobs</b>
/queue · recent jobs
/status · pipeline, MEGA and session overview
/pause · /resume · stop or continue new downloads
/cancel &lt;job_id&gt; · /retry &lt;job_id&gt;

<b>Channels</b> (admin)
/addchannel &lt;id or @username&gt;
/channels · /delchannel &lt;id&gt; · /setdefault &lt;id&gt;
/setcaption &lt;id&gt; &lt;template&gt;
Template fields: {title} {name} {folder} {size} {part} {se}

<b>MEGA accounts</b> (admin)
/addmega &lt;email&gt; &lt;password&gt; · /accounts · /delmega &lt;id&gt;

<b>Telegram sessions</b> (admin)
/addsession · /sessions · /removesession &lt;id&gt;

<b>Users</b> (admin)
/allow &lt;user_id&gt; · /disallow &lt;user_id&gt;"""


def register(bot, cfg, db, crypto, pool, mega, mgr):
    pending: dict[str, dict] = {}  # link previews waiting for a channel choice
    flows: dict[int, LoginFlow] = {}  # in-progress /addsession logins
    awaiting: dict[int, dict] = {}  # menu prompts waiting for a typed answer

    # ------------------------------------------------------------ filters
    admin = filters.create(lambda _, __, m: bool(m.from_user) and m.from_user.id in cfg.admin_ids, "admin")
    user_ok = filters.create(
        lambda _, __, m: bool(m.from_user) and (m.from_user.id in cfg.admin_ids or db.is_allowed(m.from_user.id)),
        "user_ok",
    )
    in_flow = filters.create(lambda _, __, m: bool(m.from_user) and m.from_user.id in flows, "in_flow")
    private = filters.private

    async def _del(m):
        try:
            await m.delete()
        except Exception:
            pass

    def _int(text):
        try:
            return int(text)
        except (TypeError, ValueError):
            return None

    # --------------------------------------------------------- basic info
    @bot.on_message(filters.command("help") & private & user_ok)
    async def cmd_help(_, m):
        await m.reply_text(HELP)

    @bot.on_message(filters.command(["start", "help", "menu"]) & private & ~user_ok)
    async def cmd_denied(_, m):
        await m.reply_text(f"Not authorised. Ask an admin to /allow your id: <code>{m.from_user.id}</code>")

    @bot.on_message(filters.command("queue") & private & user_ok)
    async def cmd_queue(_, m):
        jobs = db.recent_jobs(8)
        if not jobs:
            return await m.reply_text("No jobs yet. Send a MEGA link.")
        lines = ["<b>Recent jobs</b>"]
        for j in jobs:
            c = db.job_counts(j["id"])
            total = sum(c.values())
            done = c.get("done", 0) + c.get("skipped", 0)
            lines.append(f"#{j['id']} · {j['status']} · {done}/{total} · ❌{c.get('failed', 0)} · {esc((j['title'] or '')[:30])}")
        await m.reply_text("\n".join(lines))

    @bot.on_message(filters.command("status") & private & user_ok)
    async def cmd_status(_, m):
        s = mgr.summary()
        lines = [
            "<b>Pipeline</b>" + (" (paused)" if s["paused"] else ""),
            f"⬇ downloading {s['downloading']} · ⬆ uploading {s['uploading']} · queued for upload {s['waiting_uploads']}",
            f"💾 free disk {human_size(s['disk_free'])}" + (" (LOW)" if s["disk_low"] else ""),
        ]
        if s["quota_wait"] > 0:
            lines.append(f"⏳ MEGA quota used, next slot in {human_time(s['quota_wait'])}")
        lines.append(f"\n<b>Telegram sessions</b> ({s['sessions']})")
        for h in pool.handles.values():
            lines.append(f"• {esc(h.label)}{' ⭐' if h.premium else ''}")
        lines.append("\n<b>MEGA slots</b>")
        for r in mega.slots_overview():
            state = "ready" if not r["wait"] else f"quota, {human_time(r['wait'])}"
            lines.append(f"• {esc(mask_email(r['email']) if r['email'] else 'anonymous')} · {state}")
        await m.reply_text("\n".join(lines))

    @bot.on_message(filters.command("pause") & private & user_ok)
    async def cmd_pause(_, m):
        mgr.pause()
        await m.reply_text("⏸ New downloads paused. Files already downloaded will finish uploading.")

    @bot.on_message(filters.command("resume") & private & user_ok)
    async def cmd_resume(_, m):
        mgr.resume()
        await m.reply_text("▶ Resumed.")

    def _own_job(m, jid):
        job = db.get_job(jid) if jid is not None else None
        if not job:
            return None
        if m.from_user.id in cfg.admin_ids or job["user_id"] == m.from_user.id:
            return job
        return None

    @bot.on_message(filters.command("cancel") & private & user_ok)
    async def cmd_cancel(_, m):
        uid = m.from_user.id
        if awaiting.pop(uid, None) is not None:
            return await m.reply_text("Cancelled.")
        if uid in flows:
            await flows.pop(uid).close()
            return await m.reply_text("Login cancelled.")
        jid = _int(m.command[1]) if len(m.command) > 1 else None
        if not _own_job(m, jid):
            return await m.reply_text("Usage: /cancel &lt;job_id&gt; (your own jobs only)")
        mgr.cancel_job(jid)
        await m.reply_text(f"Job #{jid} cancelled.")

    @bot.on_message(filters.command("retry") & private & user_ok)
    async def cmd_retry(_, m):
        jid = _int(m.command[1]) if len(m.command) > 1 else None
        if not _own_job(m, jid):
            return await m.reply_text("Usage: /retry &lt;job_id&gt;")
        mgr.retry_job(jid)
        await m.reply_text(f"Job #{jid}: failed files re-queued.")

    # -------------------------------------------------------------- users
    @bot.on_message(filters.command("allow") & private & admin)
    async def cmd_allow(_, m):
        uid = _int(m.command[1]) if len(m.command) > 1 else None
        if uid is None:
            return await m.reply_text("Usage: /allow &lt;user_id&gt;")
        db.add_allowed(uid)
        await m.reply_text(f"✅ {uid} may use the bot.")

    @bot.on_message(filters.command("disallow") & private & admin)
    async def cmd_disallow(_, m):
        uid = _int(m.command[1]) if len(m.command) > 1 else None
        if uid is None:
            return await m.reply_text("Usage: /disallow &lt;user_id&gt;")
        db.del_allowed(uid)
        await m.reply_text(f"Removed {uid}.")

    # ----------------------------------------------------------- channels
    @bot.on_message(filters.command("addchannel") & private & admin)
    async def cmd_addchannel(_, m):
        if len(m.command) < 2:
            return await m.reply_text("Usage: /addchannel &lt;-100… id or @username&gt;")
        if not pool.handles:
            return await m.reply_text("No Telegram session is running yet. Set SESSION_STRING or use /addsession.")
        ref = m.command[1]
        ref = int(ref) if ref.lstrip("-").isdigit() else ref
        h = next(iter(pool.handles.values()))
        try:
            chat = await h.client.get_chat(ref)
        except Exception as exc:
            return await m.reply_text(
                f"❌ Could not open that chat: {esc(exc)}\nMake sure the session account has joined the channel.")
        db.add_channel(chat.id, chat.title or str(chat.id))
        lines = [f"✅ Added <b>{esc(chat.title)}</b> (<code>{chat.id}</code>)", "", "Session admin check:"]
        for label, ok in await pool.check_admin(chat.id):
            lines.append(f"{'✅' if ok else '❌ not admin'} {esc(label)}")
        lines.append("\nEvery uploading account needs admin rights with permission to post.")
        await m.reply_text("\n".join(lines))

    @bot.on_message(filters.command("channels") & private & user_ok)
    async def cmd_channels(_, m):
        rows = db.list_channels()
        if not rows:
            return await m.reply_text("No channels yet. Admin: /addchannel")
        lines = ["<b>Channels</b>"]
        for c in rows:
            lines.append(f"{'⭐' if c['is_default'] else '•'} {esc(c['title'])} · <code>{c['chat_id']}</code>\n    caption: <code>{esc(c['caption'])}</code>")
        await m.reply_text("\n".join(lines))

    @bot.on_message(filters.command("delchannel") & private & admin)
    async def cmd_delchannel(_, m):
        cid = _int(m.command[1]) if len(m.command) > 1 else None
        if cid is None or not db.get_channel(cid):
            return await m.reply_text("Usage: /delchannel &lt;id&gt;")
        db.del_channel(cid)
        await m.reply_text("Removed.")

    @bot.on_message(filters.command("setdefault") & private & admin)
    async def cmd_setdefault(_, m):
        cid = _int(m.command[1]) if len(m.command) > 1 else None
        if cid is None or not db.get_channel(cid):
            return await m.reply_text("Usage: /setdefault &lt;id&gt;")
        db.set_default(cid)
        await m.reply_text("Default channel updated.")

    @bot.on_message(filters.command("setcaption") & private & admin)
    async def cmd_setcaption(_, m):
        parts = m.text.split(None, 2)
        cid = _int(parts[1]) if len(parts) > 1 else None
        if cid is None or not db.get_channel(cid) or len(parts) < 3:
            return await m.reply_text(
                "Usage: /setcaption &lt;id&gt; &lt;template&gt;\nFields: {title} {name} {folder} {size} {part} {se}")
        db.set_caption(cid, parts[2])
        await m.reply_text(f"Caption set to: <code>{esc(parts[2])}</code>")

    # ------------------------------------------------------- MEGA accounts
    @bot.on_message(filters.command("addmega") & private & admin)
    async def cmd_addmega(_, m):
        parts = m.text.split(None, 2)
        await _del(m)  # remove the password from the chat
        if len(parts) < 3:
            return await m.reply_text("Usage: /addmega &lt;email&gt; &lt;password&gt;")
        email, password = parts[1], parts[2]
        note = await m.reply_text("Testing MEGA login…")
        ok, msg = await mega.test_login(email, password)
        if not ok:
            return await note.edit_text(f"❌ Login failed: {esc(msg)}")
        try:
            db.add_mega(email, crypto.enc(password))
        except sqlite3.IntegrityError:
            return await note.edit_text("That account is already added.")
        await note.edit_text(f"✅ MEGA account {esc(mask_email(email))} added.")

    @bot.on_message(filters.command(["accounts", "megaaccounts"]) & private & admin)
    async def cmd_accounts(_, m):
        rows = mega.slots_overview()
        if not rows:
            return await m.reply_text("No MEGA slots. Use /addmega or enable USE_ANONYMOUS_MEGA.")
        lines = ["<b>MEGA slots</b>"]
        for r in rows:
            name = esc(mask_email(r["email"])) if r["email"] else "anonymous (server IP)"
            state = "✅ ready" if not r["wait"] else f"⏳ quota used, {human_time(r['wait'])} left"
            used = f" · {human_size(r['bytes'])} downloaded" if r["bytes"] is not None else ""
            lines.append(f"<code>{r['id']}</code> {name} · {state}{used}")
        await m.reply_text("\n".join(lines))

    @bot.on_message(filters.command("delmega") & private & admin)
    async def cmd_delmega(_, m):
        aid = _int(m.command[1]) if len(m.command) > 1 else None
        if not aid:
            return await m.reply_text("Usage: /delmega &lt;id&gt; (see /accounts)")
        db.del_mega(aid)
        await m.reply_text("Removed.")

    # ---------------------------------------------------- Telegram sessions
    @bot.on_message(filters.command("addsession") & private & admin)
    async def cmd_addsession(_, m):
        awaiting.pop(m.from_user.id, None)
        old = flows.pop(m.from_user.id, None)
        if old:
            await old.close()
        flows[m.from_user.id] = LoginFlow(pool, m.from_user.id)
        await m.reply_text(
            "Send the phone number of the account to add, with country code (example <code>+2305xxxxxxx</code>).\n"
            "Use a separate account, not your personal one. /cancel to abort.")

    @bot.on_message(filters.command("sessions") & private & admin)
    async def cmd_sessions(_, m):
        rows = db.list_sessions()
        if not rows:
            return await m.reply_text("No sessions.")
        lines = ["<b>Telegram sessions</b>"]
        for r in rows:
            live = "🟢" if r["id"] in pool.handles else "🔴"
            lines.append(f"{live} <code>{r['id']}</code> {esc(r['label'])}{' ⭐' if r['premium'] else ''} · {human_size(r['bytes_up'])} uploaded")
        await m.reply_text("\n".join(lines))

    @bot.on_message(filters.command("removesession") & private & admin)
    async def cmd_removesession(_, m):
        sid = _int(m.command[1]) if len(m.command) > 1 else None
        if not sid:
            return await m.reply_text("Usage: /removesession &lt;id&gt; (see /sessions)")
        ok = await pool.remove(sid)
        await m.reply_text("Removed." if ok else "No such session.")

    @bot.on_message(private & filters.text & in_flow & ~filters.command(["cancel", "addsession"]), group=-1)
    async def on_flow_text(_, m):
        try:
            await _flow_step(m)
        except Exception as exc:
            log.exception("login flow step failed")
            flows.pop(m.from_user.id, None)
            await m.reply_text(f"❌ Error: {esc(exc)}")
        # Must come last: in Pyrogram this raises, and nothing after it would run.
        m.stop_propagation()

    async def _flow_step(m):
        uid = m.from_user.id
        flow = flows[uid]
        text = m.text.strip()
        try:
            if flow.stage == "phone":
                await flow.submit_phone(text)
                return await m.reply_text(
                    "Code sent to that account on Telegram (or SMS). Send it with spaces between the digits, "
                    "like <code>1 2 3 4 5</code>, so Telegram does not treat it as a leaked code.")
            if flow.stage == "code":
                await _del(m)
                result = await flow.submit_code(text)
                if result is None:
                    return await m.reply_text("This account has 2-step verification. Send its password.")
            else:
                await _del(m)
                result = await flow.submit_password(text)
        except Exception as exc:
            flows.pop(uid, None)
            await flow.close()
            return await m.reply_text(f"❌ Login failed: {esc(exc)}\nStart again with /addsession.")

        flows.pop(uid, None)
        string, me = result
        if any(h.tg_user_id == me.id for h in pool.handles.values()):
            return await m.reply_text("That account is already in the pool.")
        try:
            handle = await pool.add_string(f"{me.username or 'user'}_{me.id}", string)
        except Exception as exc:
            return await m.reply_text(f"❌ Could not start the session: {esc(exc)}")
        lines = [f"✅ Session <b>{esc(handle.label)}</b> added{' (Premium, 4 GB parts)' if handle.premium else ''}."]
        for ch in db.list_channels():
            ok = dict(await pool.check_admin(ch["chat_id"])).get(handle.label)
            lines.append(f"{'✅' if ok else '❌ not admin in'} {esc(ch['title'])}")
        await m.reply_text("\n".join(lines))

    # ----------------------------------------------- link -> job creation
    def _preview(entry) -> str:
        tree = entry.get("tree")
        if tree is None:  # single file link: name and size are only known once the download starts
            lines = [f"🔗 <b>{esc(entry['title'])}</b>", "1 file · size unknown until download"]
        else:
            count, size = tree.totals(entry["sel"])
            head = f"{count} video(s) · {human_size(size)}"
            if entry.get("skipped"):
                head += f" · {entry['skipped']} non-video file(s) ignored"
            lines = [f"🔗 <b>{esc(entry['title'])}</b>", head]
            groups = tree.group_summary(entry["sel"])
            for name, n, gsize in groups[:8]:
                lines.append(f"• {esc(name[-45:])}: {n} video(s), {human_size(gsize)}")
            if len(groups) > 8:
                lines.append(f"… and {len(groups) - 8} more folders")
            if tree.has_subdirs:
                lines.append(f"📁 Folder headers in the channel: {'ON' if entry['headers'] else 'OFF'}")
        lines.append("\nChoose the destination channel(s):")
        return "\n".join(lines)

    def _keyboard(token):
        entry = pending[token]
        rows = []
        for ch in db.list_channels():
            mark = "✅" if ch["chat_id"] in entry["selected"] else "⬜"
            rows.append([InlineKeyboardButton(f"{mark} {ch['title'][:30]}", callback_data=f"t:{token}:{ch['chat_id']}")])
        tree = entry.get("tree")
        if tree is not None and tree.has_subdirs:
            on = entry["headers"]
            rows.append([InlineKeyboardButton(f"📁 Folder headers: {'ON ✅' if on else 'OFF ⬜'}",
                                              callback_data=f"h:{token}")])
        rows.append([InlineKeyboardButton("▶ Start", callback_data=f"go:{token}"),
                     InlineKeyboardButton("✖ Cancel", callback_data=f"no:{token}")])
        if tree is not None and tree.has_subdirs:
            rows.append([InlineKeyboardButton("⬅ Back to folders", callback_data=f"bk:{token}")])
        return InlineKeyboardMarkup(rows)

    async def _edit_view(message, text, markup):
        try:
            await message.edit_text(text, reply_markup=markup)
        except MessageNotModified:
            pass

    @bot.on_message(private & filters.text & user_ok & ~filters.regex(r"^/") & filters.regex(r"mega\.(nz|io|co\.nz)/"))
    async def on_links(_, m):
        links = find_links(m.text)
        if not links:
            return await m.reply_text("That is not a complete MEGA link. It must include the key after # or !.")
        if not db.list_channels():
            return await m.reply_text("No channels configured yet. Admin: /addchannel")
        for stale in [t for t, e in pending.items() if time.time() - e["created"] > 1800]:
            pending.pop(stale, None)
        default = db.default_channel()
        for link in links[:5]:
            note = await m.reply_text("🔎 Scanning link…")
            try:
                files = await mega.scan(link)
            except MegaError as exc:
                await note.edit_text(f"❌ {esc(exc)}")
                continue
            except Exception as exc:
                log.exception("scan failed")
                await note.edit_text(f"❌ Unexpected error: {esc(exc)}")
                continue

            is_folder = "#F!" in link
            skipped, tree = 0, None
            if is_folder:  # only videos are uploaded; texts, images, subtitles... are ignored
                videos = [f for f in files if picker.is_video(f.name)]
                skipped = len(files) - len(videos)
                if not videos:
                    await note.edit_text(f"❌ No video files in this folder ({len(files)} other file(s) found).")
                    continue
                files = videos
            files.sort(key=lambda f: path_sort_key(f.path or f.name))
            if is_folder:
                tree = picker.Tree(files)
            token = uuid.uuid4().hex[:8]
            entry = {
                "token": token, "user": m.from_user.id, "link": link, "files": files,
                "title": tree.root_name if tree else "Single file", "tree": tree,
                "sel": set(range(len(files))), "skipped": skipped,
                "stage": "pick" if tree and tree.has_subdirs else "chan",
                "headers": bool(tree and tree.has_subdirs), "view": {"dir": 0, "page": 0},
                "selected": {default["chat_id"]} if default else set(), "created": time.time(),
                "chat_id": note.chat.id, "msg_id": note.id,
            }
            pending[token] = entry
            if entry["stage"] == "pick":
                text, markup = picker.render(entry)
            else:
                text, markup = _preview(entry), _keyboard(token)
            await note.edit_text(text, reply_markup=markup)

    # ---- typed words filter the folder picker ("Season 2", "-Extras")
    def _picking_entry(uid):
        mine = [e for e in pending.values() if e["user"] == uid and e["stage"] == "pick"]
        return max(mine, key=lambda e: e["created"]) if mine else None

    picking = filters.create(lambda _, __, m: bool(m.from_user) and _picking_entry(m.from_user.id) is not None,
                             "picking")

    @bot.on_message(private & filters.text & user_ok & picking & ~filters.regex(r"^/")
                    & ~filters.regex(r"mega\.(nz|io|co\.nz)/"))
    async def on_keyword(_, m):
        entry = _picking_entry(m.from_user.id)
        if entry is None:
            return
        result = entry["tree"].apply_keywords(m.text)
        await _del(m)
        if not result:
            return await m.reply_text(f"Nothing matches “{esc(m.text[:40])}”. Your selection is unchanged.")
        entry["sel"] = result
        entry["view"] = {"dir": 0, "page": 0}
        entry["created"] = time.time()
        text, markup = picker.render(entry)
        try:
            await bot.edit_message_text(entry["chat_id"], entry["msg_id"], text, reply_markup=markup)
        except MessageNotModified:
            pass

    @bot.on_callback_query(user_ok & filters.regex(r"^(t|go|no|cancel|retry|p|h|bk):"))
    async def on_callback(_, q):
        action, _, rest = q.data.partition(":")
        uid = q.from_user.id

        if action in ("cancel", "retry"):
            jid = _int(rest)
            job = db.get_job(jid) if jid else None
            if not job or (uid not in cfg.admin_ids and job["user_id"] != uid):
                return await q.answer("Not your job.", show_alert=True)
            if action == "cancel":
                mgr.cancel_job(jid)
                await q.answer("Cancelled")
                return await q.message.edit_text(f"Job #{jid} cancelled.")
            mgr.retry_job(jid)
            return await q.answer("Failed files re-queued")

        token, _, extra = rest.partition(":")
        entry = pending.get(token)
        if not entry or entry["user"] != uid:
            return await q.answer("This selection expired. Send the link again.", show_alert=True)
        entry["created"] = time.time()

        if action == "p":  # folder picker
            tree = entry.get("tree")
            if tree is None:
                return await q.answer()
            cmd, _, arg = extra.partition(":")
            num = _int(arg)
            sel, view = entry["sel"], entry["view"]
            valid = num is not None and 0 <= num < len(tree.dirs)
            if cmd == "t" and valid:
                tree.toggle(num, sel)
            elif cmd == "f" and valid:
                tree.toggle_direct(num, sel)
            elif cmd == "o" and valid:
                view.update(dir=num, page=0)
            elif cmd == "u":
                view.update(dir=tree.parent[view["dir"]] or 0, page=0)
            elif cmd == "pg" and num is not None:
                view["page"] = max(0, num)
            elif cmd == "all":
                sel.update(range(len(tree.files)))
            elif cmd == "none":
                sel.clear()
            elif cmd == "next":
                if not sel:
                    return await q.answer("Tick at least one folder first.", show_alert=True)
                entry["stage"] = "chan"
                await q.answer()
                return await _edit_view(q.message, _preview(entry), _keyboard(token))
            await q.answer()
            text, markup = picker.render(entry)
            return await _edit_view(q.message, text, markup)
        if action == "h":
            entry["headers"] = not entry["headers"]
            await q.answer()
            return await _edit_view(q.message, _preview(entry), _keyboard(token))
        if action == "bk":
            await q.answer()
            if entry.get("tree") is None:
                return
            entry["stage"] = "pick"
            text, markup = picker.render(entry)
            return await _edit_view(q.message, text, markup)
        if action == "t":
            cid = _int(extra)
            if db.get_channel(cid):
                entry["selected"] ^= {cid}
            await q.answer()
            return await q.message.edit_reply_markup(_keyboard(token))
        if action == "no":
            pending.pop(token, None)
            await q.answer()
            return await q.message.edit_text("Cancelled.")
        if action == "go":
            if not entry["selected"]:
                return await q.answer("Select at least one channel.", show_alert=True)
            tree = entry.get("tree")
            if tree is not None:
                rows = tree.job_files(entry["sel"])
            else:
                rows = [{"handle": f.handle, "path": f.path, "name": f.name, "size": f.size}
                        for f in entry["files"]]
            if not rows:
                return await q.answer("Nothing selected.", show_alert=True)
            pending.pop(token, None)
            headers = int(bool(tree is not None and tree.has_subdirs and entry["headers"]))
            jid = db.add_job(uid, entry["link"], entry["title"], json.dumps(sorted(entry["selected"])),
                             q.message.chat.id, q.message.id, headers=headers)
            db.add_files(jid, rows)
            await q.answer("Started")
            await q.message.edit_text(f"📦 Job #{jid} queued with {len(rows)} file(s). Progress appears here.")

    menu.register_menu(bot, cfg, db, crypto, pool, mega, mgr, flows, awaiting, user_ok, HELP)
