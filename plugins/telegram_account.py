"""
Telegram on the user's OWN account, through Telegram's official API (MTProto),
using Telethon.

The user speaks, JARVIS writes the message in their words and sends it from
their account, to anyone they chat with. It also reads unread and recent
messages and lists chats. Nothing goes out until the user has heard the draft
and said yes: `send` and `reply` return a preview first and only send when
called again with confirmed=true.

One-time setup
  1. Get an api_id and api_hash at https://my.telegram.org → API development tools.
  2. Paste them and the phone number into ⚙ PLUGIN SETTINGS → Telegram account.
  3. Sign in once from a terminal in the JARVIS folder:
         python -m plugins._telegram_login
     Telegram sends a code to the Telegram app; type it there, plus the 2-step
     password if the account has one. The password is never stored.

The login lives in config/telegram/jarvis.session. It is gitignored: whoever
has that file has the account. Ending it: Telegram → Settings → Devices.
Only the sign-in script writes that file; JARVIS reads it into memory and
re-reads it when it changes, so signing in while JARVIS runs just works.

Threading: Telethon is asyncio. The client lives on its own event loop in a
daemon thread; run() (on a JARVIS worker thread) hands it coroutines and waits
with a deadline, so a slow Telegram never holds a tool call for long.

Settings, in plugin_config["telegram_account"]:
    api_id, api_hash   from my.telegram.org
    phone              the account's number, with country code (+65...)
"""
from __future__ import annotations

import asyncio
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

NAMESPACE = "telegram_account"
_TIMEOUT = 20            # seconds one tool call may wait on Telegram
_MAX_LEN = 4096          # Telegram's limit for one text message
_DIALOG_CACHE_S = 60

SAY_NO_LIB = ("The Telegram plugin needs Telethon. Install it with: "
              "pip install telethon")
SAY_NO_KEYS = ("Telegram isn't set up yet. Put the api_id and api_hash from "
               "my.telegram.org, and your phone number, into JARVIS's plugin "
               "settings under Telegram account.")
SAY_SIGN_IN = ("JARVIS isn't signed in to your Telegram yet. In a terminal in "
               "the JARVIS folder, run: python -m plugins._telegram_login")
SAY_SIGNED_OUT = ("Telegram signed JARVIS out, probably from Settings, Devices. "
                  "Sign in again with: python -m plugins._telegram_login")
SAY_BAD_KEYS = ("Telegram turned down the api_id and api_hash. Copy them again "
                "from my.telegram.org into JARVIS's plugin settings.")
SAY_UNREACHABLE = "I couldn't reach Telegram. Check the internet connection."

PLUGIN = {
    "name": "telegram_account",
    "description": (
        "Send and read Telegram messages on the user's OWN Telegram account, to "
        "and from anyone they chat with. Use this, not send_message, for any "
        "Telegram request. "
        "action='send' with to (contact or group name, @username, phone number, "
        "or 'me' for Saved Messages) and text; action='reply' with text answers "
        "whoever wrote last, or the chat in to; action='unread' reads new "
        "messages; action='read' reads the last messages of one chat (to, limit); "
        "action='chats' lists recent chats; action='mark_read' marks a chat (to) "
        "as read. "
        "WRITING: when the user dictates or describes a message ('tell Alice I'll "
        "be 10 minutes late, the train broke down'), write text as the user "
        "would type it to that person: first person, natural, in the language "
        "they spoke, keeping every fact they gave and adding none. "
        "SENDING: first call send/reply WITHOUT confirmed; it returns a preview. "
        "The preview also puts the draft in that chat's message box in the user's "
        "Telegram app. Read the preview to the user and call again with the same "
        "to and text and confirmed=true only after they clearly say yes. If they "
        "change it, preview again. If they say no or cancel, call action='cancel' "
        "to take the draft back. Never set confirmed=true on the first call."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING",
                       "enum": ["send", "reply", "cancel", "unread", "read", "chats", "mark_read"],
                       "description": "What to do"},
            "to": {"type": "STRING",
                   "description": "Chat: contact or group name, @username, +phone, or 'me'"},
            "text": {"type": "STRING", "description": "The message, written as the user would send it"},
            "limit": {"type": "INTEGER", "description": "How many messages to read (default 5, max 20)"},
            "confirmed": {"type": "BOOLEAN",
                          "description": "true only after the user approved the preview"},
        },
        "required": ["action"],
    },
    "tier": "extra",
    "brief": "Send and read Telegram messages on the user's own account.",
}

PLUGIN_SETTINGS = {
    "namespace": NAMESPACE,
    "title": "Telegram account",
    "fields": [
        {"key": "api_id", "label": "api_id (my.telegram.org)", "type": "text",
         "placeholder": "1234567"},
        {"key": "api_hash", "label": "api_hash (my.telegram.org)", "type": "password"},
        {"key": "phone", "label": "Phone number", "type": "text",
         "placeholder": "+65 9123 4567"},
    ],
    "action": {"label": "CHECK SIGN-IN", "run": lambda values: _test(values)},
}


class _Say(Exception):
    """Stop and say this sentence."""


# ── Settings and the client ───────────────────────────────────────────────────

def session_path() -> Path:
    from memory.config_manager import BASE_DIR
    return BASE_DIR / "config" / "telegram" / "jarvis"


def settings(values: dict | None = None) -> tuple[int, str, str]:
    """(api_id, api_hash, phone); raises _Say when they are missing."""
    if values is None:
        from memory import config_manager
        values = config_manager.get_plugin_config(NAMESPACE)
    raw_id = re.sub(r"\D", "", str(values.get("api_id") or ""))
    api_hash = str(values.get("api_hash") or "").strip()
    phone = re.sub(r"[^\d+]", "", str(values.get("phone") or ""))
    if not raw_id or not api_hash:
        raise _Say(SAY_NO_KEYS)
    return int(raw_id), api_hash, phone


class _Runner:
    """One Telethon client on one event loop, in a daemon thread."""

    def __init__(self):
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client = None
        self._key = None

    def _ensure_loop(self):
        if self._loop and self._loop.is_running():
            return
        self._loop = asyncio.new_event_loop()
        ready = threading.Event()

        def serve(loop=self._loop):
            asyncio.set_event_loop(loop)
            loop.call_soon(ready.set)
            loop.run_forever()

        threading.Thread(target=serve, name="telegram-account", daemon=True).start()
        ready.wait(5)

    async def _drop(self):
        client, self._client, self._key = self._client, None, None
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass

    def call(self, fn, values: dict | None = None, timeout: float = _TIMEOUT):
        """Run `await fn(client)` on the client's loop and return its result."""
        try:
            import telethon  # noqa: F401
        except ImportError:
            raise _Say(SAY_NO_LIB)
        api_id, api_hash, _ = settings(values)
        with self._lock:
            self._ensure_loop()
            loop = self._loop

        async def go():
            # JARVIS never writes the session file. It loads a copy into memory
            # (StringSession) and re-reads the file whenever it changes. The
            # file belongs to `_telegram_login`: if a running JARVIS wrote its
            # own unsigned copy back, it would wipe a login made meanwhile.
            from telethon import TelegramClient
            from telethon.sessions import SQLiteSession, StringSession
            file = session_path().with_suffix(".session")
            if not file.exists():
                raise _Say(SAY_SIGN_IN)
            key = (api_id, api_hash, file.stat().st_mtime)
            if self._client is None or self._key != key:
                await self._drop()
                disk = SQLiteSession(str(session_path()))
                try:
                    saved = StringSession.save(disk)
                finally:
                    disk.close()
                if not saved:
                    raise _Say(SAY_SIGN_IN)
                self._client = TelegramClient(StringSession(saved), api_id, api_hash)
                self._key = key
            client = self._client
            if not client.is_connected():
                await client.connect()
            if not await client.is_user_authorized():
                # Forget it, so a sign-in made after this is picked up next time.
                await self._drop()
                raise _Say(SAY_SIGN_IN)
            return await fn(client)

        fut = asyncio.run_coroutine_threadsafe(go(), loop)
        try:
            return fut.result(timeout)
        except TimeoutError:
            fut.cancel()
            raise _Say("Telegram is taking too long to answer. Try again in a moment.")


_runner = _Runner()


def _call(fn, values: dict | None = None):
    """Seam for the tests: they replace this with a fake client."""
    return _runner.call(fn, values)


# ── Words ─────────────────────────────────────────────────────────────────────

def fold(text) -> str:
    t = str(text or "").casefold().strip().lstrip("@")
    t = re.sub(r"['’‘`]", "", t)
    return " ".join(t.split())


def ago(when) -> str:
    if isinstance(when, datetime):
        ts = when.replace(tzinfo=when.tzinfo or timezone.utc).timestamp()
    else:
        ts = float(when or 0)
    s = max(0, int(time.time() - ts))
    if s < 90:
        return "just now"
    if s < 3600:
        return f"{s // 60} minutes ago"
    if s < 86400:
        h = s // 3600
        return f"{h} hour{'s' if h != 1 else ''} ago"
    d = s // 86400
    return f"{d} day{'s' if d != 1 else ''} ago"


def _sentence(t: str) -> str:
    t = t.strip()
    return t if t.endswith((".", "!", "?", "…")) else t + "."


def _person(entity) -> str:
    if entity is None:
        return "Someone"
    if getattr(entity, "title", None):
        return entity.title
    name = " ".join(x for x in (getattr(entity, "first_name", None),
                                getattr(entity, "last_name", None)) if x)
    return name or ("@" + entity.username if getattr(entity, "username", None) else "Someone")


def _body(m) -> str:
    text = (getattr(m, "message", None) or "").strip()
    for attr, label in (("photo", "a photo"), ("voice", "a voice message"),
                        ("video_note", "a video message"), ("video", "a video"),
                        ("audio", "an audio file"), ("sticker", "a sticker"),
                        ("gif", "a GIF"), ("poll", "a poll"), ("geo", "a location"),
                        ("contact", "a contact"), ("document", "a file")):
        if getattr(m, attr, None):
            return f"[{label}] {text}".strip()
    return text or "[a message I can't read out]"


def _say_messages(msgs, chat_name: str | None = None, group: bool = False) -> str:
    parts = []
    for m in msgs:
        who = "You" if getattr(m, "out", False) else _person(getattr(m, "sender", None))
        where = f" in {chat_name}" if group and chat_name else ""
        parts.append(_sentence(f"{who}{where}, {ago(m.date)}: {_body(m)}"))
    return " ".join(parts)


def _is_group(dialog) -> bool:
    return bool(getattr(dialog, "is_group", False))


def _is_broadcast(dialog) -> bool:
    return bool(getattr(dialog, "is_channel", False)) and not _is_group(dialog)


# ── Finding a chat ────────────────────────────────────────────────────────────

_dialog_cache: dict = {"at": 0.0, "list": None}


async def _dialogs(client, fresh: bool = False):
    if fresh or not _dialog_cache["list"] or time.time() - _dialog_cache["at"] > _DIALOG_CACHE_S:
        _dialog_cache["list"] = list(await client.get_dialogs(limit=200))
        _dialog_cache["at"] = time.time()
    return _dialog_cache["list"]


def _match_tiers(dialog) -> list[list[str]]:
    """The dialog's names, best first: the name shown in the chat list, then
    @username, then first name. A tier that matches wins over the ones after
    it, so "Sindy" picks the chat named Sindy over Sindy Fratiska, whose
    first name is also Sindy."""
    e = getattr(dialog, "entity", None)
    return [[fold(dialog.name)],
            [fold(getattr(e, "username", None))],
            [fold(getattr(e, "first_name", None))]]


async def _find(client, to: str):
    """(entity, display name). Raises _Say when there is no clear match."""
    to = str(to or "").strip()
    w = fold(to)
    if not w:
        raise _Say("Who is it for?")
    if w in ("me", "myself", "saved messages", "my saved messages"):
        return "me", "your Saved Messages"
    if to.startswith("@") or re.fullmatch(r"\+?[\d\s\-]{7,}", to):
        handle = re.sub(r"[\s\-]", "", to)
        try:
            e = await client.get_entity(handle)
            return e, _person(e)
        except (ValueError, TypeError):
            raise _Say(f"I couldn't find {to} on Telegram. A phone number only works "
                       "for someone in your contacts.")
    dialogs = await _dialogs(client)

    def pick(found):
        if not found:
            return None
        names = list(dict.fromkeys(d.name for d in found))
        if len(names) == 1:
            return found[0].entity, found[0].name
        raise _Say(f"Which one: {', '.join(names[:5])}? Say the full name.")

    for tier in range(3):
        hit = pick([d for d in dialogs if w in _match_tiers(d)[tier]])
        if hit:
            return hit
    # "Alice" for "Alice Tan", or the start of a name.
    hit = pick([d for d in dialogs
                if any(w in n.split() or n.startswith(w)
                       for t in _match_tiers(d) for n in t if n)])
    if hit:
        return hit
    raise _Say(f"I don't see a chat with {to} on Telegram. Try their @username, "
               "or the name as it shows in your chat list.")


# ── Actions ───────────────────────────────────────────────────────────────────

# The draft the user last heard. A confirmed send must match it, so a model
# that skips the preview, or a "reply" whose last sender changed in between,
# can never send something or to someone the user did not hear.
_pending: dict = {}
_PENDING_S = 15 * 60


def _send(p: dict, reply: bool, player=None) -> str:
    text = str(p.get("text") or "").strip()
    to = str(p.get("to") or "").strip()
    if not text:
        return "What should the message say?"
    if len(text) > _MAX_LEN:
        return f"That's too long for one Telegram message; keep it under {_MAX_LEN} characters."
    if not to and not reply:
        return "Who should I send it to on Telegram?"

    pend = _pending.copy()
    if (p.get("confirmed") and pend and time.time() - pend["at"] < _PENDING_S
            and pend["text"] == text and (not to or fold(to) in pend["keys"])):
        async def send(client):
            # clear_draft: the draft JARVIS put in the chat's box goes with it.
            return await client.send_message(pend["entity"], text, clear_draft=True)

        msg = _call(send)
        _pending.clear()
        if not getattr(msg, "id", None):
            return "Telegram didn't confirm the message, so I can't say it went."
        _dialog_cache["list"] = None
        return f"Sent to {pend['name']} on Telegram."

    async def target(client):
        if to:
            return await _find(client, to)
        for d in await _dialogs(client, fresh=True):
            m = getattr(d, "message", None)
            if m is not None and not getattr(m, "out", False) and not _is_broadcast(d):
                return d.entity, d.name
        raise _Say("I don't see anyone who wrote to you recently. Who should it go to?")

    old = _pending.get("entity")

    async def draft(client):
        entity, name = await target(client)
        # A draft left in another chat by an earlier preview is taken back.
        if old is not None and old != entity:
            await _save_draft(client, old, "")
        return entity, name, await _save_draft(client, entity, text)

    entity, name, drafted = _call(draft)
    _pending.clear()
    _pending.update({"text": text, "entity": entity, "name": name, "at": time.time(),
                     "keys": {fold(to), fold(name)} - {""}})
    if player is not None:
        try:
            player.show_content(f"Telegram to {name}", text)
        except Exception:
            pass
    lead = ("That isn't the draft you heard, so here it is first. "
            if p.get("confirmed") else "")
    where = " It's in the chat as a draft in your Telegram app too." if drafted else ""
    return f"{lead}Ready to send to {name} on Telegram: \"{text}\".{where} Shall I send it?"


async def _save_draft(client, entity, text: str) -> bool:
    """Put `text` in the chat's message box on all the user's Telegram apps
    (Telegram's cloud drafts); "" clears it. Best effort: a draft that can't
    be saved never stops the preview."""
    try:
        from telethon.tl.functions.messages import SaveDraftRequest
        peer = await client.get_input_entity(entity)
        return bool(await client(SaveDraftRequest(peer=peer, message=text)))
    except Exception as e:
        print(f"[telegram_account] draft not saved: {e!r}")
        return False


def _cancel(p: dict) -> str:
    pend = _pending.copy()
    _pending.clear()
    if not pend:
        return "There's no Telegram draft waiting."

    async def go(client):
        await _save_draft(client, pend["entity"], "")

    _call(go)
    return f"Discarded the draft to {pend['name']}. Nothing was sent."


def _unread(p: dict) -> str:
    async def go(client):
        found = []
        for d in await _dialogs(client, fresh=True):
            n = int(getattr(d, "unread_count", 0) or 0)
            if n <= 0 or _is_broadcast(d) or getattr(d, "archived", False):
                continue
            msgs = list(await client.get_messages(d.entity, limit=min(n, 5)))
            found.append((d, n, list(reversed(msgs))))
        return found

    found = _call(go)
    if not found:
        return "No new Telegram messages."
    total = sum(n for _, n, _ in found)
    head = (f"{total} new Telegram message{'s' if total != 1 else ''} "
            f"in {len(found)} chat{'s' if len(found) != 1 else ''}. ")
    parts = []
    for d, n, msgs in found[:6]:
        said = _say_messages(msgs, d.name, _is_group(d))
        more = f" Plus {n - len(msgs)} earlier." if n > len(msgs) else ""
        parts.append(said + more)
    rest = f" And {len(found) - 6} more chats." if len(found) > 6 else ""
    return head + " ".join(parts) + rest


def _read(p: dict) -> str:
    to = str(p.get("to") or "").strip()
    if not to:
        return _unread(p)
    try:
        limit = max(1, min(20, int(p.get("limit") or 5)))
    except (TypeError, ValueError):
        limit = 5

    async def go(client):
        entity, name = await _find(client, to)
        msgs = list(await client.get_messages(entity, limit=limit))
        group = bool(getattr(entity, "title", None))
        return name, group, list(reversed(msgs))

    name, group, msgs = _call(go)
    if not msgs:
        return f"No messages with {name} yet."
    return _say_messages(msgs, name, group)


def _chats(p: dict) -> str:
    async def go(client):
        return [d for d in await _dialogs(client, fresh=True) if not _is_broadcast(d)][:10]

    ds = _call(go)
    if not ds:
        return "You have no Telegram chats yet."
    parts = []
    for d in ds:
        n = int(getattr(d, "unread_count", 0) or 0)
        parts.append(f"{d.name} ({n} unread)" if n else d.name)
    return "Your recent Telegram chats: " + ", ".join(parts) + "."


def _mark_read(p: dict) -> str:
    to = str(p.get("to") or "").strip()
    if not to:
        return "Which chat should I mark as read?"

    async def go(client):
        entity, name = await _find(client, to)
        await client.send_read_acknowledge(entity)
        return name

    return f"Marked {_call(go)} as read."


_ACTIONS = {"cancel": _cancel, "unread": _unread, "read": _read, "chats": _chats, "mark_read": _mark_read}


def _run(p: dict, player=None) -> str:
    action = str(p.get("action") or "").strip().lower() or "unread"
    if action in ("send", "reply"):
        return _send(p, reply=action == "reply", player=player)
    fn = _ACTIONS.get(action)
    if not fn:
        return (f"I can send, reply, cancel a draft, read, read unread, list chats or mark read "
                f"on Telegram, not '{action}'.")
    return fn(p)


def _explain(e: Exception) -> str:
    if isinstance(e, _Say):
        return str(e)
    name = type(e).__name__
    if name == "FloodWaitError":
        secs = getattr(e, "seconds", 0)
        return f"Telegram asked me to slow down. Try again in {secs} seconds."
    if name in ("AuthKeyUnregisteredError", "SessionRevokedError", "SessionExpiredError",
                "UserDeactivatedError", "AuthKeyDuplicatedError"):
        return SAY_SIGNED_OUT
    if name in ("ApiIdInvalidError", "ApiIdPublishedFloodError"):
        return SAY_BAD_KEYS
    if name in ("UserIsBlockedError", "InputUserDeactivatedError"):
        return "Telegram won't deliver to that person: they blocked you or deleted the account."
    if name in ("ChatWriteForbiddenError", "ChatAdminRequiredError"):
        return "You're not allowed to post in that chat."
    if name in ("PeerFloodError",):
        return "Telegram is limiting messages from this account right now."
    if isinstance(e, (ConnectionError, OSError)):
        return SAY_UNREACHABLE
    return f"The Telegram request failed: {e}"


# ── Entry point ───────────────────────────────────────────────────────────────

def run(parameters: dict, player=None, session_memory=None) -> str:
    try:
        text = _run(parameters or {}, player)
    except Exception as e:
        if not isinstance(e, _Say):
            print(f"[telegram_account] failed: {e!r}")
        text = _explain(e)
    if player is not None:
        try:
            player.write_log(f"JARVIS: {text}")
        except Exception:
            pass
    return text


def _test(values: dict) -> str:
    """Settings-form button: who is signed in, with the values as typed."""
    try:
        async def me(client):
            return await client.get_me()
        u = _runner.call(me, values)
        handle = f" (@{u.username})" if getattr(u, "username", None) else ""
        return f"Signed in as {_person(u)}{handle}."
    except Exception as e:
        return _explain(e)
