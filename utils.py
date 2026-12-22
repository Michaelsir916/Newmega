"""Small helpers: formatting, naming, captions, subprocess runner."""
import asyncio
import html
import os
import re

# ---------------------------------------------------------------- formatting


def esc(text) -> str:
    return html.escape(str(text), quote=False)


def human_size(n) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} B" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024
    return f"{n:.2f} TB"


def human_time(seconds) -> str:
    s = max(0, int(seconds or 0))
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def progress_bar(done, total, width=10) -> str:
    if not total:
        return "░" * width
    frac = min(1.0, max(0.0, done / total))
    filled = int(round(frac * width))
    return "█" * filled + "░" * (width - filled)


def mask_email(email: str) -> str:
    if "@" not in email:
        return email[:2] + "***"
    user, dom = email.split("@", 1)
    return f"{user[:1]}***@{dom}"


# ------------------------------------------------------------------- naming

_SITE = re.compile(
    r"[\[\(][^\]\)]*\.(?:com|net|org|info|in|me|cc|to|co|tv|xyz|club|site)[^\]\)]*[\]\)]"
    r"|www\.[\w-]+\.\w+",
    re.I,
)
_SE = re.compile(r"[Ss](\d{1,2})[ ._-]?[Ee](\d{1,3})")


def natural_key(text: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", text)]


def path_sort_key(path: str):
    return [natural_key(part) for part in path.split("/")]


def clean_title(filename: str) -> str:
    base = os.path.splitext(filename)[0]
    cleaned = _SITE.sub(" ", base)
    cleaned = cleaned.replace("_", " ")
    cleaned = re.sub(r"(?<=\w)\.(?=\w)", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -._")
    return cleaned or base


def season_episode(name: str) -> str:
    m = _SE.search(name)
    return f"S{int(m.group(1)):02d}E{int(m.group(2)):02d}" if m else ""


class _SafeDict(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def build_caption(template, *, name, folder, size, part=1, parts=1, limit=1024) -> str:
    """Placeholders: {title} {name} {folder} {size} {part} {se}."""
    part_str = f"Part {part}/{parts}" if parts > 1 else ""
    values = _SafeDict(
        title=clean_title(name),
        name=name,
        folder=folder,
        size=human_size(size),
        part=part_str,
        se=season_episode(name),
    )
    try:
        caption = (template or "{title}").format_map(values)
    except (ValueError, IndexError, KeyError):
        caption = values["title"]
    if parts > 1 and "{part}" not in (template or ""):
        caption = f"{caption}\n{part_str}"
    caption = re.sub(r"[ \t]+\n", "\n", caption).strip()
    return caption[:limit]


# -------------------------------------------------------------------- disk


def dir_size(path: str) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


# -------------------------------------------------------------- subprocess


async def run_cmd(*cmd, timeout=None):
    """Run a command, return (returncode, stdout, stderr). Kills the process on timeout/cancel."""
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")
