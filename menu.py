"""Button menu: every feature reachable with taps. Typed input is only asked when it cannot be avoided
(a channel id, an e-mail, a caption template)."""
import logging
import sqlite3

from pyrogram import filters
from pyrogram.errors import MessageNotModified
from pyrogram.types import InlineKeyboardButton as Btn
from pyrogram.types import InlineKeyboardMarkup
from sessions import LoginFlow
from utils import esc, human_size, human_time, mask_email

log = logging.getLogger("menu")

ADMIN_ACTIONS = {"chans", "chan", "addch", "capch", "chdef", "chdel", "chdelok",
                 "megas", "mega", "addmega", "megadel", "megadelok",
                 "sess", "sessn", "addsess", "sessdel", "sessdelok",
                 "users", "adduser", "userdel"}
STATUS_ICON = {"running": "▶", "done": "✅", "done_errors": "⚠", "cancelled": "✖"}
CAPTION_HELP = "Fields: {title} {name} {folder} {size} {part} {se}"


def kb(*rows):
    return InlineKeyboardMarkup([[Btn(t, callback_data=d) for t, d in row] for row in rows])


def register_menu(bot, cfg, db, crypto, pool, mega, mgr, flows, awaiting, user_ok, help_text):
    private = filters.private
    BACK = ("⬅ Menu", "m:main")

    # ================================================================ screens
    def s_main(uid, _arg=""):
        s = mgr.summary()
        state = "⏸ paused" if s["paused"] else "▶ running"
        text = (f"<b>MEGA → Telegram uploader</b>\n{state} · ⬇ {s['downloading']} · ⬆ {s['uploading']} "
                f"· waiting {s['waiting_uploads']}\nSessions: {s['sessions']}")
        rows = [
            [("📥 New download", "m:new")],
            [("📊 Status", "m:status"), ("📋 Queue", "m:queue")],
            [("▶ Resume downloads", "m:resume") if s["paused"] else ("⏸ Pause downloads", "m:pause")],
        ]
        if uid in cfg.admin_ids:
            rows += [[("📣 Channels", "m:chans"), ("☁ MEGA accounts", "m:megas")],
                     [("📱 Sessions", "m:sess"), ("👥 Users", "m:users")]]
        rows.append([("❓ Help", "m:help")])
        return text, kb(*rows)

    def s_new(uid, _arg=""):
        text = "📥 <b>New download</b>\nSend me a MEGA file or folder link in this chat. I scan it, you pick the channel(s) and press Start."
        rows = []
        if not db.list_channels():
            text += "\n\n⚠ No channel is set up yet."
            if uid in cfg.admin_ids:
                rows.append([("➕ Add a channel", "m:addch")])
        rows.append([BACK])
        return text, kb(*rows)

    def s_help(uid, _arg=""):
        return help_text, kb([BACK])

    def s_status(uid, _arg=""):
        s = mgr.summary()
        lines = ["<b>Pipeline</b>" + (" (paused)" if s["paused"] else ""),
                 f"⬇ {s['downloading']} downloading · ⬆ {s['uploading']} uploading · {s['waiting_uploads']} waiting",
                 f"💾 free disk {human_size(s['disk_free'])}" + (" (LOW)" if s["disk_low"] else "")]
        if s["quota_wait"] > 0:
            lines.append(f"⏳ MEGA quota used, next slot in {human_time(s['quota_wait'])}")
        lines.append(f"\n<b>Telegram sessions</b> ({s['sessions']})")
        lines += [f"• {esc(h.label)}{' ⭐' if h.premium else ''}" for h in pool.handles.values()]
        lines.append("\n<b>MEGA slots</b>")
        for r in mega.slots_overview():
            state = "ready" if not r["wait"] else f"quota, {human_time(r['wait'])}"
            lines.append(f"• {esc(mask_email(r['email']) if r['email'] else 'anonymous')} · {state}")
        return "\n".join(lines), kb([("🔄 Refresh", "m:status")], [BACK])

    def s_queue(uid, _arg=""):
        jobs = db.recent_jobs(8)
        if not jobs:
            return "No jobs yet. Send a MEGA link.", kb([BACK])
        rows = []
        for j in jobs:
            c = db.job_counts(j["id"])
            done = c.get("done", 0) + c.get("skipped", 0)
            label = f"{STATUS_ICON.get(j['status'], '•')} #{j['id']} {(j['title'] or '')[:18]} {done}/{sum(c.values())}"
            rows.append([(label, f"m:job:{j['id']}")])
        rows.append([("🔄 Refresh", "m:queue"), BACK])
        return "<b>Recent jobs</b>\nTap a job for details.", kb(*rows)

    def s_job(uid, arg):
        job = db.get_job(int(arg)) if arg.isdigit() else None
        if not job:
            return "Job not found.", kb([("⬅ Queue", "m:queue")])
        c = db.job_counts(job["id"])
        running = job["status"] == "running"
        text = mgr.render(job, c, final=not running)
        if not running:
            text += f"\n\nStatus: {job['status']}"
        row = []
        if running:
            row.append(("✖ Cancel job", f"m:jobcancel:{job['id']}"))
        if c.get("failed"):
            row.append(("🔁 Retry failed", f"m:jobretry:{job['id']}"))
        rows = ([row] if row else []) + [[("🔄 Refresh", f"m:job:{job['id']}"), ("⬅ Queue", "m:queue")]]
        return text, kb(*rows)

    # ---- channels
    def s_chans(uid, _arg=""):
        rows = [[(f"{'⭐' if c['is_default'] else '•'} {c['title'][:30]}", f"m:chan:{c['chat_id']}")]
                for c in db.list_channels()]
        rows += [[("➕ Add channel", "m:addch")], [BACK]]
        return "<b>Channels</b>\n⭐ = default. Tap one to manage it.", kb(*rows)

    def s_chan(uid, arg):
        ch = db.get_channel(int(arg)) if arg.lstrip("-").isdigit() else None
        if not ch:
            return "Channel not found.", kb([("⬅ Channels", "m:chans")])
        text = (f"<b>{esc(ch['title'])}</b>\n<code>{ch['chat_id']}</code>"
                f"{' · default' if ch['is_default'] else ''}\nCaption: <code>{esc(ch['caption'])}</code>")
        rows = []
        if not ch["is_default"]:
            rows.append([("⭐ Make default", f"m:chdef:{ch['chat_id']}")])
        rows += [[("✏ Edit caption", f"m:capch:{ch['chat_id']}")],
                 [("🗑 Remove", f"m:chdel:{ch['chat_id']}")], [("⬅ Channels", "m:chans")]]
        return text, kb(*rows)

    def s_chdel(uid, arg):
        ch = db.get_channel(int(arg))
        name = esc(ch["title"]) if ch else arg
        return f"Remove <b>{name}</b> from the bot? (The channel itself is not touched.)", kb(
            [("✅ Yes, remove", f"m:chdelok:{arg}"), ("✖ No", f"m:chan:{arg}")])

    # ---- MEGA accounts
    def s_megas(uid, _arg=""):
        lines = ["<b>MEGA slots</b>"]
        for r in mega.slots_overview():
            name = esc(mask_email(r["email"])) if r["email"] else "anonymous (server IP)"
            state = "✅ ready" if not r["wait"] else f"⏳ {human_time(r['wait'])} left"
            used = f" · {human_size(r['bytes'])}" if r["bytes"] is not None else ""
            lines.append(f"• {name} · {state}{used}")
        rows = [[(f"☁ {mask_email(a['email'])}", f"m:mega:{a['id']}")] for a in db.list_mega()]
        rows += [[("➕ Add account", "m:addmega")], [BACK]]
        return "\n".join(lines), kb(*rows)

    def s_mega(uid, arg):
        acc = next((a for a in db.list_mega() if str(a["id"]) == arg), None)
        if not acc:
            return "Account not found.", kb([("⬅ MEGA accounts", "m:megas")])
        return (f"☁ <b>{esc(mask_email(acc['email']))}</b>\nDownloaded: {human_size(acc['bytes_down'])}",
                kb([("🗑 Remove", f"m:megadel:{arg}")], [("⬅ MEGA accounts", "m:megas")]))

    def s_megadel(uid, arg):
        return "Remove this MEGA account?", kb([("✅ Yes, remove", f"m:megadelok:{arg}"), ("✖ No", f"m:mega:{arg}")])

    # ---- Telegram sessions
    def s_sess(uid, _arg=""):
        rows = [[(f"{'🟢' if r['id'] in pool.handles else '🔴'} {r['label'][:24]}{' ⭐' if r['premium'] else ''}",
                  f"m:sessn:{r['id']}")] for r in db.list_sessions()]
        rows += [[("➕ Add session", "m:addsess")], [BACK]]
        return ("<b>Telegram upload sessions</b>\nMore sessions = faster uploads and fewer FloodWaits. "
                "Each one must be admin in your channels."), kb(*rows)

    def s_sessn(uid, arg):
        r = db.get_session(int(arg)) if arg.isdigit() else None
        if not r:
            return "Session not found.", kb([("⬅ Sessions", "m:sess")])
        live = "running" if r["id"] in pool.handles else "stopped"
        return (f"<b>{esc(r['label'])}</b>{' ⭐ Premium' if r['premium'] else ''}\n{live} · "
                f"{human_size(r['bytes_up'])} uploaded",
                kb([("🗑 Remove", f"m:sessdel:{arg}")], [("⬅ Sessions", "m:sess")]))

    def s_sessdel(uid, arg):
        return "Remove this session from the bot?", kb([("✅ Yes, remove", f"m:sessdelok:{arg}"), ("✖ No", f"m:sessn:{arg}")])

    # ---- users
    def s_users(uid, _arg=""):
        allowed = db.list_allowed()
        text = "<b>Users</b>\nAdmins: " + ", ".join(f"<code>{a}</code>" for a in cfg.admin_ids)
        text += "\nAllowed: " + (", ".join(f"<code>{a}</code>" for a in allowed) if allowed else "none")
        rows = [[(f"🗑 {a}", f"m:userdel:{a}")] for a in allowed] + [[("➕ Allow a user", "m:adduser")], [BACK]]
        return text, kb(*rows)

    screens = {
        "main": s_main, "new": s_new, "help": s_help, "status": s_status, "queue": s_queue, "job": s_job,
        "chans": s_chans, "chan": s_chan, "chdel": s_chdel,
        "megas": s_megas, "mega": s_mega, "megadel": s_megadel,
        "sess": s_sess, "sessn": s_sessn, "sessdel": s_sessdel, "users": s_users,
    }

    async def show(q, text, markup):
        try:
            await q.message.edit_text(text, reply_markup=markup)
        except MessageNotModified:
            pass

    async def clear_inputs(uid):
        awaiting.pop(uid, None)
        flow = flows.pop(uid, None)
        if flow:
            await flow.close()

    # ================================================================ handlers
    @bot.on_message(filters.command(["start", "menu"]) & private & user_ok)
    async def cmd_menu(_, m):
        await clear_inputs(m.from_user.id)
        text, markup = s_main(m.from_user.id)
        await m.reply_text(text, reply_markup=markup)

    @bot.on_callback_query(user_ok & filters.regex(r"^m:"))
    async def on_menu(_, q):
        uid = q.from_user.id
        parts = q.data.split(":", 2)
        action = parts[1] if len(parts) > 1 else "main"
        arg = parts[2] if len(parts) > 2 else ""
        if action in ADMIN_ACTIONS and uid not in cfg.admin_ids:
            return await q.answer("Admins only.", show_alert=True)

        toast, view = "", (action, arg)
        try:
            if action == "pause":
                mgr.pause(); view = ("main", "")
            elif action == "resume":
                mgr.resume(); view = ("main", "")
            elif action == "chdef":
                db.set_default(int(arg)); view, toast = ("chan", arg), "Default channel set"
            elif action == "chdelok":
                db.del_channel(int(arg)); view, toast = ("chans", ""), "Removed"
            elif action == "megadelok":
                db.del_mega(int(arg)); view, toast = ("megas", ""), "Removed"
            elif action == "sessdelok":
                await pool.remove(int(arg)); view, toast = ("sess", ""), "Removed"
            elif action == "userdel":
                db.del_allowed(int(arg)); view, toast = ("users", ""), "Removed"
            elif action in ("jobcancel", "jobretry"):
                job = db.get_job(int(arg))
                if not job or (uid not in cfg.admin_ids and job["user_id"] != uid):
                    return await q.answer("Not your job.", show_alert=True)
                if action == "jobcancel":
                    mgr.cancel_job(job["id"]); toast = "Job cancelled"
                else:
                    mgr.retry_job(job["id"]); toast = "Failed files re-queued"
                view = ("job", arg)
            elif action == "cancelinput":
                await clear_inputs(uid); view = ("main", "")
            elif action in ("addch", "capch", "addmega", "adduser", "addsess"):
                await clear_inputs(uid)
                if action == "addch":
                    awaiting[uid] = {"kind": "addch"}
                    prompt = ("Send the channel id (like <code>-1001234567890</code>) or its @username.\n"
                              "The upload account must already be in the channel as admin.")
                elif action == "capch":
                    awaiting[uid] = {"kind": "capch", "chat_id": int(arg)}
                    prompt = f"Send the new caption template.\n{esc(CAPTION_HELP)}\nExample: <code>🎬 {{title}} · {{size}}</code>"
                elif action == "addmega":
                    awaiting[uid] = {"kind": "addmega", "stage": "email"}
                    prompt = "Send the MEGA account e-mail."
                elif action == "adduser":
                    awaiting[uid] = {"kind": "adduser"}
                    prompt = "Send the numeric Telegram id of the user to allow (they can read it from the bot's /start message)."
                else:
                    flows[uid] = LoginFlow(pool, uid)
                    prompt = ("Send the phone number of the account to add, with country code "
                              "(example <code>+2305xxxxxxx</code>). Use a separate account, not your personal one.")
                await show(q, prompt, kb([("✖ Cancel", "m:cancelinput")]))
                return await q.answer()
            elif action == "noop":
                return await q.answer()
        except Exception as exc:
            log.exception("menu action failed")
            return await q.answer(f"Error: {exc}"[:180], show_alert=True)

        screen = screens.get(view[0], s_main)
        text, markup = screen(uid, view[1])
        await show(q, text, markup)
        await q.answer(toast)

    # ------------------------------------------------- typed answers to prompts
    in_await = filters.create(lambda _, __, m: bool(m.from_user) and m.from_user.id in awaiting, "in_await")

    @bot.on_message(private & filters.text & in_await & ~filters.regex(r"^/"), group=-1)
    async def on_prompt_answer(_, m):
        try:
            await _prompt_step(m)
        except Exception as exc:
            log.exception("prompt answer failed")
            awaiting.pop(m.from_user.id, None)
            await m.reply_text(f"❌ Error: {esc(exc)}", reply_markup=kb([BACK]))
        # Must come last: in Pyrogram this raises, and nothing after it would run.
        m.stop_propagation()

    async def _prompt_step(m):
        uid = m.from_user.id
        st = awaiting[uid]
        text = m.text.strip()
        kind = st["kind"]

        async def done(msg, back):
            await m.reply_text(msg, reply_markup=kb([back]))

        if kind == "addch":
            awaiting.pop(uid, None)
            if not pool.handles:
                return await done("No Telegram session is running yet. Add one first (Sessions).", BACK)
            ref = int(text) if text.lstrip("-").isdigit() else text
            try:
                chat = await next(iter(pool.handles.values())).client.get_chat(ref)
            except Exception as exc:
                return await done(f"❌ Could not open that chat: {esc(exc)}\nThe upload account must have joined the channel.",
                                  ("⬅ Channels", "m:chans"))
            db.add_channel(chat.id, chat.title or str(chat.id))
            lines = [f"✅ Added <b>{esc(chat.title)}</b>", "", "Upload accounts admin check:"]
            for label, ok in await pool.check_admin(chat.id):
                lines.append(f"{'✅' if ok else '❌ not admin'} {esc(label)}")
            if not all(ok for _, ok in await pool.check_admin(chat.id)):
                lines.append("\nMake the ❌ accounts admin with permission to post, then uploads will work.")
            return await done("\n".join(lines), (f"⬅ {chat.title[:20]}", f"m:chan:{chat.id}"))

        if kind == "capch":
            awaiting.pop(uid, None)
            db.set_caption(st["chat_id"], text)
            return await done(f"✅ Caption set to <code>{esc(text)}</code>", ("⬅ Channel", f"m:chan:{st['chat_id']}"))

        if kind == "adduser":
            awaiting.pop(uid, None)
            if not text.isdigit():
                return await done("That is not a numeric id.", ("⬅ Users", "m:users"))
            db.add_allowed(int(text))
            return await done(f"✅ {text} may use the bot.", ("⬅ Users", "m:users"))

        if kind == "addmega":
            if st["stage"] == "email":
                if "@" not in text:
                    return await m.reply_text("That does not look like an e-mail. Send the MEGA account e-mail.")
                st.update(stage="password", email=text)
                return await m.reply_text("Now send the password. I delete your message right away.")
            awaiting.pop(uid, None)
            try:
                await m.delete()
            except Exception:
                pass
            note = await m.reply_text("Testing MEGA login…")
            ok, msg = await mega.test_login(st["email"], text)
            if not ok:
                return await note.edit_text(f"❌ Login failed: {esc(msg)}", reply_markup=kb([("⬅ MEGA accounts", "m:megas")]))
            try:
                db.add_mega(st["email"], crypto.enc(text))
            except sqlite3.IntegrityError:
                return await note.edit_text("That account is already added.", reply_markup=kb([("⬅ MEGA accounts", "m:megas")]))
            await note.edit_text(f"✅ MEGA account {esc(mask_email(st['email']))} added.",
                                 reply_markup=kb([("⬅ MEGA accounts", "m:megas")]))
