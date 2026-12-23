"""Folder picker: pure tree/selection logic (easy to test) plus the inline keyboard that shows it."""
import os
import re
from types import SimpleNamespace

from pyrogram.types import InlineKeyboardButton as Btn
from pyrogram.types import InlineKeyboardMarkup
from utils import esc, human_size, natural_key

VIDEO_EXT = {
    ".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".ts", ".m2ts", ".mts", ".flv",
    ".wmv", ".mpg", ".mpeg", ".3gp", ".ogv", ".vob",
}
PAGE = 8


def is_video(name: str) -> bool:
    return os.path.splitext(name)[1].lower() in VIDEO_EXT


def _common_prefix(dirs):
    if not dirs:
        return ()
    prefix = dirs[0]
    for d in dirs[1:]:
        n = 0
        while n < len(prefix) and n < len(d) and prefix[n] == d[n]:
            n += 1
        prefix = prefix[:n]
    return prefix


def parse_terms(text: str):
    """'Season 2, 1080p, -Extras' -> (['season 2', '1080p'], ['extras'])"""
    include, exclude = [], []
    for part in re.split(r"[,\n]", text):
        term = part.strip()
        if not term:
            continue
        if term.startswith("-") and len(term) > 1:
            exclude.append(term[1:].strip().lower())
        else:
            include.append(term.lower())
    return include, exclude


def _matcher(term: str):
    """Substring match, except that a number must not run into more digits:
    'Season 1' matches 'Season 1' and 'Season 1 - Final' but not 'Season 10'; '1080' still matches '1080p'."""
    pattern = re.escape(term)
    if term[0].isdigit():
        pattern = r"(?<!\d)" + pattern
    if term[-1].isdigit():
        pattern += r"(?!\d)"
    return re.compile(pattern)


class Tree:
    """Folder structure of a MEGA folder link. File i of `files` is identified by its index."""

    def __init__(self, files, fallback_name="MEGA folder"):
        self.files = files
        dirs_of = [tuple(c for c in (f.path or "").split("/") if c)[:-1] for f in files]
        prefix = _common_prefix(dirs_of)
        name = prefix[-1] if prefix else ""
        self.root_name = name if name and name.lower() != "root" else fallback_name
        self.rel = [d[len(prefix):] for d in dirs_of]  # folder of each file, relative to the root

        all_dirs = {()}
        for d in self.rel:
            for i in range(1, len(d) + 1):
                all_dirs.add(d[:i])
        self.dirs = sorted(all_dirs, key=lambda d: [natural_key(p) for p in d])  # id = index, root is 0
        self.id_of = {d: i for i, d in enumerate(self.dirs)}
        self.parent = {i: (self.id_of[d[:-1]] if d else None) for i, d in enumerate(self.dirs)}
        self.children = {i: [] for i in range(len(self.dirs))}
        for i, d in enumerate(self.dirs):
            if d:
                self.children[self.parent[i]].append(i)
        self.direct = {i: [] for i in range(len(self.dirs))}
        for idx, d in enumerate(self.rel):
            self.direct[self.id_of[d]].append(idx)
        self._memo = {}

    @property
    def has_subdirs(self) -> bool:
        return len(self.dirs) > 1

    def subtree(self, did):
        if did not in self._memo:
            out = list(self.direct[did])
            for c in self.children[did]:
                out += self.subtree(c)
            self._memo[did] = out
        return self._memo[did]

    def stats(self, indexes, sel):
        chosen = sum(1 for i in indexes if i in sel)
        total = len(indexes)
        icon = "⬜" if chosen == 0 else ("✅" if chosen == total else "◐")
        return SimpleNamespace(total=total, chosen=chosen, icon=icon,
                               size=sum(self.files[i].size for i in indexes))

    def _toggle(self, indexes, sel):
        group = set(indexes)
        if group and group <= sel:
            sel -= group
        else:
            sel |= group

    def toggle(self, did, sel):
        self._toggle(self.subtree(did), sel)

    def toggle_direct(self, did, sel):
        self._toggle(self.direct[did], sel)

    def totals(self, sel):
        return len(sel), sum(self.files[i].size for i in sel)

    def apply_keywords(self, text):
        """Selection made of every video whose folder/file name matches. None if the text has no terms."""
        include, exclude = parse_terms(text)
        if not include and not exclude:
            return None
        inc = [_matcher(t) for t in include]
        exc = [_matcher(t) for t in exclude]
        result = set()
        for i, f in enumerate(self.files):
            hay = "/".join(self.rel[i] + (f.name,)).lower()
            if (not inc or any(m.search(hay) for m in inc)) and not any(m.search(hay) for m in exc):
                result.add(i)
        return result

    def job_files(self, sel):
        """Rows for the database, in order. path = <root name>/<folder>/<file name>."""
        out = []
        for i in sorted(sel):
            f = self.files[i]
            path = "/".join((self.root_name,) + self.rel[i] + (f.name,))
            out.append({"handle": f.handle, "path": path, "name": f.name, "size": f.size})
        return out

    def group_summary(self, sel):
        groups = {}
        for i in sorted(sel):
            label = "/".join(self.rel[i]) or f"{self.root_name} (root)"
            g = groups.setdefault(label, [0, 0])
            g[0] += 1
            g[1] += self.files[i].size
        return [(label, n, size) for label, (n, size) in groups.items()]


def render(entry):
    """(text, keyboard) for the folder-selection screen of a pending link."""
    tree, sel, view, tok = entry["tree"], entry["sel"], entry["view"], entry["token"]
    did = view["dir"]
    kids = tree.children[did]
    pages = max(1, (len(kids) + PAGE - 1) // PAGE)
    page = max(0, min(view["page"], pages - 1))
    view["page"] = page

    count, size = tree.totals(sel)
    crumb = " › ".join((tree.root_name,) + tree.dirs[did])
    found = f"{len(tree.files)} videos found · {human_size(sum(f.size for f in tree.files))}"
    if entry.get("skipped"):
        found += f" · {entry['skipped']} other files ignored"
    text = "\n".join([
        f"📂 <b>{esc(crumb[-70:])}</b>",
        found,
        f"<b>Selected: {count} videos · {human_size(size)}</b>",
        "",
        "Tap a folder to tick or untick it (◐ means partly ticked). 📂 opens it.",
        "Or type a word to filter: <code>Season 2</code>, several with commas, "
        "<code>-Extras</code> to leave something out.",
    ])

    rows = []
    direct = tree.direct[did]
    if direct:
        st = tree.stats(direct, sel)
        rows.append([Btn(f"{st.icon} Files here ({st.total} · {human_size(st.size)})",
                         callback_data=f"p:{tok}:f:{did}")])
    for cid in kids[page * PAGE:(page + 1) * PAGE]:
        st = tree.stats(tree.subtree(cid), sel)
        row = [Btn(f"{st.icon} {tree.dirs[cid][-1][:24]} ({st.total} · {human_size(st.size)})",
                   callback_data=f"p:{tok}:t:{cid}")]
        if tree.children[cid]:
            row.append(Btn("📂", callback_data=f"p:{tok}:o:{cid}"))
        rows.append(row)

    if pages > 1:
        nav = []
        if page > 0:
            nav.append(Btn("⬅", callback_data=f"p:{tok}:pg:{page - 1}"))
        nav.append(Btn(f"{page + 1}/{pages}", callback_data=f"p:{tok}:noop"))
        if page < pages - 1:
            nav.append(Btn("➡", callback_data=f"p:{tok}:pg:{page + 1}"))
        rows.append(nav)
    if did != 0:
        rows.append([Btn("⬆ Up", callback_data=f"p:{tok}:u")])
    rows.append([Btn("✅ Select all", callback_data=f"p:{tok}:all"),
                 Btn("⬜ Clear all", callback_data=f"p:{tok}:none")])
    rows.append([Btn(f"➡ Next: channels ({count})", callback_data=f"p:{tok}:next"),
                 Btn("✖ Cancel", callback_data=f"no:{tok}")])
    return text, InlineKeyboardMarkup(rows)
