"""
memory/memory_sync.py — one memory on every computer, through a synced folder.

HOW IT WORKS
    Point every machine at the same folder that a sync tool keeps identical —
    Syncthing, Dropbox, Google Drive, iCloud Drive. Each machine writes ONE file
    there, named after itself (MacBook-Air.json), and only ever reads the
    others'. Two machines never write the same file, so the sync tool never has
    a conflict to resolve and never leaves a "conflict copy" behind.

    Each file records every fact this machine knows, with the time it last
    changed, and a tombstone for every fact that was forgotten:

        {"machine": "MacBook-Air", "entries": {
            "preferences/coffee": {"ts": 1765000000.0, "data": {"value": ...}},
            "notes/old_wifi":     {"ts": 1765000100.0, "deleted": true}}}

    Merging is fact by fact: for each fact the newest change, from whichever
    machine, wins. A tombstone is a change too, so a fact forgotten on one
    machine is not brought back by another that still had it.

    memory/long_term.json stays exactly what it was: this machine's working
    copy, which every other module reads and writes as before. sync() runs
    whenever memory is loaded or saved. It notices what changed in the working
    copy since the last sync (even changes made by code that writes the file
    directly), stamps those, takes in newer changes from the other machines and
    rewrites the working copy only if something arrived.

    Clocks: "newest" is each machine's own clock. Computers that sync time over
    the network are within a second of each other, which is plenty for facts
    a person says out loud.

WHERE THE FOLDER IS
    The setting memory_sync_dir (config_manager.get_memory_sync_dir). Blank
    means find it: first the folder Syncthing on this machine shares under the
    ID "jarvis-memory", wherever it was accepted (Syncthing puts an accepted
    folder in the home folder under its label, e.g. "JARVIS memory" in your user folder on Windows);
    then ~/Sync/JARVIS-memory, ~/JARVIS memory or ~/JARVIS-memory if one exists.
    Otherwise this machine does not sync. Set it by hand from a terminal:

        python -m memory.memory_sync --dir ~/Sync/JARVIS-memory
        python -m memory.memory_sync --status
        python -m memory.memory_sync --off
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import sys
import threading
import time
from pathlib import Path

DEFAULT_DIR = Path.home() / "Sync" / "JARVIS-memory"
SYNCTHING_FOLDER_ID = "jarvis-memory"
_FALLBACK_DIRS = (DEFAULT_DIR, Path.home() / "JARVIS memory", Path.home() / "JARVIS-memory")
TOMBSTONE_DAYS = 180          # a forgotten fact's tombstone outlives any offline laptop
_LIST_PREFIX = "#"            # entry key for an item of a list category: "sessions/#<hash>"
_WHOLE = "*"                  # entry key for a category that is neither dict nor list

_lock = threading.RLock()
_last_sig: tuple | None = None   # file stamps at the last sync, to skip work when nothing moved
_found: tuple[float, Path | None] = (0.0, None)   # (when looked up, folder) for the blank setting
_FOUND_TTL = 60.0


# ── Settings ──────────────────────────────────────────────────────────────────

def _syncthing_configs() -> list[Path]:
    """Where Syncthing keeps config.xml on each system, newest layout first."""
    home = Path.home()
    out = []
    if sys.platform == "win32":
        for var in ("LOCALAPPDATA", "APPDATA"):
            base = os.environ.get(var)
            if base:
                out.append(Path(base) / "Syncthing" / "config.xml")
                # SyncTrayzor runs its own copy of Syncthing with its own home.
                out.append(Path(base) / "SyncTrayzor" / "syncthing" / "config.xml")
    elif sys.platform == "darwin":
        out.append(home / "Library" / "Application Support" / "Syncthing" / "config.xml")
    else:
        state = os.environ.get("XDG_STATE_HOME") or str(home / ".local" / "state")
        conf = os.environ.get("XDG_CONFIG_HOME") or str(home / ".config")
        out += [Path(state) / "syncthing" / "config.xml", Path(conf) / "syncthing" / "config.xml"]
    return out


def syncthing_folder(folder_id: str = SYNCTHING_FOLDER_ID) -> Path | None:
    """The path this machine's Syncthing shares `folder_id` at, read from its
    config.xml, or None. Reading the file needs no API key and works whether or
    not Syncthing is running."""
    import xml.etree.ElementTree as ET
    for cfg in _syncthing_configs():
        try:
            root = ET.parse(cfg).getroot()
        except (OSError, ET.ParseError):
            continue
        for folder in root.iter("folder"):
            if folder.get("id") == folder_id and folder.get("path"):
                return Path(os.path.expanduser(folder.get("path"))).resolve()
    return None


def _find_dir() -> Path | None:
    global _found
    when, path = _found
    if time.monotonic() - when < _FOUND_TTL and when:
        return path
    path = syncthing_folder()
    if path is None or not path.is_dir():
        path = next((p for p in _FALLBACK_DIRS if p.is_dir()), None)
    _found = (time.monotonic(), path)
    return path


def sync_dir() -> Path | None:
    """The synced folder, or None when this machine does not sync."""
    try:
        from memory.config_manager import get_memory_sync_dir
        configured = get_memory_sync_dir()
    except Exception:
        configured = ""
    if configured == "off":
        return None
    if configured:
        path = Path(os.path.expanduser(configured))
        return path if path.is_dir() else None
    return _find_dir()


def machine_name() -> str:
    try:
        from memory.config_manager import get_memory_sync_machine
        name = get_memory_sync_machine()
    except Exception:
        name = ""
    if not name:
        name = socket.gethostname().split(".")[0] or "machine"
    return re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-") or "machine"


# ── Flattening memory into facts and back ────────────────────────────────────

def _item_key(item) -> str:
    raw = json.dumps(item, sort_keys=True, ensure_ascii=False)
    return _LIST_PREFIX + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def flatten(memory: dict) -> dict[str, object]:
    """{"category/key": value} for every fact in the memory dict."""
    out: dict[str, object] = {}
    for cat, items in (memory or {}).items():
        if isinstance(items, dict):
            for key, entry in items.items():
                out[f"{cat}/{key}"] = entry
        elif isinstance(items, list):
            for item in items:
                out[f"{cat}/{_item_key(item)}"] = item
        else:
            out[f"{cat}/{_WHOLE}"] = items
    return out


def unflatten(entries: dict[str, dict]) -> dict:
    """Rebuild the memory dict from live (not deleted) records. List items are
    put back in the order they were first written."""
    memory: dict = {}
    lists: dict[str, list] = {}
    for ck, rec in entries.items():
        if rec.get("deleted"):
            continue
        cat, _, key = ck.partition("/")
        if key == _WHOLE:
            memory[cat] = rec.get("data")
        elif key.startswith(_LIST_PREFIX):
            lists.setdefault(cat, []).append(rec)
        else:
            bucket = memory.setdefault(cat, {})
            if isinstance(bucket, dict):
                bucket[key] = rec.get("data")
    for cat, recs in lists.items():
        recs.sort(key=lambda r: (r.get("born", r.get("ts", 0)), r.get("ts", 0)))
        memory[cat] = [r.get("data") for r in recs]
    return memory


# ── Files ─────────────────────────────────────────────────────────────────────

class _Unreadable(Exception):
    """A file that exists but could not be read this time — on Windows, usually
    Syncthing or an antivirus holding it for a moment."""


def _read_json(path: Path, strict: bool = False) -> dict | None:
    """The file's JSON object, or None if it is missing or not an object. With
    strict, a file that exists but cannot be read after a few tries raises
    _Unreadable instead of looking like an empty file."""
    last = None
    for attempt in range(5):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            last = e
            time.sleep(0.05 * (attempt + 1))
    if strict:
        raise _Unreadable(f"{path.name}: {last}")
    return None


def _write_json(path: Path, data: dict) -> None:
    """Write through a temp file and one rename, so neither the app nor the sync
    tool ever reads half a file. The folder's .stignore skips *.tmp. On Windows
    the rename fails while another program has the file open, so it is retried
    for about a second before giving up."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    for attempt in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.05)


def _others(folder: Path, me: str) -> list[Path]:
    # Skip conflict copies a sync tool may still make if two machines were
    # ever given the same name ("x.sync-conflict-...json", "x (1).json").
    return [p for p in sorted(folder.glob("*.json"))
            if p.stem != me and ".sync-conflict-" not in p.name and " (" not in p.name]


def _signature(memory_path: Path, folder: Path) -> tuple:
    stamps = []
    for p in [memory_path, *sorted(folder.glob("*.json"))]:
        try:
            st = p.stat()
            stamps.append((p.name, st.st_mtime_ns, st.st_size))
        except OSError:
            stamps.append((p.name, 0, 0))
    return tuple(stamps)


# ── The sync itself ───────────────────────────────────────────────────────────

def merge(mine: dict[str, dict], local: dict, others: list[dict], now: float) -> tuple[dict, bool]:
    """Pure merge step, kept free of files so it can be tested.

    mine    — this machine's records from its last sync
    local   — the working copy as it is now (memory dict)
    others  — the other machines' records
    Returns (records, changed)."""
    records = {ck: dict(rec) for ck, rec in mine.items() if isinstance(rec, dict)}
    changed = False
    # A machine joining for the first time has never synced, so "changed since
    # the last sync" means nothing for it. Its facts are dated by when they were
    # saved instead of now — otherwise a laptop that sat in a drawer would bring
    # back every fact the others have since changed or forgotten.
    first_join = not records

    # 1. What changed here since the last sync gets stamped now.
    flat = flatten(local)
    for ck, value in flat.items():
        rec = records.get(ck)
        if rec is None or rec.get("deleted") or rec.get("data") != value:
            new = {"ts": _saved_ts(value) if first_join else now, "data": value}
            if rec is not None and "born" in rec and not rec.get("deleted"):
                new["born"] = rec["born"]
            elif ck.partition("/")[2].startswith(_LIST_PREFIX):
                new["born"] = now
            records[ck] = new
            changed = True
    for ck, rec in list(records.items()):
        if not rec.get("deleted") and ck not in flat:
            records[ck] = {"ts": now, "deleted": True}
            changed = True

    # 2. Newer changes from other machines win, fact by fact.
    for theirs in others:
        for ck, rec in theirs.items():
            if not isinstance(rec, dict) or not isinstance(rec.get("ts"), (int, float)):
                continue
            ours = records.get(ck)
            if ours is None or rec["ts"] > ours.get("ts", 0):
                records[ck] = dict(rec)
                changed = True

    # 3. Old tombstones are dropped once every machine has surely seen them.
    cutoff = now - TOMBSTONE_DAYS * 86400
    for ck in [ck for ck, r in records.items() if r.get("deleted") and r.get("ts", 0) < cutoff]:
        del records[ck]
        changed = True
    return records, changed


def _saved_ts(value) -> float:
    """When a fact was saved, from its own "updated" / "date" field (a day), or
    0 when it carries none. Used only for a machine's very first sync."""
    if isinstance(value, dict):
        day = value.get("updated") or value.get("date") or value.get("added") or ""
        try:
            return time.mktime(time.strptime(str(day)[:10], "%Y-%m-%d"))
        except (ValueError, OverflowError):
            pass
    return 0.0


def sync(memory_path: Path, force: bool = False) -> bool:
    """Bring the working copy and this machine's file in the synced folder up
    to date. Returns True if the working copy was rewritten. Never raises: a
    sync problem must not stop the assistant remembering on this machine."""
    global _last_sig
    folder = sync_dir()
    if folder is None:
        return False
    with _lock:
        try:
            sig = _signature(memory_path, folder)
            if not force and sig == _last_sig:
                return False
            me = machine_name()
            mine_path = folder / f"{me}.json"
            # This machine's own file and the working copy must be read for
            # real: taken for empty, every fact would look new or forgotten.
            mine = (_read_json(mine_path, strict=True) or {}).get("entries") or {}
            local = _read_json(memory_path, strict=True) or {}
            others, complete = [], True
            for p in _others(folder, me):
                try:
                    entries = (_read_json(p, strict=True) or {}).get("entries")
                except _Unreadable:
                    complete = False          # take it in next time
                    continue
                if isinstance(entries, dict):
                    others.append(entries)

            records, changed = merge(mine, local, others, time.time())
            if changed or not mine_path.exists():
                _write_json(mine_path, {"machine": me, "version": 1,
                                        "written": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                                        "entries": records})
            merged = unflatten(records)
            rewrote = False
            if flatten(merged) != flatten(local) or _order(merged) != _order(local):
                _write_json(memory_path, merged)
                rewrote = True
            _last_sig = _signature(memory_path, folder) if complete else None
            return rewrote
        except Exception as e:
            print(f"[MemorySync] ⚠️ sync failed: {e}")
            return False


def _order(memory: dict) -> dict:
    return {c: [_item_key(i) for i in v] for c, v in (memory or {}).items() if isinstance(v, list)}


def status(memory_path: Path) -> str:
    folder = sync_dir()
    if folder is None:
        from memory.config_manager import get_memory_sync_dir
        if get_memory_sync_dir() == "off":
            return "Memory sync is switched off on this machine (--off)."
        return ("Memory sync is off: no synced folder found. Looked for the Syncthing "
                f"folder with ID '{SYNCTHING_FOLDER_ID}' and for "
                + ", ".join(str(p) for p in _FALLBACK_DIRS) + ". Set one with "
                "`python -m memory.memory_sync --dir <synced folder>`.")
    me = machine_name()
    lines = [f"Memory sync folder: {folder}", f"This machine: {me}"]
    for p in sorted(folder.glob("*.json")):
        data = _read_json(p) or {}
        entries = data.get("entries") or {}
        live = sum(1 for r in entries.values() if isinstance(r, dict) and not r.get("deleted"))
        lines.append(f"  {p.stem}{' (this machine)' if p.stem == me else ''}: "
                     f"{live} facts, last written {data.get('written', '?')}")
    return "\n".join(lines)


def _main(argv: list[str]) -> int:
    import argparse
    from memory.config_manager import save_memory_sync_dir
    from memory.memory_manager import MEMORY_PATH
    ap = argparse.ArgumentParser(prog="python -m memory.memory_sync")
    ap.add_argument("--dir", help="the synced folder to keep memory in")
    ap.add_argument("--off", action="store_true", help="stop syncing on this machine")
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args(argv)
    if a.off:
        save_memory_sync_dir("off")
    elif a.dir:
        folder = Path(os.path.expanduser(a.dir)).resolve()
        folder.mkdir(parents=True, exist_ok=True)
        save_memory_sync_dir(str(folder))
    if a.dir or a.off or a.status or not argv:
        if sync_dir() is not None:
            sync(MEMORY_PATH, force=True)
        print(status(MEMORY_PATH))
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
