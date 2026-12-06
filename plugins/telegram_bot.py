"""
Telegram through the user's own bot (Telegram Bot API).

The user makes a bot with @BotFather and pastes its token into
⚙ PLUGIN SETTINGS → Telegram bot. JARVIS then:

  * sends messages as the bot to anyone who has started it, and to groups the
    bot is in;
  * reads what people send the bot, and lists the chats it knows.

What a bot cannot do, by Telegram's design: read the user's personal chats, or
message somebody who has never pressed Start on the bot. Both turn into a
sentence saying so, never a silent failure.

Incoming messages arrive through getUpdates, called when the user asks (no
background poller). Telegram keeps unread updates for 24 hours; every one
fetched is copied into memory/messaging/telegram.json (gitignored), so the
chat list and recent messages survive past that. If the bot has a webhook, or
another program is polling the same bot (Mark LVIII's telegram_remote, for
one), getUpdates is refused with 409: use a separate bot for this plugin.

Sending is not undoable, so `send` and `reply` first return a preview and only
send when called again with confirmed=true after the user agreed.

Settings, in plugin_config["telegram_bot"]:
    bot_token    the token from @BotFather
    my_username  the user's own Telegram @username, so "send me ..." works
                 once the user has started the bot
"""
from __future__ import annotations

import time

from plugins import _messaging_store as store

NAMESPACE = "telegram_bot"
SERVICE = "telegram"
_API = "https://api.telegram.org/bot{token}/{method}"
_TIMEOUT = 10
_MAX_LEN = 4096          # Telegram's limit for one text message

SAY_NO_TOKEN = ("I don't have a Telegram bot token yet. Make a bot with "
                "BotFather and paste its token into JARVIS's plugin settings, "
                "under Telegram bot.")
SAY_BAD_TOKEN = ("Telegram turned down the bot token. Paste the current one "
                 "from BotFather into JARVIS's plugin settings.")
SAY_UNREACHABLE = "I couldn't reach Telegram. Check the internet connection."
SAY_CONFLICT = ("Telegram won't hand me the bot's messages: the bot has a "
                "webhook, or another program is reading it. Give JARVIS a bot "
                "of its own.")

PLUGIN = {
    "name": "telegram_bot",
    "description": (
        "Send and read Telegram messages through the user's Telegram bot. "
        "action='send' with to (a name, @username, chat id, or 'me') and text; "
        "action='reply' with text answers whoever wrote last (or the chat in to); "
        "action='unread' reads messages not read out yet; action='read' reads "
        "recent messages, optionally from one chat (to) with limit; "
        "action='chats' lists the chats the bot knows. "
        "SENDING: first call send/reply WITHOUT confirmed; it returns a preview. "
        "Read the preview to the user and call again with confirmed=true only "
        "after they clearly say yes. Never set confirmed=true on the first call. "
        "The bot can only message people who have started it and cannot see the "
        "user's personal chats. Use this, not send_message, for Telegram "
        "whenever the user means their bot or JARVIS's Telegram."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING",
                       "enum": ["send", "reply", "unread", "read", "chats"],
                       "description": "What to do"},
            "to": {"type": "STRING",
                   "description": "Recipient or chat: name, @username, chat id, or 'me'"},
            "text": {"type": "STRING", "description": "Message to send"},
            "limit": {"type": "INTEGER", "description": "How many messages to read (default 5)"},
            "confirmed": {"type": "BOOLEAN",
                          "description": "true only after the user approved the preview"},
        },
        "required": ["action"],
    },
    "tier": "extra",
    "brief": "Send and read Telegram messages through the user's bot.",
}

PLUGIN_SETTINGS = {
    "namespace": NAMESPACE,
    "title": "Telegram bot",
    "fields": [
        {"key": "bot_token", "label": "Bot token (from @BotFather)", "type": "password",
         "placeholder": "123456789:AA..."},
        {"key": "my_username", "label": "Your Telegram @username", "type": "text",
         "placeholder": "@yourname  (so \"send me\" works)"},
    ],
    "action": {"label": "TEST CONNECTION", "run": lambda values: _test(values)},
}


class TelegramError(Exception):
    def __init__(self, code: int, description: str):
        super().__init__(description)
        self.code = code
        self.description = description


# ── Transport ─────────────────────────────────────────────────────────────────

def _settings() -> tuple[str, str]:
    from memory import config_manager
    cfg = config_manager.get_plugin_config(NAMESPACE)
    token = "".join(str(cfg.get("bot_token") or "").split())
    return token, str(cfg.get("my_username") or "").strip()


def _call(token: str, method: str, **params):
    """One Bot API call. Returns `result`; raises TelegramError when Telegram
    says no, requests' errors when it cannot be reached."""
    import requests
    r = requests.post(_API.format(token=token, method=method), json=params,
                      timeout=_TIMEOUT + int(params.get("timeout") or 0))
    try:
        data = r.json()
    except ValueError:
        r.raise_for_status()
        raise TelegramError(r.status_code, "Telegram gave an answer that was not JSON")
    if not data.get("ok"):
        raise TelegramError(int(data.get("error_code") or r.status_code),
                            str(data.get("description") or "unknown error"))
    return data.get("result")


# ── Turning updates into the local store ──────────────────────────────────────

def _chat_name(chat: dict) -> str:
    if chat.get("title"):
        return str(chat["title"])
    name = " ".join(x for x in (chat.get("first_name"), chat.get("last_name")) if x)
    return name or (("@" + chat["username"]) if chat.get("username") else str(chat.get("id")))


def _body(msg: dict) -> str:
    text = msg.get("text") or msg.get("caption") or ""
    for key, label in (("photo", "a photo"), ("voice", "a voice message"),
                       ("video", "a video"), ("video_note", "a video message"),
                       ("audio", "an audio file"), ("document", "a file"),
                       ("sticker", "a sticker"), ("location", "a location"),
                       ("contact", "a contact"), ("poll", "a poll")):
        if msg.get(key):
            return f"[{label}] {text}".strip()
    return text or "[a message I can't read out]"


def _remember_chat(data: dict, chat: dict) -> str:
    cid = str(chat.get("id"))
    entry = data["chats"].setdefault(cid, {})
    entry["name"] = _chat_name(chat)
    entry["type"] = chat.get("type", "")
    aliases = set(entry.get("aliases", []))
    if chat.get("username"):
        aliases.add("@" + chat["username"])
    if chat.get("first_name"):
        aliases.add(chat["first_name"])
    entry["aliases"] = sorted(aliases)
    return cid


def _sync(token: str) -> int:
    """Copy new updates into the store and confirm them to Telegram. Returns
    how many new messages arrived."""
    data = store.load(SERVICE)
    offset = int(data["state"].get("offset") or 0)
    params = {"timeout": 0, "allowed_updates": ["message", "edited_message", "channel_post"]}
    if offset:
        params["offset"] = offset
    updates = _call(token, "getUpdates", **params) or []
    new = 0
    for u in updates:
        offset = max(offset, int(u.get("update_id", 0)) + 1)
        msg = u.get("message") or u.get("edited_message") or u.get("channel_post")
        if not msg or not msg.get("chat"):
            continue
        cid = _remember_chat(data, msg["chat"])
        sender = msg.get("from") or {}
        who = " ".join(x for x in (sender.get("first_name"), sender.get("last_name")) if x) \
            or data["chats"][cid]["name"]
        data["inbox"].append({
            "chat": cid, "from": who, "text": _body(msg),
            "ts": float(msg.get("date") or time.time()),
            "id": msg.get("message_id"), "out": False, "read": False,
            "edited": "edited_message" in u,
        })
        data["state"]["last_chat"] = cid
        new += 1
    if updates:
        data["state"]["offset"] = offset
        # Confirm what we took, so Telegram stops resending it.
        try:
            _call(token, "getUpdates", offset=offset, timeout=0, limit=1)
        except Exception:
            pass
    store.save(SERVICE, data)
    return new


# ── Actions ───────────────────────────────────────────────────────────────────

def _resolve(data: dict, to: str, my_username: str) -> tuple[str | None, str | None]:
    """(chat id, None) or (None, sentence to say)."""
    to = str(to or "").strip()
    if not to:
        last = data["state"].get("last_chat")
        if last:
            return last, None
        return None, "Who should I send it to?"
    if store.fold(to) in ("me", "myself", "my self"):
        if not my_username:
            return None, ("I don't know your Telegram username. Add it in JARVIS's "
                          "plugin settings, under Telegram bot, then press Start on the bot.")
        to = my_username
    if to.lstrip("-").isdigit():
        return to, None
    cid, options = store.find_chat(data["chats"], to)
    if cid:
        return cid, None
    if options:
        return None, f"Which one: {', '.join(options[:5])}?"
    return None, (f"I don't know {to} on Telegram. They need to press Start on "
                  "the bot, or message it, before it can write to them.")


def _send(token: str, my_username: str, p: dict, reply: bool) -> str:
    text = str(p.get("text") or "").strip()
    if not text:
        return "What should the message say?"
    if len(text) > _MAX_LEN:
        return f"That message is too long for Telegram; keep it under {_MAX_LEN} characters."
    try:
        _sync(token)
    except TelegramError as e:
        if e.code != 409:
            raise
    data = store.load(SERVICE)
    to = str(p.get("to") or "").strip()
    if not to and not reply:
        return "Who should I send it to on Telegram?"
    cid, say = _resolve(data, to, my_username)
    if say:
        return say
    name = data["chats"].get(cid, {}).get("name", cid)

    if not p.get("confirmed"):
        return (f"Ready to send to {name} on Telegram: \"{text}\". "
                "Shall I send it?")

    try:
        sent = _call(token, "sendMessage", chat_id=int(cid) if cid.lstrip("-").isdigit() else cid,
                     text=text)
    except TelegramError as e:
        d = e.description.lower()
        if e.code == 403 or "initiate" in d or "blocked" in d:
            return (f"Telegram won't let the bot write to {name}: they haven't "
                    "started the bot, or they blocked it.")
        if "chat not found" in d:
            return f"Telegram doesn't know that chat. {name} needs to press Start on the bot first."
        raise
    # Only report what Telegram confirmed.
    if not isinstance(sent, dict) or not sent.get("message_id"):
        return "Telegram didn't confirm the message, so I can't say it went."
    data = store.load(SERVICE)
    if sent.get("chat"):
        cid = _remember_chat(data, sent["chat"])
    data["inbox"].append({"chat": cid, "from": "you", "text": text,
                          "ts": float(sent.get("date") or time.time()),
                          "id": sent.get("message_id"), "out": True, "read": True})
    store.save(SERVICE, data)
    return f"Sent to {name} on Telegram."


def _say_messages(data: dict, msgs: list[dict]) -> str:
    parts = []
    for m in msgs:
        chat = data["chats"].get(m["chat"], {})
        where = ""
        if chat.get("type") in ("group", "supergroup", "channel"):
            where = f" in {chat.get('name')}"
        who = "You" if m.get("out") else m.get("from", "Someone")
        parts.append(f"{who}{where}, {store.ago(m['ts'])}: {m['text']}")
    return " ".join(p if p.endswith((".", "!", "?")) else p + "." for p in parts)


def _unread(token: str) -> str:
    _sync(token)
    data = store.load(SERVICE)
    msgs = [m for m in data["inbox"] if not m.get("out") and not m.get("read")]
    if not msgs:
        return "No new Telegram messages."
    for m in msgs:
        m["read"] = True
    store.save(SERVICE, data)
    head = f"{len(msgs)} new Telegram message{'s' if len(msgs) != 1 else ''}. "
    shown = msgs[-10:]
    more = f" And {len(msgs) - 10} older ones." if len(msgs) > 10 else ""
    return head + _say_messages(data, shown) + more


def _read(token: str, my_username: str, p: dict) -> str:
    _sync(token)
    data = store.load(SERVICE)
    msgs = data["inbox"]
    to = str(p.get("to") or "").strip()
    name = None
    if to:
        cid, say = _resolve(data, to, my_username)
        if say:
            return say
        msgs = [m for m in msgs if m["chat"] == cid]
        name = data["chats"].get(cid, {}).get("name", to)
    try:
        limit = max(1, min(20, int(p.get("limit") or 5)))
    except (TypeError, ValueError):
        limit = 5
    msgs = msgs[-limit:]
    if not msgs:
        return f"No Telegram messages with {name} yet." if name else "No Telegram messages yet."
    for m in msgs:
        m["read"] = True
    store.save(SERVICE, data)
    return _say_messages(data, msgs)


def _chats(token: str) -> str:
    _sync(token)
    data = store.load(SERVICE)
    if not data["chats"]:
        return ("The bot doesn't know any chats yet. Ask people to press Start "
                "on the bot or message it.")
    last_ts: dict[str, float] = {}
    for m in data["inbox"]:
        last_ts[m["chat"]] = max(last_ts.get(m["chat"], 0), m["ts"])
    order = sorted(data["chats"], key=lambda c: -last_ts.get(c, 0))
    names = [data["chats"][c].get("name", c) for c in order[:10]]
    return f"The bot knows {len(data['chats'])} chat{'s' if len(data['chats']) != 1 else ''}: " \
           + ", ".join(names) + "."


def _run(p: dict) -> str:
    token, my_username = _settings()
    if not token:
        return SAY_NO_TOKEN
    action = str(p.get("action") or "").strip().lower() or "unread"
    try:
        if action == "send":
            return _send(token, my_username, p, reply=False)
        if action == "reply":
            return _send(token, my_username, p, reply=True)
        if action == "unread":
            return _unread(token)
        if action == "read":
            return _read(token, my_username, p)
        if action == "chats":
            return _chats(token)
        return f"I can send, reply, read, read unread, or list chats on Telegram, not '{action}'."
    except TelegramError as e:
        if e.code == 401 or e.code == 404:
            return SAY_BAD_TOKEN
        if e.code == 409:
            return SAY_CONFLICT
        if e.code == 429:
            return "Telegram says the bot is sending too fast. Try again in a moment."
        return f"Telegram refused: {e.description}"
    except Exception as e:
        import requests
        if isinstance(e, requests.RequestException):
            return SAY_UNREACHABLE
        raise


# ── Entry point ───────────────────────────────────────────────────────────────

def run(parameters: dict, player=None, session_memory=None) -> str:
    try:
        text = _run(parameters or {})
    except Exception as e:
        print(f"[telegram_bot] failed: {e!r}")
        text = f"The Telegram request failed: {e}"
    if player is not None:
        try:
            player.write_log(f"JARVIS: {text}")
        except Exception:
            pass
    return text


def _test(values: dict) -> str:
    """Settings-form button: ask Telegram who the bot is, with the token as typed."""
    try:
        token = "".join(str(values.get("bot_token") or "").split())
        if not token:
            return "Enter the bot token first."
        me = _call(token, "getMe")
        try:
            hook = _call(token, "getWebhookInfo") or {}
        except Exception:
            hook = {}
        note = (" Warning: it has a webhook set, so JARVIS can't read its messages."
                if hook.get("url") else "")
        return f"Connected as @{me.get('username')}.{note}"
    except TelegramError as e:
        return SAY_BAD_TOKEN if e.code in (401, 404) else f"Test failed: {e.description}"
    except Exception as e:
        return f"Test failed: {e}"
