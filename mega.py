"""MEGA support: link parsing, folder listing (megals), downloading (megadl) and the account/quota pool.

Uses megatools (megadl / megals). Credentials are passed through a temporary 0600 config file,
never on the command line, so they do not show up in `ps`.
"""
import asyncio
import contextlib
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass

from utils import dir_size, run_cmd

log = logging.getLogger("mega")

_HOST = r"mega\.(?:nz|io|co\.nz)"
_NEW = re.compile(_HOST + r"/(file|folder)/([\w-]+)#([\w-]+)")
_OLD = re.compile(_HOST + r"/#(F?)!([\w-]+)!([\w-]+)")
_QUOTA = re.compile(r"quota|bandwidth|over\s*limit|limit exceeded|transfer limit|EOVERQUOTA|\b509\b", re.I)
# megals --long row: HANDLE OWNER TYPE SIZE DATE PATH   (type 0 = file)
_LS_ROW = re.compile(
    r"^(?P<h>\S+)\s+(?P<owner>\S+)\s+(?P<type>\d)\s+(?P<size>\d+)\s+"
    r"(?P<date>\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2})?)\s+(?P<path>\S.*)$"
)


class MegaError(Exception):
    pass


class QuotaExceeded(MegaError):
    pass


@dataclass
class MegaFile:
    handle: str
    path: str  # path inside the folder, without leading slash
    name: str
    size: int


@dataclass
class Slot:
    id: int  # 0 = anonymous (this server's IP quota)
    email: str | None = None
    password: str | None = None

    @property
    def label(self) -> str:
        return self.email or "anonymous"


# --------------------------------------------------------------- link helpers


def parse_link(link: str):
    """Return (kind, id, key) with kind 'file' or 'folder', or None."""
    m = _NEW.search(link)
    if m:
        return m.group(1), m.group(2), m.group(3)
    m = _OLD.search(link)
    if m:
        return ("folder" if m.group(1) else "file"), m.group(2), m.group(3)
    return None


def canonical(kind: str, ident: str, key: str) -> str:
    """Old-style URL: understood by every megatools version."""
    return f"https://mega.nz/#{'F' if kind == 'folder' else ''}!{ident}!{key}"


def new_style(kind: str, ident: str, key: str) -> str:
    """Newer URL style: https://mega.nz/folder/ID#KEY"""
    return f"https://mega.nz/{kind}/{ident}#{key}"


def find_links(text: str) -> list[str]:
    seen, out = set(), []
    for m in re.finditer(r"https?://" + _HOST + r"/[^\s<>\"')]+", text):
        parsed = parse_link(m.group(0))
        if not parsed:
            continue
        c = canonical(*parsed)
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def node_link(folder_link: str, handle: str) -> str:
    """Link to a single file inside a folder link."""
    kind, ident, key = parse_link(folder_link)
    return f"https://mega.nz/#F!{ident}!{key}!{handle}"


def parse_megals(output: str) -> list[MegaFile]:
    files = []
    for line in output.splitlines():
        m = _LS_ROW.match(line.strip())
        if not m or m.group("type") != "0":
            continue
        path = m.group("path").strip().lstrip("/")
        files.append(MegaFile(m.group("h"), path, os.path.basename(path), int(m.group("size"))))
    return files


# ------------------------------------------------------------------ the pool


class MegaPool:
    def __init__(self, cfg, db, crypto):
        self.cfg, self.db, self.crypto = cfg, db, crypto
        self._anon_last_used = 0.0

    # ---- slot selection / quota bookkeeping
    def _anon_until(self) -> float:
        return float(self.db.get_setting("anon_exhausted_until", "0") or 0)

    def acquire(self):
        """Return (slot, 0) or (None, seconds_until_a_slot_frees) or (None, -1) if none is configured."""
        now = time.time()
        ready, soonest = [], None
        if self.cfg.use_anonymous:
            until = self._anon_until()
            if until <= now:
                ready.append((self._anon_last_used, Slot(0)))
            else:
                soonest = until
        for acc in self.db.list_mega():
            if acc["exhausted_until"] <= now:
                ready.append((acc["last_used"], Slot(acc["id"], acc["email"], self.crypto.dec(acc["pw_enc"]))))
            else:
                soonest = acc["exhausted_until"] if soonest is None else min(soonest, acc["exhausted_until"])
        if ready:
            ready.sort(key=lambda t: t[0])
            slot = ready[0][1]
            if slot.id == 0:
                self._anon_last_used = now
            else:
                self.db.mega_touch(slot.id)
            return slot, 0
        if soonest is None:
            return None, -1
        return None, max(1.0, soonest - now)

    def mark_exhausted(self, slot: Slot):
        until = time.time() + self.cfg.mega_cooldown_hours * 3600
        log.warning("MEGA quota reached on %s, cooling down until %s", slot.label, time.ctime(until))
        if slot.id == 0:
            self.db.set_setting("anon_exhausted_until", until)
        else:
            self.db.mega_exhaust(slot.id, until)

    def add_bytes(self, slot: Slot, n: int):
        if slot.id:
            self.db.mega_add_bytes(slot.id, n)

    def slots_overview(self):
        """List of dicts for /accounts."""
        now = time.time()
        rows = []
        if self.cfg.use_anonymous:
            u = self._anon_until()
            rows.append({"id": 0, "email": None, "wait": max(0, u - now), "bytes": None})
        for a in self.db.list_mega():
            rows.append({"id": a["id"], "email": a["email"],
                         "wait": max(0, a["exhausted_until"] - now), "bytes": a["bytes_down"]})
        return rows

    # ---- megatools wrappers
    @contextlib.contextmanager
    def _rc_args(self, slot: Slot | None):
        if not slot or not slot.email:
            yield []
            return
        fd, path = tempfile.mkstemp(prefix="megarc_", dir=self.cfg.data_dir)
        try:
            os.chmod(path, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(f"[Login]\nUsername = {slot.email}\nPassword = {slot.password}\n")
            yield ["--config", path]
        finally:
            with contextlib.suppress(OSError):
                os.remove(path)

    async def scan(self, link: str) -> list[MegaFile]:
        kind, ident, key = parse_link(link)
        if kind == "file":
            # megatools cannot list a single file link; name and size are learned on download.
            return [MegaFile(handle=ident, path="", name=f"file-{ident}", size=0)]
        # Different megatools versions understand different link styles and command names,
        # so try every combination until one returns files.
        megatools = getattr(self.cfg, "megatools_bin", "megatools")
        forms = [link, new_style(kind, ident, key)]
        commands = [[self.cfg.megals_bin, "-l", "-R"], [megatools, "ls", "-l", "-R"]]
        problems = []
        for cmd in commands:
            for form in forms:
                try:
                    rc, out, err = await run_cmd(*cmd, form, timeout=180)
                except OSError:
                    problems.append(f"{cmd[0]}: not installed")
                    break  # same binary, skip the other link style
                except asyncio.TimeoutError:
                    problems.append(f"{' '.join(cmd[:2])}: timed out")
                    continue
                files = parse_megals(out)
                if rc == 0 and files:
                    return files
                text = (err or out).strip().splitlines()
                problems.append(f"{' '.join(cmd[:2])} {'new' if form != link else 'old'} link: "
                                f"{(text[-1] if text else 'no output')[:120]}")
        raise MegaError("Could not list the folder. " + " | ".join(problems[-4:]))

    async def test_login(self, email: str, password: str):
        slot = Slot(-1, email, password)
        with self._rc_args(slot) as args:
            try:
                rc, out, err = await run_cmd(self.cfg.megals_bin, *args, "/Root", timeout=60)
            except asyncio.TimeoutError:
                return False, "timed out"
        if rc == 0:
            return True, "ok"
        return False, ((err or out).strip().splitlines() or ["login failed"])[-1][:200]

    async def download(self, url: str, dest_dir: str, slot: Slot, on_progress=None) -> str:
        """Download one link into dest_dir (which must be empty). Returns the file path."""
        os.makedirs(dest_dir, exist_ok=True)
        with self._rc_args(slot) as rc_args:
            cmd = [self.cfg.megadl_bin, *rc_args, "--path", dest_dir]
            if self.cfg.mega_speed_limit_kib:
                cmd += ["--limit-speed", str(self.cfg.mega_speed_limit_kib)]
            cmd.append(url)
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
            )
            waiter = asyncio.ensure_future(proc.communicate())
            last_size, last_change = 0, time.monotonic()
            try:
                while not waiter.done():
                    await asyncio.wait({waiter}, timeout=2)
                    size = dir_size(dest_dir)
                    if size != last_size:
                        last_size, last_change = size, time.monotonic()
                    elif time.monotonic() - last_change > self.cfg.stall_timeout:
                        proc.kill()
                        await proc.wait()
                        raise MegaError(f"download stalled for {self.cfg.stall_timeout}s")
                    if on_progress:
                        on_progress(size)
                out, _ = waiter.result()
            except asyncio.CancelledError:
                proc.kill()
                await proc.wait()
                raise
            finally:
                if not waiter.done():
                    waiter.cancel()

        text = out.decode(errors="replace")
        if proc.returncode != 0:
            if _QUOTA.search(text):
                raise QuotaExceeded(text.strip()[-200:])
            last = [ln for ln in re.split(r"[\r\n]+", text) if ln.strip()]
            raise MegaError((last[-1] if last else f"megadl exit code {proc.returncode}")[:250])

        files = [os.path.join(dest_dir, f) for f in os.listdir(dest_dir) if not f.startswith(".")]
        files = [f for f in files if os.path.isfile(f)]
        if not files:
            raise MegaError("megadl finished but no file was produced")
        return max(files, key=os.path.getsize)
