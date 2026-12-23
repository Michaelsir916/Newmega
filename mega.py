"""MEGA support: link parsing, folder listing, downloading (megadl) and the account/quota pool.

Folder links are listed through MEGA's public API (this gives file sizes too), with
`megatools dl --list` as a fallback. megals / `megatools ls` cannot read link contents, they only list
your own account. Downloads use megatools. Credentials are passed through a temporary 0600 config
file, never on the command line, so they do not show up in `ps`.
"""
import asyncio
import base64
import contextlib
import json
import logging
import os
import re
import tempfile
import time
import urllib.request
from dataclasses import dataclass

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from utils import dir_size, run_cmd

log = logging.getLogger("mega")

_HOST = r"mega\.(?:nz|io|co\.nz)"
_NEW = re.compile(_HOST + r"/(file|folder)/([\w-]+)#([\w-]+)")
_OLD = re.compile(_HOST + r"/#(F?)!([\w-]+)!([\w-]+)")
_QUOTA = re.compile(r"quota|bandwidth|over\s*limit|limit exceeded|transfer limit|EOVERQUOTA|\b509\b", re.I)
# `megatools dl --list` line: "<link to that node> <path>", folders end with "/", no sizes
_LIST_LINE = re.compile(r"^(https?://\S+)\s+(.+)$")
_FILE_IN_LINK = re.compile(r"/file/([\w-]+)$")
_NEW_NODE = re.compile(r"^https://mega\.nz/folder/([\w-]+)#([\w-]+)/file/([\w-]+)$")
API_URL = "https://g.api.mega.co.nz/cs"
_API_ERRORS = {
    -3: "temporary server error", -4: "rate limited by MEGA", -9: "folder not found or removed",
    -11: "access denied", -16: "link blocked by MEGA", -18: "temporarily unavailable",
}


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
    """Link to a single file inside a folder link (megatools 1.11 style)."""
    kind, ident, key = parse_link(folder_link)
    return f"{new_style('folder', ident, key)}/file/{handle}"


def link_forms(url: str) -> list[str]:
    """The link, plus the older spelling of it for megatools versions that do not know the new one."""
    m = _NEW_NODE.match(url)
    if m:
        return [url, f"https://mega.nz/#F!{m.group(1)}!{m.group(2)}!{m.group(3)}"]
    return [url]


def parse_list_output(output: str) -> list[MegaFile]:
    """Files from `megatools dl --list <folder link>` (no sizes are printed, so size is 0)."""
    files = []
    for line in output.splitlines():
        m = _LIST_LINE.match(line.strip())
        if not m:
            continue
        link, path = m.group(1), m.group(2).strip()
        handle = _FILE_IN_LINK.search(link)
        if not handle or path.endswith("/"):
            continue
        path = path.lstrip("/")
        files.append(MegaFile(handle.group(1), path, os.path.basename(path), 0))
    return files


# ------------------------------------------------------ folder listing via the MEGA API


def _b64d(text: str) -> bytes:
    text = text.replace("-", "+").replace("_", "/").replace(",", "")
    return base64.b64decode(text + "=" * (-len(text) % 4))


def _aes(key: bytes, mode, data: bytes) -> bytes:
    dec = Cipher(algorithms.AES(key), mode).decryptor()
    return dec.update(data) + dec.finalize()


def _node_name(attr_key: bytes, attr_b64: str) -> str:
    raw = _aes(attr_key, modes.CBC(b"\0" * 16), _b64d(attr_b64)).rstrip(b"\0").decode("utf-8", "replace")
    if not raw.startswith("MEGA{"):
        raise ValueError("attributes did not decrypt")
    return str(json.loads(raw[4:])["n"])


def parse_folder_nodes(key_b64: str, nodes: list) -> list[MegaFile]:
    """Turn the node list of a folder link into files with their full path (root folder name first)."""
    master = _b64d(key_b64)
    if len(master) != 16:
        raise MegaError("the folder key in the link has the wrong length, is the link complete?")
    info = {}
    for n in nodes:
        if n.get("t") not in (0, 1):  # 0 = file, 1 = folder
            continue
        try:
            blob = _b64d(n["k"].split("/")[0].split(":", 1)[1])
            node_key = _aes(master, modes.ECB(), blob)
            if n["t"] == 0 and len(node_key) == 32:  # file key: the AES key is the XOR of both halves
                node_key = bytes(a ^ b for a, b in zip(node_key[:16], node_key[16:]))
            if len(node_key) != 16:
                continue
            info[n["h"]] = (n.get("p"), n["t"], _node_name(node_key, n["a"]), int(n.get("s") or 0))
        except Exception:
            continue
    if nodes and not info:
        raise MegaError("could not decrypt the folder contents, is the link key correct?")

    def path_of(handle, depth=0):
        parent, _, name, _ = info[handle]
        if parent in info and depth < 64:
            return path_of(parent, depth + 1) + "/" + name
        return name

    return [MegaFile(h, path_of(h), name, size) for h, (_, t, name, size) in info.items() if t == 0]


def list_folder_api(ident: str, key_b64: str) -> list[MegaFile]:
    """Blocking call: list a public folder through MEGA's API."""
    body = json.dumps([{"a": "f", "c": 1, "r": 1}]).encode()
    for attempt in range(3):
        req = urllib.request.Request(
            f"{API_URL}?id={int(time.time() * 1000) % 10 ** 9}&n={ident}", data=body,
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode())
        first = data[0] if isinstance(data, list) and data else data
        if first == -3 and attempt < 2:  # EAGAIN, MEGA asks to retry
            time.sleep(2)
            continue
        if isinstance(first, int):
            raise MegaError(f"error {first}: {_API_ERRORS.get(first, 'unknown error')}")
        return parse_folder_nodes(key_b64, first.get("f") or [])
    raise MegaError("MEGA kept answering 'try again'")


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
        problems = []
        # 1) MEGA's API: works with any megatools version and also tells the file sizes.
        try:
            files = await asyncio.to_thread(list_folder_api, ident, key)
            if files:
                return files
            problems.append("MEGA API: no files in this folder")
        except MegaError as exc:
            problems.append(f"MEGA API: {exc}")
        except Exception as exc:
            problems.append(f"MEGA API: {type(exc).__name__}: {exc}"[:160])
        # 2) megatools itself (megatools 1.11+: `megatools dl --list`); it cannot tell sizes.
        megatools = getattr(self.cfg, "megatools_bin", "megatools")
        url = new_style(kind, ident, key)
        for cmd in ([megatools, "dl", "--list"], [self.cfg.megadl_bin, "--list"]):
            name = " ".join(os.path.basename(c) for c in cmd[:2])
            try:
                rc, out, err = await run_cmd(*cmd, url, timeout=180)
            except OSError:
                problems.append(f"{name}: not installed")
                continue
            except asyncio.TimeoutError:
                problems.append(f"{name}: timed out")
                continue
            files = parse_list_output(out)
            if rc == 0 and files:
                return files
            text = (err or out).strip().splitlines()
            problems.append(f"{name}: {(text[-1] if text else 'no output')[:100]}")
        raise MegaError("Could not list the folder. " + " | ".join(problems))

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
        """Download one link into dest_dir (which must be empty). Returns the file path.
        A link to a file inside a folder is also tried in the older spelling if the first one is refused."""
        error = None
        for form in link_forms(url):
            try:
                return await self._run_download(form, dest_dir, slot, on_progress)
            except QuotaExceeded:
                raise
            except MegaError as exc:
                error = exc
                if str(exc).startswith("download stalled"):
                    break
        raise error

    async def _run_download(self, url: str, dest_dir: str, slot: Slot, on_progress=None) -> str:
        os.makedirs(dest_dir, exist_ok=True)
        with self._rc_args(slot) as rc_args:
            cmd = [self.cfg.megadl_bin, *rc_args, "--path", os.path.join(dest_dir, "")]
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
