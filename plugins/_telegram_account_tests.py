"""
Self-test for plugins/telegram_account.py, against a fake Telethon client.

    python -m plugins._telegram_account_tests

Nothing here talks to Telegram or reads the user's settings: the plugin's
client seam (_call) is swapped for an in-memory fake for the whole run.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from plugins import telegram_account as tg  # noqa: E402

_ok = _fail = 0


def check(name: str, cond, detail: str = "") -> None:
    global _ok, _fail
    if cond:
        _ok += 1
        print(f"  PASS  {name}")
    else:
        _fail += 1
        print(f"  FAIL  {name}   {detail}")


# ── Fake Telethon ─────────────────────────────────────────────────────────────

now = datetime.now(timezone.utc)
ALICE = NS(id=1, first_name="Alice", last_name="Tan", username="alicet", title=None)
ALEX = NS(id=2, first_name="Alex", last_name="Lim", username=None, title=None)
FAMILY = NS(id=3, title="Family", username=None)
NEWS = NS(id=4, title="News channel", username="news")
SINDY = NS(id=6, first_name="Sindy", last_name=None, username=None, title=None)
SINDYF = NS(id=7, first_name="Sindy", last_name="Fratiska", username="sfrat", title=None)
MUM = NS(id=5, first_name="Mum", last_name=None, username=None, title=None)


def msg(text, sender, minutes_ago, out=False, **media):
    return NS(id=hash((text, minutes_ago)) & 0xFFFF, message=text, sender=sender,
              out=out, date=now - timedelta(minutes=minutes_ago), **media)


HISTORY = {
    1: [msg("Dinner at 7?", ALICE, 5), msg("Sure", None, 30, out=True)],
    2: [msg("ok", None, 120, out=True)],
    3: [msg("Who's bringing cake", MUM, 2), msg("", MUM, 3, photo=True)],
    4: [msg("Breaking news", NEWS, 1)],
    6: [msg("hey", SINDY, 300)],
    7: [msg("yo", SINDYF, 400)],
}


def dialog(entity, name, unread, group=False, channel=False):
    return NS(entity=entity, name=name, id=entity.id, unread_count=unread,
              is_group=group, is_channel=channel or group, archived=False,
              message=HISTORY[entity.id][0])


DIALOGS = [
    dialog(NEWS, "News channel", 9, channel=True),
    dialog(FAMILY, "Family", 2, group=True),
    dialog(ALICE, "Alice Tan", 1),
    dialog(ALEX, "Alex Lim", 0),
    dialog(SINDYF, "Sindy Fratiska", 0),
    dialog(SINDY, "Sindy", 0),
]


class FakeClient:
    def __init__(self):
        self.sent, self.acked, self.drafts = [], [], {}

    async def get_dialogs(self, limit=100):
        return list(DIALOGS)

    async def get_messages(self, entity, limit=10):
        return HISTORY.get(getattr(entity, "id", None), [])[:limit]

    async def get_entity(self, handle):
        if handle in ("@alicet", "+6591234567"):
            return ALICE
        raise ValueError("No user has that username")

    async def get_input_entity(self, entity):
        return entity

    async def __call__(self, request):
        self.drafts[getattr(request.peer, "id", request.peer)] = request.message
        return True

    async def send_message(self, entity, text, clear_draft=False):
        self.sent.append((entity, text))
        if clear_draft:
            self.drafts.pop(getattr(entity, "id", entity), None)
        return NS(id=999)

    async def send_read_acknowledge(self, entity):
        self.acked.append(entity)


client = FakeClient()
tg._call = lambda fn, values=None: asyncio.run(fn(client))


class Player:
    def __init__(self):
        self.shown, self.log = [], []

    def show_content(self, title, text):
        self.shown.append((title, text))

    def write_log(self, text):
        self.log.append(text)


def run(**p):
    tg._dialog_cache["list"] = None
    return tg.run(p)


# ── Tests ─────────────────────────────────────────────────────────────────────

print("\nReading")
r = run(action="unread")
check("unread counts groups and people, not channels", r.startswith("3 new Telegram messages in 2 chats"), r)
check("names group sender", "Mum in Family" in r and "cake" in r, r)
check("media described", "[a photo]" in r, r)
check("channel skipped", "Breaking" not in r, r)
check("person message", "Alice Tan" in r and "Dinner at 7?" in r, r)
r = run(action="read", to="alice", limit=2)
check("read one chat, oldest first", r.index("You") < r.index("Dinner"), r)
r = run(action="chats")
check("chat list with unread", "Family (2 unread)" in r and "Alex Lim" in r and "News" not in r, r)
check("mark read", run(action="mark_read", to="Family") == "Marked Family as read." and client.acked == [FAMILY])

print("\nFinding people")
check("ambiguous first letters ask", "Which one" in run(action="send", to="al", text="hi"))
check("first name works", "Alice Tan" in run(action="send", to="Alice", text="hi"))
check("@username works", "Alice Tan" in run(action="send", to="@alicet", text="hi"))
check("phone works", "Alice Tan" in run(action="send", to="+65 9123 4567", text="hi"))
check("unknown name explained", "don't see a chat with Bob" in run(action="send", to="Bob", text="hi"))
check("'Sindy' picks Sindy, not Sindy Fratiska", "send to Sindy on" in run(action="send", to="Sindy", text="hi"))
check("full name picks Sindy Fratiska", "Sindy Fratiska" in run(action="send", to="sindy fratiska", text="hi"))
check("surname alone picks Sindy Fratiska", "Sindy Fratiska" in run(action="send", to="Fratiska", text="hi"))
check("me -> Saved Messages", "Saved Messages" in run(action="send", to="me", text="note"))

print("\nSending")
client.sent.clear()
player = Player()
r = tg.run({"action": "send", "to": "Alice", "text": "Running 10 min late, train broke down"}, player)
check("first call only previews", "Shall I send it?" in r and not client.sent, r)
check("draft put in the Telegram chat box", client.drafts.get(1) == "Running 10 min late, train broke down", client.drafts)
check("preview says it's in the app", "draft in your Telegram app" in r, r)
check("draft shown on screen", player.shown == [("Telegram to Alice Tan", "Running 10 min late, train broke down")], player.shown)
r = run(action="send", to="Alice", text="Running 10 min late, train broke down", confirmed=True)
check("confirmed send goes out", r == "Sent to Alice Tan on Telegram." and client.sent == [(ALICE, "Running 10 min late, train broke down")], r)
check("sending clears the app draft", 1 not in client.drafts, client.drafts)
r = run(action="send", to="Alice", text="Running 10 min late, train broke down", confirmed=True)
check("a used preview can't send twice", "isn't the draft you heard" in r and len(client.sent) == 1, r)
run(action="send", to="Alice", text="hello")
r = run(action="send", to="Alice", text="hello there", confirmed=True)
check("changed text previews again", "isn't the draft you heard" in r and len(client.sent) == 1, r)
r = run(action="send", to="Alex", text="hello there", confirmed=True)
check("changed recipient previews again", "isn't the draft you heard" in r and len(client.sent) == 1, r)
run(action="send", to="Alice", text="draft one")
run(action="send", to="Alex", text="draft one")
check("moving the draft to another chat clears the first", client.drafts.get(1) == "" and client.drafts.get(2) == "draft one", client.drafts)
r = run(action="cancel")
check("cancel takes the draft back", client.drafts.get(2) == "" and "Nothing was sent" in r, r)
check("cancel with nothing waiting", "no Telegram draft" in run(action="cancel"))
check("send needs a recipient", "Who should" in run(action="send", text="hi"))
check("too long refused", "too long" in run(action="send", to="Alice", text="x" * 5000))

r = run(action="reply", text="Coming!")
check("reply targets last person who wrote, skipping channels", "Family" in r, r)
r = run(action="reply", text="Coming!", confirmed=True)
check("confirmed reply goes to previewed chat", client.sent[-1] == (FAMILY, "Coming!"), r)

print("\nFailures")


class FloodWaitError(Exception):
    seconds = 30


def boom(exc):
    async def f(fn):
        raise exc
    tg._call = lambda fn, values=None: asyncio.run(f(fn))


boom(FloodWaitError("wait"))
check("flood wait explained", "30 seconds" in run(action="unread"))
boom(type("AuthKeyUnregisteredError", (Exception,), {})("x"))
check("revoked session explained", run(action="unread") == tg.SAY_SIGNED_OUT)
boom(ConnectionError("down"))
check("offline explained", run(action="unread") == tg.SAY_UNREACHABLE)
boom(tg._Say(tg.SAY_SIGN_IN))
check("not signed in explained", run(action="chats") == tg.SAY_SIGN_IN)
check("bad action", "not 'dance'" in run(action="dance"))
try:
    tg.settings({"api_id": "", "api_hash": ""})
    check("missing keys refused", False)
except tg._Say as e:
    check("missing keys refused", str(e) == tg.SAY_NO_KEYS)
check("settings parse", tg.settings({"api_id": " 12 34 ", "api_hash": "h", "phone": "+65 9123-4567"})
      == (1234, "h", "+6591234567"))

print(f"\n{_ok} passed, {_fail} failed")
sys.exit(1 if _fail else 0)
