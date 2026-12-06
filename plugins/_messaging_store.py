"""
Shared local store for the messaging plugins (telegram_bot, whatsapp_*).

Keeps, per service, the chats JARVIS has seen and a short rolling inbox, in
memory/messaging/<service>.json. That folder is gitignored: it holds the names
and words of people who wrote to the user.

Not a plugin (leading underscore): the loader skips it.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

INBOX_LIMIT = 300          # messages kept per service, oldest dropped first

_lock = threading.RLock()


def _dir() -> Path:
    from memory.config_manager import BASE_DIR
    return BASE_DIR / "memory" / "messaging"


def _path(service: str) -> Path:
    return _dir() / f"{service}.json"


def load(service: str) -> dict:
    with _lock:
        try:
            data = json.loads(_path(service).read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("chats", {})
                data.setdefault("inbox", [])
                data.setdefault("state", {})
                return data
        except (OSError, ValueError):
            pass
        return {"chats": {}, "inbox": [], "state": {}}


def save(service: str, data: dict) -> None:
    with _lock:
        d = _dir()
        d.mkdir(parents=True, exist_ok=True)
        data["inbox"] = data.get("inbox", [])[-INBOX_LIMIT:]
        p = _path(service)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)


# ── Names ─────────────────────────────────────────────────────────────────────

def fold(text) -> str:
    """A name as people say it: case, apostrophes, a leading @ and extra
    spaces ignored."""
    t = str(text or "").casefold().strip().lstrip("@")
    t = re.sub(r"['’‘`]", "", t)
    return " ".join(t.split())


def find_chat(chats: dict, wanted: str) -> tuple[str | None, list[str]]:
    """(chat id, []) for one clear match, or (None, [names]) when there are
    several or none. `chats` maps id -> {"name", "aliases": [...]}."""
    w = fold(wanted)
    if not w:
        return None, []
    if wanted.strip() in chats:
        return wanted.strip(), []

    def names(c: dict) -> list[str]:
        return [fold(n) for n in [c.get("name"), *c.get("aliases", [])] if n]

    exact = [cid for cid, c in chats.items() if w in names(c)]
    if len(exact) == 1:
        return exact[0], []
    if len(exact) > 1:
        return None, [chats[c].get("name", c) for c in exact]
    # "John" for "John Tan", or a first-word match.
    partial = [cid for cid, c in chats.items()
               if any(w in n.split() or n.startswith(w) for n in names(c))]
    if len(partial) == 1:
        return partial[0], []
    return None, [chats[c].get("name", c) for c in partial]


def ago(ts: float) -> str:
    s = max(0, int(time.time() - float(ts or 0)))
    if s < 90:
        return "just now"
    if s < 3600:
        return f"{s // 60} minutes ago"
    if s < 86400:
        h = s // 3600
        return f"{h} hour{'s' if h != 1 else ''} ago"
    d = s // 86400
    return f"{d} day{'s' if d != 1 else ''} ago"
