"""The pipeline: MEGA download workers -> ordered ready list -> per-session Telegram upload workers."""
import asyncio
import json
import logging
import os
import shutil
import time

import media
from config import GB
from mega import MegaError, QuotaExceeded, node_link
from pyrogram.enums import ParseMode
from pyrogram.errors import FloodWait, MessageNotModified
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from utils import build_caption, esc, human_size, human_time, progress_bar

log = logging.getLogger("manager")


def file_key(f: dict) -> str:
    """Stable identity of a MEGA file, used for duplicate detection."""
    return f["handle"] or f"{f['path']}:{f['size']}"


class Manager:
    def __init__(self, cfg, db, pool, mega, bot):
        self.cfg, self.db, self.pool, self.mega, self.bot = cfg, db, pool, mega, bot
        self.paused = False
        self.disk_low = False
        self.quota_wait = 0.0  # >0: seconds until a MEGA slot frees, -1: no slot configured
        self.ready: dict[int, str] = {}  # downloaded files waiting for an upload worker: file id -> path
        self.progress: dict[int, dict] = {}
        self.dl_tasks: dict[int, asyncio.Task] = {}
        self.cancelled_jobs: set[int] = set()
        self._workers: list[asyncio.Task] = []
        self._last_text: dict[int, str] = {}

    # ------------------------------------------------------------ lifecycle
    async def start(self):
        self.db.reset_inflight()
        for entry in os.listdir(self.cfg.download_dir):  # leftovers of an interrupted run
            p = os.path.join(self.cfg.download_dir, entry)
            if entry.isdigit() and os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)
        for _ in range(self.cfg.max_parallel_downloads):
            self._workers.append(asyncio.create_task(self._dl_worker()))
        for handle in self.pool.handles.values():
            self.add_handle(handle)
        self._workers.append(asyncio.create_task(self._monitor()))

    async def stop(self):
        for t in self._workers:
            t.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)

    def add_handle(self, handle):
        handle.tasks = [asyncio.create_task(self._up_worker(handle)) for _ in range(self.cfg.uploads_per_session)]

    async def remove_handle(self, handle):
        for t in handle.tasks:
            t.cancel()
        await asyncio.gather(*handle.tasks, return_exceptions=True)

    # ------------------------------------------------------------- controls
    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False

    def cancel_job(self, jid: int):
        self.cancelled_jobs.add(jid)
        files = self.db.job_files(jid)
        self.db.cancel_job(jid)
        for f in files:
            task = self.dl_tasks.get(f["id"])
            if task:
                task.cancel()
        shutil.rmtree(os.path.join(self.cfg.download_dir, str(jid)), ignore_errors=True)

    def retry_job(self, jid: int):
        self.cancelled_jobs.discard(jid)
        self.db.retry_failed(jid)

    def summary(self) -> dict:
        phases = [p["phase"] for p in self.progress.values()]
        return {
            "paused": self.paused,
            "disk_free": shutil.disk_usage(self.cfg.download_dir).free,
            "disk_low": self.disk_low,
            "downloading": phases.count("download"),
            "uploading": phases.count("upload"),
            "waiting_uploads": len(self.ready),
            "quota_wait": self.quota_wait,
            "sessions": len(self.pool.handles),
        }

    def _disk_ok(self) -> bool:
        return shutil.disk_usage(self.cfg.download_dir).free >= self.cfg.min_free_gb * GB

    # ------------------------------------------------------------- progress
    def _set_prog(self, fid, jid, phase, name, done, total):
        now = time.monotonic()
        p = self.progress.get(fid)
        if not p or p["phase"] != phase or p["name"] != name or done < p["done"]:
            self.progress[fid] = {"job": jid, "phase": phase, "name": name, "t": now,
                                  "done": done, "total": total, "speed": 0.0}
            return
        p["total"] = total or p["total"]
        dt = now - p["t"]
        if dt >= 1:
            inst = (done - p["done"]) / dt
            p["speed"] = inst if p["speed"] == 0 else 0.7 * p["speed"] + 0.3 * inst
            p["t"], p["done"] = now, done

    # ------------------------------------------------------------- download
    async def _dl_worker(self):
        while True:
            try:
                if self.paused:
                    await asyncio.sleep(2)
                    continue
                if not self._disk_ok():
                    await asyncio.sleep(10)
                    continue
                if len(self.ready) >= self.cfg.queue_ahead and not self._blocks_ready():
                    await asyncio.sleep(1)
                    continue
                f = self.db.claim_pending()
                if not f:
                    await asyncio.sleep(2)
                    continue
                task = asyncio.create_task(self._download_one(f))
                self.dl_tasks[f["id"]] = task
                try:
                    await task
                except asyncio.CancelledError:
                    if f["job_id"] not in self.cancelled_jobs:
                        raise
                finally:
                    self.dl_tasks.pop(f["id"], None)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("download worker error")
                await asyncio.sleep(3)

    def _file_dir(self, f) -> str:
        return os.path.join(self.cfg.download_dir, str(f["job_id"]), str(f["id"]))

    def _cleanup(self, f):
        """Remove a file's work directory, and the job directory once it is empty."""
        shutil.rmtree(self._file_dir(f), ignore_errors=True)
        try:
            os.rmdir(os.path.join(self.cfg.download_dir, str(f["job_id"])))
        except OSError:
            pass

    async def _download_one(self, f: dict):
        fid, jid = f["id"], f["job_id"]
        job = self.db.get_job(jid)
        targets = json.loads(job["channels"])
        key = file_key(f)
        if all(self.db.is_uploaded(key, c) or self.db.is_uploaded(key + "#p1", c) for c in targets):
            self.db.set_file(fid, status="skipped")  # duplicate check
            return

        dest = self._file_dir(f)
        kind_is_folder = "#F!" in job["link"]
        url = node_link(job["link"], f["handle"]) if kind_is_folder else job["link"]

        while True:
            if jid in self.cancelled_jobs:
                return
            if self.paused:
                await asyncio.sleep(2)
                continue
            slot, wait = self.mega.acquire()
            if slot is None:
                self.quota_wait = wait
                await asyncio.sleep(min(30, max(5, wait)) if wait > 0 else 30)
                continue
            self.quota_wait = 0
            shutil.rmtree(dest, ignore_errors=True)
            try:
                self._set_prog(fid, jid, "download", f["name"], 0, f["size"])
                path = await self.mega.download(
                    url, dest, slot,
                    on_progress=lambda n: self._set_prog(fid, jid, "download", f["name"], n, f["size"]),
                )
                break
            except QuotaExceeded:
                self.mega.mark_exhausted(slot)  # rotate to the next account
                continue
            except MegaError as exc:
                attempts = self.db.bump_attempts(fid)
                log.warning("download failed for %s (%s/%s): %s", f["name"], attempts, self.cfg.retry_limit, exc)
                if attempts >= self.cfg.retry_limit:
                    self.db.set_file(fid, status="failed", error=str(exc)[:300])
                    self.progress.pop(fid, None)
                    self._cleanup(f)
                    return
                await asyncio.sleep(min(60, 5 * attempts ** 2))
            except asyncio.CancelledError:
                self._cleanup(f)
                self.progress.pop(fid, None)
                raise

        actual = os.path.getsize(path)
        self.mega.add_bytes(slot, actual)
        self.db.set_file(fid, status="downloaded", size=actual, name=os.path.basename(path))
        self.progress.pop(fid, None)
        self.ready[fid] = path

    def _blocks_ready(self) -> bool:
        """True if the next file to download comes before a file that is already waiting. The waiting
        file cannot be posted until it is done (strict order), so it must not be held back by a full queue,
        for example after /retry of an early file."""
        nxt = self.db.peek_pending()
        if not nxt:
            return False
        for fid in self.ready:
            f = self.db.get_file(fid)
            if f and f["job_id"] == nxt["job_id"] and f["ord"] > nxt["ord"]:
                return True
        return False

    # --------------------------------------------------------------- upload
    async def _take_ready(self):
        """Next file to upload. With STRICT_ORDER a file waits until every earlier file of its job has
        finished (or failed), so videos are posted in the order of the folder, whatever finished downloading first."""
        while True:
            best = None
            for fid in list(self.ready):
                f = self.db.get_file(fid)
                if not f:
                    self.ready.pop(fid, None)
                    continue
                if (self.cfg.strict_order and f["status"] != "cancelled"
                        and self.db.has_active_before(f["job_id"], f["ord"])):
                    continue
                key = (f["job_id"], f["ord"])
                if best is None or key < best[0]:
                    best = (key, fid)
            if best:
                fid = best[1]
                return fid, self.ready.pop(fid)
            await asyncio.sleep(0.5)

    async def _up_worker(self, handle):
        while True:
            fid, path = await self._take_ready()
            try:
                await self._upload_one(handle, fid, path)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("upload worker error")

    async def _post_header(self, handle, job, f, chat_id):
        """A '📁 Folder name' message, once per folder and channel, right before its first video."""
        if not job.get("headers") or not f["path"]:
            return
        folder = os.path.dirname(f["path"])
        parts = folder.split("/")
        if not parts[0]:
            return
        text = parts[0] if len(parts) == 1 else " / ".join(parts[1:])
        key = f"hdr:{f['job_id']}:{folder}"
        if self.db.is_uploaded(key, chat_id):
            return
        msg = await self._retry(
            lambda: handle.client.send_message(chat_id, f"📁 {text}", parse_mode=ParseMode.DISABLED),
            f["job_id"])
        self.db.mark_uploaded(key, chat_id, msg.id)

    async def _retry(self, fn, jid):
        attempt = 0
        while True:
            try:
                return await fn()
            except FloodWait as exc:
                wait = int(getattr(exc, "value", None) or getattr(exc, "x", 30)) + 1
                log.warning("FloodWait: sleeping %ss", wait)
                await asyncio.sleep(wait)
            except asyncio.CancelledError:
                raise
            except Exception:
                if jid in self.cancelled_jobs:
                    raise
                attempt += 1
                if attempt >= self.cfg.retry_limit:
                    raise
                log.warning("upload attempt %s failed, retrying", attempt, exc_info=True)
                await asyncio.sleep(min(60, 5 * attempt ** 2))

    async def _send(self, handle, f, chat_id, part, caption, info, thumb, label):
        jid, fid = f["job_id"], f["id"]

        def cb(cur, total):
            self._set_prog(fid, jid, "upload", label, cur, total)
            if jid in self.cancelled_jobs:
                handle.client.stop_transmission()

        msg = await handle.client.send_video(
            chat_id, part, caption=caption, parse_mode=ParseMode.DISABLED,
            duration=info.duration, width=info.width, height=info.height,
            thumb=thumb, supports_streaming=True, progress=cb,
        )
        if msg is None:
            raise RuntimeError("upload stopped")
        return msg

    async def _upload_one(self, handle, fid, path):
        f = self.db.get_file(fid)
        if not f:
            return
        jid = f["job_id"]
        if f["status"] == "cancelled" or jid in self.cancelled_jobs:
            self._cleanup(f)
            return
        job = self.db.get_job(jid)
        targets = json.loads(job["channels"])
        base_key = file_key(f)
        limit = self.cfg.premium_part_bytes if handle.premium else self.cfg.free_part_bytes
        folder = os.path.basename(os.path.dirname(f["path"])) if f["path"] else ""
        self.db.set_file(fid, status="uploading")
        try:
            self._set_prog(fid, jid, "process", f["name"], 0, 0)
            path = await media.prepare(self.cfg, path)
            parts = await media.split(self.cfg, path, limit)
            for idx, part in enumerate(parts, 1):
                key = base_key if len(parts) == 1 else f"{base_key}#p{idx}"
                pending = [c for c in targets if not self.db.is_uploaded(key, c)]
                if not pending:
                    continue
                info = await media.probe(self.cfg, part)
                thumb = await media.make_thumb(self.cfg, part, part + ".jpg", info.duration)
                size = os.path.getsize(part)
                label = f["name"] + (f" ({idx}/{len(parts)})" if len(parts) > 1 else "")
                first = None  # upload once, copy to the other channels
                for chat_id in pending:
                    if idx == 1:
                        await self._post_header(handle, job, f, chat_id)
                    ch = self.db.get_channel(chat_id) or {}
                    caption = build_caption(
                        ch.get("caption") or "{title}", name=f["name"], folder=folder,
                        size=size, part=idx, parts=len(parts),
                        limit=2048 if handle.premium else 1024,
                    )
                    if first is None:
                        msg = await self._retry(
                            lambda: self._send(handle, f, chat_id, part, caption, info, thumb, label), jid)
                        first = (chat_id, msg.id)
                        self.db.session_add_bytes(handle.id, size)
                    else:
                        msg = await self._retry(
                            lambda: handle.client.copy_message(
                                chat_id, first[0], first[1], caption=caption, parse_mode=ParseMode.DISABLED), jid)
                    self.db.mark_uploaded(key, chat_id, msg.id)
            self.db.set_file(fid, status="done")
        except asyncio.CancelledError:
            self.db.set_file(fid, status="pending")
            raise
        except Exception as exc:
            if jid not in self.cancelled_jobs:
                log.exception("upload failed for %s", f["name"])
                self.db.set_file(fid, status="failed", error=str(exc)[:300])
        finally:
            self.progress.pop(fid, None)
            self._cleanup(f)

    # -------------------------------------------------------------- monitor
    async def _monitor(self):
        while True:
            await asyncio.sleep(self.cfg.progress_interval)
            try:
                self.disk_low = not self._disk_ok()
                for job in self.db.running_jobs():
                    counts = self.db.job_counts(job["id"])
                    active = sum(counts.get(s, 0) for s in ("pending", "downloading", "downloaded", "uploading"))
                    if active == 0:
                        await self._finish_job(job, counts)
                    else:
                        await self._edit(job, self.render(job, counts), self._cancel_markup(job["id"]))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("monitor error")

    @staticmethod
    def _cancel_markup(jid):
        return InlineKeyboardMarkup([[InlineKeyboardButton("✖ Cancel job", callback_data=f"cancel:{jid}")]])

    async def _edit(self, job, text, markup=None):
        if not job.get("chat_id") or not job.get("msg_id"):
            return
        if self._last_text.get(job["id"]) == text:
            return
        try:
            await self.bot.edit_message_text(job["chat_id"], job["msg_id"], text, reply_markup=markup)
            self._last_text[job["id"]] = text
        except MessageNotModified:
            pass
        except FloodWait as exc:
            await asyncio.sleep(int(getattr(exc, "value", 5)) + 1)
        except Exception as exc:
            log.debug("status edit failed: %s", exc)

    async def _finish_job(self, job, counts):
        failed = counts.get("failed", 0)
        self.db.set_job_status(job["id"], "done_errors" if failed else "done")
        text = self.render(job, counts, final=True)
        markup = None
        if failed:
            bad = self.db.job_files(job["id"], "failed")[:5]
            text += "\n\n<b>Failed files</b>\n" + "\n".join(
                f"• {esc(b['name'][:50])}: {esc((b['error'] or '')[:80])}" for b in bad)
            markup = InlineKeyboardMarkup([[InlineKeyboardButton("🔁 Retry failed", callback_data=f"retry:{job['id']}")]])
        await self._edit(job, text, markup)
        self._last_text.pop(job["id"], None)
        if job.get("chat_id"):
            note = f"✅ Job #{job['id']} finished" if not failed else f"⚠️ Job #{job['id']} finished with {failed} failed file(s)"
            try:
                await self.bot.send_message(job["chat_id"], note)
            except Exception:
                pass

    def render(self, job, counts, final=False) -> str:
        total = sum(counts.values())
        done = counts.get("done", 0)
        skipped = counts.get("skipped", 0)
        failed = counts.get("failed", 0)
        left = sum(counts.get(s, 0) for s in ("pending", "downloading", "downloaded", "uploading"))
        state = "Finished" if final else ("Paused" if self.paused else "Running")
        lines = [f"📦 <b>Job #{job['id']}</b> · {state}", esc((job.get("title") or "")[:60]),
                 f"✅ {done} · ⏭ {skipped} skipped · ❌ {failed} · ⏳ {left} left · total {total}"]
        if not final:
            mine = [p for p in self.progress.values() if p["job"] == job["id"]]
            order = {"download": 0, "process": 1, "upload": 2}
            for p in sorted(mine, key=lambda x: order.get(x["phase"], 9))[:4]:
                icon = {"download": "⬇", "process": "⚙", "upload": "⬆"}.get(p["phase"], "•")
                if p["phase"] == "process":
                    lines.append(f"{icon} {esc(p['name'][:40])} (preparing)")
                    continue
                pct = int(100 * p["done"] / p["total"]) if p["total"] else 0
                speed = f" · {human_size(p['speed'])}/s" if p["speed"] else ""
                eta = ""
                if p["speed"] and p["total"] > p["done"]:
                    eta = f" · ETA {human_time((p['total'] - p['done']) / p['speed'])}"
                lines.append(f"{icon} {esc(p['name'][:40])}\n    {progress_bar(p['done'], p['total'])} {pct}%{speed}{eta}")
            if self.paused:
                lines.append("⏸ Downloads are paused (/resume to continue)")
            if self.quota_wait > 0:
                lines.append(f"⏳ MEGA quota used on every account, resuming in {human_time(self.quota_wait)}")
            elif self.quota_wait < 0:
                lines.append("⚠ No MEGA slot available: add an account with /addmega or set USE_ANONYMOUS_MEGA=true")
            if self.disk_low:
                lines.append("💾 Low disk space, downloads paused")
            if not self.pool.handles:
                lines.append("⚠ No Telegram session running, uploads are waiting")
        return "\n".join(l for l in lines if l)
