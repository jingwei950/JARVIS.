"""
Obsidian vault — lets JARVIS search, read and (carefully) write the user's notes.

The vault is plain Markdown on disk, so this plugin needs no Obsidian API, no
running Obsidian and no new library: it reads and writes the files directly.

Which vault
    The `vault_path` setting, or, when that is blank, the vault Obsidian itself
    has open (from Obsidian's own obsidian.json), else the one opened last.

What it may write
    Reading covers the whole vault. Writing is off unless `allow_writes` is on,
    and then only inside the folders listed in `writable_folders` (default
    "wiki, logs"), which matches the vault's own CLAUDE.md: root notes, Daily/,
    References/ and raw/ are the user's and are never changed. Nothing is ever
    deleted or renamed. A page the user wrote (`author: human` in its
    frontmatter) is never replaced, only appended to, and a page is never
    marked `status: verified`, because only the user does that.
"""
from __future__ import annotations

import datetime as _dt
import difflib
import json
import os
import re
import time
from pathlib import Path

NAMESPACE = "obsidian_vault"

PLUGIN = {
    "name": "obsidian_vault",
    "description": (
        "Search, read and write the user's Obsidian vault: their personal notes, "
        "projects, wiki pages and daily notes. Use it whenever the user asks "
        "about their notes, says 'check my notes', 'what did I write about', "
        "'in my vault', 'in Obsidian', or asks about their own projects, plans "
        "or ideas that their notes may cover; search first, then read the best "
        "hit before answering. Actions: search (needs query), read (needs note: "
        "a title or path), list (optional folder), recent (recently edited "
        "notes), write (needs note and content; mode create, append or replace) "
        "and log (append one line to the vault's wiki log). Writing only works "
        "in the folders the user allowed, normally wiki/ and logs/. For files "
        "outside the vault use file_controller instead."
    ),
    "brief": "Search, read and write the user's Obsidian notes.",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "search | read | list | recent | write | log",
            },
            "query": {
                "type": "STRING",
                "description": "search: words to look for in note titles and text",
            },
            "note": {
                "type": "STRING",
                "description": (
                    "read / write: the note's title or path inside the vault, "
                    "e.g. 'me' or 'wiki/jarvis-voice.md'"
                ),
            },
            "folder": {
                "type": "STRING",
                "description": "list: a folder inside the vault; blank for the top",
            },
            "content": {
                "type": "STRING",
                "description": "write: the Markdown to write. log: the line to add",
            },
            "mode": {
                "type": "STRING",
                "description": (
                    "write: create (new note, the default), append (add to the "
                    "end) or replace (rewrite a page JARVIS wrote)"
                ),
            },
        },
        "required": ["action"],
    },
}

PLUGIN_SETTINGS = {
    "namespace": NAMESPACE,
    "title": "Obsidian vault",
    "fields": [
        {"key": "vault_path", "label": "Vault folder", "type": "text",
         "placeholder": "Blank = the vault Obsidian has open"},
        {"key": "always_consult", "label": "Always consult the vault", "type": "toggle",
         "default": True},
        {"key": "allow_writes", "label": "Let JARVIS write notes", "type": "toggle",
         "default": True},
        {"key": "writable_folders", "label": "Folders JARVIS may write in",
         "type": "text", "default": "wiki, logs",
         "placeholder": "wiki, logs"},
    ],
    "action": {"label": "TEST VAULT", "run": lambda values: _test(values)},
}

_OBSIDIAN_JSON = Path.home() / "Library" / "Application Support" / "obsidian" / "obsidian.json"
_SKIP_DIRS = {".obsidian", ".trash", ".git", "node_modules"}
_MAX_FILE_BYTES = 1_000_000      # skip anything bigger when searching
_READ_LIMIT = 6000               # characters handed back to the model from one note
_SEARCH_BUDGET_S = 3.0           # stop scanning after this long, AGENTS.md: return fast
_WIKILINK_SAFE = re.compile(r"[^\w\- .()]+", re.UNICODE)


# ── settings and vault location ──────────────────────────────────────────────
def _settings() -> dict:
    try:
        from memory.config_manager import get_plugin_config
        return get_plugin_config(NAMESPACE)
    except Exception:
        return {}


def _detect_vault() -> Path | None:
    """The vault Obsidian has open, else the one it opened most recently."""
    try:
        data = json.loads(_OBSIDIAN_JSON.read_text(encoding="utf-8"))
    except Exception:
        return None
    vaults = [v for v in (data.get("vaults") or {}).values()
              if isinstance(v, dict) and v.get("path")]
    vaults.sort(key=lambda v: (bool(v.get("open")), v.get("ts", 0)), reverse=True)
    for v in vaults:
        p = Path(v["path"]).expanduser()
        if p.is_dir():
            return p
    return None


def _vault(settings: dict | None = None) -> Path | None:
    s = _settings() if settings is None else settings
    raw = str(s.get("vault_path") or "").strip()
    if raw:
        p = Path(raw).expanduser()
        return p if p.is_dir() else None
    return _detect_vault()


def _writable(settings: dict) -> list[str]:
    raw = settings.get("writable_folders", "wiki, logs")
    parts = [p.strip().strip("/") for p in str(raw or "").split(",")]
    return [p for p in parts if p and ".." not in p]


def _writes_on(settings: dict) -> bool:
    v = settings.get("allow_writes", True)
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


# ── finding notes ────────────────────────────────────────────────────────────
def _notes(vault: Path):
    for root, dirs, files in os.walk(vault):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not d.startswith("."))
        for f in sorted(files):
            if f.lower().endswith(".md"):
                yield Path(root) / f


def _rel(vault: Path, p: Path) -> str:
    return p.relative_to(vault).as_posix()


def _inside(vault: Path, p: Path) -> bool:
    try:
        p.resolve().relative_to(vault.resolve())
        return True
    except ValueError:
        return False


def _clean_ref(ref: str) -> str:
    """'[[wiki/jarvis|JARVIS]]' or 'wiki/jarvis.md' -> 'wiki/jarvis'."""
    ref = ref.strip().strip("[]").split("|")[0].split("#")[0].strip()
    ref = ref.replace("\\", "/").lstrip("/")
    if ref.lower().endswith(".md"):
        ref = ref[:-3]
    return ref


def _resolve(vault: Path, ref: str) -> Path | None:
    """Find an existing note from a path, a title, or something close to one."""
    key = _clean_ref(ref)
    if not key:
        return None
    direct = vault / f"{key}.md"
    if direct.is_file() and _inside(vault, direct):
        return direct
    all_notes = list(_notes(vault))
    low = key.lower()
    for p in all_notes:                                   # exact path, any case
        if _rel(vault, p)[:-3].lower() == low:
            return p
    stem = low.rsplit("/", 1)[-1]
    same = [p for p in all_notes if p.stem.lower() == stem]
    if same:                                              # shortest path wins
        return min(same, key=lambda p: len(_rel(vault, p)))
    stems = {p.stem.lower(): p for p in all_notes}
    close = difflib.get_close_matches(stem, list(stems), n=1, cutoff=0.6)
    if close:
        return stems[close[0]]
    hits = [p for p in all_notes if stem in p.stem.lower()]
    return min(hits, key=lambda p: len(p.stem)) if hits else None


def _read_text(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace")


def _split_frontmatter(text: str) -> tuple[dict, str]:
    """A small YAML-ish reader: enough for 'key: value' lines, no library needed."""
    if not text.startswith("---"):
        return {}, text
    end = text.find("\n---", 3)
    if end == -1:
        return {}, text
    meta = {}
    for line in text[3:end].splitlines():
        if ":" in line and not line.startswith((" ", "\t", "-")):
            k, v = line.split(":", 1)
            meta[k.strip().lower()] = v.strip().strip('"\'')
    body = text[end + 4:].lstrip("\n")
    return meta, body


# ── actions ──────────────────────────────────────────────────────────────────
def _search(vault: Path, query: str) -> str:
    words = [w for w in re.findall(r"\w+", query.lower()) if len(w) > 1]
    if not words:
        return "What should I search your notes for, sir?"
    started = time.monotonic()
    scored = []
    for p in _notes(vault):
        if time.monotonic() - started > _SEARCH_BUDGET_S:
            break
        try:
            if p.stat().st_size > _MAX_FILE_BYTES:
                continue
            text = _read_text(p)
        except OSError:
            continue
        rel = _rel(vault, p)
        low, name = text.lower(), rel.lower()
        found = [w for w in words if w in low or w in name]
        if not found:
            continue
        score = (len(found) * 10
                 + sum(low.count(w) for w in found)
                 + sum(15 for w in found if w in p.stem.lower())
                 + (25 if query.lower() in low else 0))
        scored.append((score, rel, _snippet(text, words)))
    if not scored:
        return f"Nothing in your vault mentions {query}."
    scored.sort(key=lambda s: -s[0])
    lines = [f"- {rel}: {snip}" for _, rel, snip in scored[:6]]
    more = f" ({len(scored) - 6} more)" if len(scored) > 6 else ""
    return (f"Found {len(scored)} notes about {query}{more}. "
            "Read the best one before answering.\n" + "\n".join(lines))


def _snippet(text: str, words: list[str], width: int = 160) -> str:
    _, body = _split_frontmatter(text)
    flat = re.sub(r"\s+", " ", body)
    low = flat.lower()
    pos = min((low.find(w) for w in words if w in low), default=0)
    start = max(0, pos - width // 3)
    snip = flat[start:start + width].strip()
    return ("..." if start else "") + snip + ("..." if start + width < len(flat) else "")


def _read(vault: Path, ref: str, player) -> str:
    if not ref.strip():
        return "Which note should I read, sir?"
    p = _resolve(vault, ref)
    if not p:
        return f"I couldn't find a note called {ref} in your vault."
    text = _read_text(p)
    rel = _rel(vault, p)
    if player:
        try:
            player.show_content(p.stem, text)
        except Exception:
            pass
    cut = text if len(text) <= _READ_LIMIT else (
        text[:_READ_LIMIT] + f"\n\n[... {len(text) - _READ_LIMIT} more characters]")
    return f"Note {rel}:\n{cut}"


def _list(vault: Path, folder: str) -> str:
    folder = _clean_ref(folder) if folder else ""
    base = (vault / folder) if folder else vault
    if not base.is_dir() or not _inside(vault, base):
        return f"There's no folder called {folder} in your vault."
    subdirs = sorted(d.name + "/" for d in base.iterdir()
                     if d.is_dir() and d.name not in _SKIP_DIRS and not d.name.startswith("."))
    notes = sorted(f.stem for f in base.iterdir() if f.is_file() and f.suffix.lower() == ".md")
    where = folder or "the top of your vault"
    if not subdirs and not notes:
        return f"{where} is empty."
    parts = []
    if subdirs:
        parts.append("Folders: " + ", ".join(subdirs[:30]))
    if notes:
        parts.append("Notes: " + ", ".join(notes[:50])
                     + (f" and {len(notes) - 50} more" if len(notes) > 50 else ""))
    return f"In {where}. " + ". ".join(parts) + "."


def _recent(vault: Path) -> str:
    notes = []
    for p in _notes(vault):
        try:
            notes.append((p.stat().st_mtime, _rel(vault, p)))
        except OSError:
            pass
    if not notes:
        return "Your vault has no notes yet."
    notes.sort(reverse=True)
    lines = [f"- {rel} ({_dt.datetime.fromtimestamp(t):%Y-%m-%d %H:%M})"
             for t, rel in notes[:8]]
    return "Your most recently edited notes:\n" + "\n".join(lines)


def _target_for_write(vault: Path, ref: str, settings: dict) -> tuple[Path | None, str]:
    """Where a write would land, or (None, reason) when it isn't allowed."""
    if not _writes_on(settings):
        return None, ("Writing to your vault is switched off. You can turn it on "
                      "in the plugin settings under Obsidian vault.")
    key = _clean_ref(ref)
    if not key or ".." in key.split("/"):
        return None, "I need a note name to write to, sir."
    allowed = _writable(settings)
    if not allowed:
        return None, "No folders are open for writing in the Obsidian settings."
    if "/" not in key:
        key = f"{allowed[0]}/{key}"                     # bare title -> first writable folder
    top = key.split("/", 1)[0]
    if not any(key == a or key.startswith(a + "/") or top == a for a in allowed):
        return None, (f"I'm only allowed to write in {_folders_phrase(allowed)} of "
                      f"your vault, so I left {key} alone.")
    parts = key.split("/")
    parts[-1] = _WIKILINK_SAFE.sub("-", parts[-1]).strip(" -.") or "untitled"
    target = vault / ("/".join(parts) + ".md")
    if not _inside(vault, target):
        return None, "That path points outside your vault, so I didn't write it."
    return target, ""


def _folders_phrase(folders: list[str]) -> str:
    names = [f"{f}/" for f in folders]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _wiki_frontmatter(today: str) -> str:
    return ("---\ntype: concept\ncategories: []\n"
            f"created: {today}\nupdated: {today}\n"
            "sources: []\nstatus: draft\nauthor: agent\n---\n")


def _never_verified(text: str) -> str:
    """Only the user marks a page verified."""
    return re.sub(r"(?mi)^(status:\s*)verified\s*$", r"\1draft", text)


def _touch_updated(text: str, today: str) -> str:
    if text.startswith("---"):
        return re.sub(r"(?m)^updated:.*$", f"updated: {today}", text, count=1)
    return text


def _write(vault: Path, ref: str, content: str, mode: str, settings: dict, player) -> str:
    if not content.strip():
        return "There's nothing to write, sir."
    target, why = _target_for_write(vault, ref, settings)
    if not target:
        return why
    mode = (mode or "create").strip().lower()
    if mode not in ("create", "append", "replace"):
        mode = "create"
    rel = _rel(vault, target)
    if mode != "create" and not target.exists() and "/" not in _clean_ref(ref):
        mine = _resolve(vault, ref)
        if mine and mine.stem.lower() == target.stem.lower():
            return (f"Your note {_rel(vault, mine)} is yours, so I won't change it. "
                    f"I can only write in {_folders_phrase(_writable(settings))}.")
    if mode == "replace" and rel.startswith("logs/"):
        return "logs/ is append-only, so I can add to that file but not rewrite it."
    today = _dt.date.today().isoformat()
    in_wiki = rel.startswith("wiki/")
    content = _never_verified(content.rstrip() + "\n")

    if target.exists():
        existing = _read_text(target)
        meta, _ = _split_frontmatter(existing)
        if mode == "create":
            return (f"{rel} already exists. Say append to add to it"
                    + ("" if meta.get("author") == "human" else ", or replace to rewrite it") + ".")
        if mode == "replace":
            if meta.get("author") == "human":
                return f"You wrote {rel} yourself, so I won't rewrite it. I can append to it instead."
            if in_wiki and not content.startswith("---"):
                created = meta.get("created") or today
                content = _wiki_frontmatter(today).replace(f"created: {today}",
                                                           f"created: {created}") + content
            new_text = content
        else:  # append
            new_text = _touch_updated(existing.rstrip("\n") + "\n\n" + content, today)
    else:
        if mode == "replace":
            mode = "create"
        new_text = content
        if in_wiki and not content.startswith("---"):
            new_text = _wiki_frontmatter(today) + content

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".jarvis-tmp")
        tmp.write_text(new_text, encoding="utf-8")
        os.replace(tmp, target)
    except OSError as e:
        return f"I couldn't write {rel}: {e}"
    if _read_text(target) != new_text:                   # AGENTS.md: check it happened
        return f"I tried to write {rel} but the file doesn't match what I wrote."

    verb = {"create": "Created", "append": "Added to", "replace": "Rewrote"}.get(mode, "Wrote")
    if in_wiki and rel != "wiki/log.md":
        _append_log(vault, f"jarvis {mode} | [[{rel[:-3]}]]", settings)
    if player:
        try:
            player.write_log(f"JARVIS: {verb.lower()} {rel} in your vault")
        except Exception:
            pass
    return f"{verb} {rel} in your vault."


def _append_log(vault: Path, line: str, settings: dict) -> bool:
    """One line in wiki/log.md, in the vault's own '## [date] kind | text' form."""
    target, _ = _target_for_write(vault, "wiki/log", settings)
    if not target:
        return False
    line = re.sub(r"\s+", " ", line).strip()
    entry = f"## [{_dt.date.today().isoformat()}] {line}\n"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        prefix = ""
        if target.exists():
            prev = _read_text(target)
            prefix = "" if prev.endswith("\n") else "\n"
        with target.open("a", encoding="utf-8") as fh:
            fh.write(prefix + entry)
        return True
    except OSError:
        return False


def _on(settings: dict, key: str, default: bool = True) -> bool:
    v = settings.get(key, default)
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def _profile_note(vault: Path) -> Path | None:
    """The note that describes the user: me.md by the vault's own convention."""
    for name in ("me.md", "Me.md", "About me.md", "about-me.md"):
        p = vault / name
        if p.is_file():
            return p
    return None


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "\n[...]"


def prompt_context() -> str:
    """Added to JARVIS's instructions at the start of every session, so the vault
    is consulted by default rather than only when the user says 'my notes'."""
    try:
        settings = _settings()
        if not _on(settings, "always_consult"):
            return ""
        vault = _vault(settings)
        if not vault:
            return ""
        lines = [
            "[OBSIDIAN VAULT]",
            f"The user keeps their notes in an Obsidian vault called '{vault.name}'. "
            "It is your long-term knowledge about them. Always refer to it: before "
            "answering anything about the user, their projects, plans, ideas, "
            "preferences, people or past decisions, call obsidian_vault with "
            "action 'search' and then 'read' the best note, and base your answer "
            "on what it says. Mention which note you used. If the vault has "
            "nothing on it, say so and answer from general knowledge. "
            "Do not search the vault for plain chit-chat or for things that have "
            "nothing to do with the user (weather, maths, general facts).",
        ]
        if _writes_on(settings) and _writable(settings):
            lines.append(
                f"You may write only in {_folders_phrase(_writable(settings))} of "
                "the vault. When something from the conversation is worth keeping "
                "as a note, offer to file it there as a wiki page.")
        profile = _profile_note(vault)
        if profile:
            _, body = _split_frontmatter(_read_text(profile))
            lines.append(f"\nFrom {profile.name} (the user's profile, written by them):\n"
                         + _clip(body, 2500))
        index = vault / "wiki" / "index.md"
        if index.is_file():
            _, body = _split_frontmatter(_read_text(index))
            lines.append("\nFrom wiki/index.md (what the wiki covers):\n" + _clip(body, 1500))
        return "\n".join(lines)
    except Exception:
        return ""


def _test(values: dict) -> tuple[bool, str]:
    vault = _vault(values or {})
    if not vault:
        return False, "No vault found. Put the vault's folder in the first box."
    count = sum(1 for _ in _notes(vault))
    writes = (f"writes allowed in {_folders_phrase(_writable(values))}"
              if _writes_on(values) else "read only")
    return True, f"{vault.name}: {count} notes, {writes}."


# ── entry point ──────────────────────────────────────────────────────────────
def run(parameters: dict, player=None, session_memory=None) -> str:
    try:
        params = parameters or {}
        action = str(params.get("action") or "search").strip().lower()
        settings = _settings()
        vault = _vault(settings)
        if not vault:
            return ("I can't find your Obsidian vault, sir. Set its folder in the "
                    "plugin settings under Obsidian vault.")
        if action == "search":
            return _search(vault, str(params.get("query") or params.get("note") or ""))
        if action == "read":
            return _read(vault, str(params.get("note") or params.get("query") or ""), player)
        if action == "list":
            return _list(vault, str(params.get("folder") or ""))
        if action == "recent":
            return _recent(vault)
        if action == "write":
            return _write(vault, str(params.get("note") or ""), str(params.get("content") or ""),
                          str(params.get("mode") or "create"), settings, player)
        if action == "log":
            text = str(params.get("content") or params.get("query") or "").strip()
            if not text:
                return "What should I add to the log, sir?"
            if not _writes_on(settings):
                return "Writing to your vault is switched off in the plugin settings."
            return ("Added that to your wiki log." if _append_log(vault, text, settings)
                    else "I couldn't add that to your wiki log.")
        return f"I don't know the vault action {action}. I can search, read, list, recent, write or log."
    except Exception as e:
        return f"Sir, the Obsidian vault plugin failed: {e}"
