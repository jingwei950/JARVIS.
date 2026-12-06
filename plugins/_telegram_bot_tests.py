"""
Self-test for plugins/telegram_bot.py, against a fake Telegram Bot API.

    python -m plugins._telegram_bot_tests

Nothing here talks to Telegram or touches the user's settings or message
store: the API address, settings and store folder are swapped for local ones
for the length of the run.
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from memory import config_manager  # noqa: E402
from plugins import _messaging_store as store  # noqa: E402

_ok = _fail = 0


def check(name: str, cond, detail: str = "") -> None:
    global _ok, _fail
    if cond:
        _ok += 1
        print(f"  PASS  {name}")
    else:
        _fail += 1
        print(f"  FAIL  {name}   {detail}")


# ── Isolation ─────────────────────────────────────────────────────────────────

TOKEN = "123:test"
_SETTINGS = {"telegram_bot": {"bot_token": TOKEN, "my_username": "@jw"}}
config_manager.get_plugin_config = lambda ns: dict(_SETTINGS.get(ns, {}))
_tmp = Path(tempfile.mkdtemp())
store._dir = lambda: _tmp


# ── Fake Bot API ──────────────────────────────────────────────────────────────

ALICE = {"id": 111, "type": "private", "first_name": "Alice", "last_name": "Tan", "username": "alicet"}
JW = {"id": 222, "type": "private", "first_name": "Jing", "username": "jw"}
GROUP = {"id": -333, "type": "group", "title": "Family"}

STATE = {"updates": [], "sent": [], "calls": [], "mode": "ok", "next": 1000}


def queue(chat, text, sender=None):
    uid = STATE["next"]
    STATE["next"] += 1
    STATE["updates"].append({"update_id": uid, "message": {
        "message_id": uid, "date": 1_700_000_000, "chat": chat,
        "from": sender or chat, "text": text}})


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        params = json.loads(self.rfile.read(n) or b"{}")
        token, method = self.path.strip("/").split("/", 1)
        STATE["calls"].append(method)
        if token != "bot" + TOKEN:
            return self.reply(401, {"ok": False, "error_code": 401, "description": "Unauthorized"})
        if STATE["mode"] == "conflict" and method == "getUpdates":
            return self.reply(409, {"ok": False, "error_code": 409,
                                    "description": "Conflict: terminated by other getUpdates request"})
        if method == "getMe":
            return self.reply(200, {"ok": True, "result": {"id": 9, "username": "jarvis_test_bot"}})
        if method == "getWebhookInfo":
            return self.reply(200, {"ok": True, "result": {"url": ""}})
        if method == "getUpdates":
            off = int(params.get("offset") or 0)
            STATE["updates"] = [u for u in STATE["updates"] if u["update_id"] >= off]
            ups = STATE["updates"][: int(params.get("limit") or 100)]
            return self.reply(200, {"ok": True, "result": ups})
        if method == "sendMessage":
            cid = params["chat_id"]
            if cid == 444:
                return self.reply(403, {"ok": False, "error_code": 403,
                                        "description": "Forbidden: bot can't initiate conversation with a user"})
            chat = {111: ALICE, 222: JW, -333: GROUP}.get(cid, {"id": cid, "type": "private"})
            STATE["sent"].append((cid, params["text"]))
            return self.reply(200, {"ok": True, "result": {
                "message_id": 5000 + len(STATE["sent"]), "date": 1_700_000_100,
                "chat": chat, "text": params["text"]}})
        self.reply(404, {"ok": False, "error_code": 404, "description": "Not Found"})


server = HTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()

from plugins import telegram_bot as tg  # noqa: E402
tg._API = f"http://127.0.0.1:{server.server_port}/bot{{token}}/{{method}}"


def run(**p):
    return tg.run(p)


# ── Tests ─────────────────────────────────────────────────────────────────────

print("\nSettings")
check("test button names the bot", "@jarvis_test_bot" in tg._test({"bot_token": TOKEN}))
check("test button: bad token", "turned down" in tg._test({"bot_token": "nope"}))
_SETTINGS["telegram_bot"]["bot_token"] = ""
check("no token -> asks for it", run(action="unread") == tg.SAY_NO_TOKEN)
_SETTINGS["telegram_bot"]["bot_token"] = TOKEN

print("\nReading")
check("nothing yet", run(action="unread") == "No new Telegram messages.")
queue(ALICE, "Dinner at 7?")
queue(GROUP, "Who's bringing cake", sender={"first_name": "Mum"})
r = run(action="unread")
check("two unread", r.startswith("2 new Telegram messages"), r)
check("names the sender", "Alice Tan" in r and "Dinner at 7?" in r, r)
check("names the group", "Mum in Family" in r, r)
check("unread cleared", run(action="unread") == "No new Telegram messages.")
check("updates confirmed to Telegram", STATE["updates"] == [], STATE["updates"])
r = run(action="read", to="alice")
check("read one chat", "Dinner at 7?" in r and "cake" not in r, r)
r = run(action="chats")
check("chat list", "Alice Tan" in r and "Family" in r, r)

print("\nSending")
r = run(action="send", to="Alice", text="Yes, see you")
check("send without confirmed only previews", "Shall I send it?" in r and not STATE["sent"], r)
r = run(action="send", to="Alice", text="Yes, see you", confirmed=True)
check("confirmed send goes out", r == "Sent to Alice Tan on Telegram." and STATE["sent"] == [(111, "Yes, see you")], r)
check("send needs a recipient", "Who should" in run(action="send", text="hi", confirmed=True))
check("unknown name explains Start", "press Start" in run(action="send", to="Bob", text="hi", confirmed=True))
r = run(action="reply", text="On my way", confirmed=True)
check("reply goes to last chat that wrote", STATE["sent"][-1] == (-333, "On my way"), r)
queue(JW, "/start")
r = run(action="send", to="me", text="Note to self", confirmed=True)
check("'me' resolves through my_username", STATE["sent"][-1] == (222, "Note to self"), r)
r = run(action="send", to="444", text="hi", confirmed=True)
check("403 becomes a sentence", "won't let the bot" in r, r)
check("too long refused", "too long" in run(action="send", to="Alice", text="x" * 5000))
r = run(action="read", to="Alice")
check("sent messages kept in history", "You" in r and "Yes, see you" in r, r)

print("\nFailures")
STATE["mode"] = "conflict"
check("409 explained", run(action="unread") == tg.SAY_CONFLICT)
STATE["mode"] = "ok"
tg._API = "http://127.0.0.1:1/bot{token}/{method}"
check("unreachable explained", run(action="unread") == tg.SAY_UNREACHABLE)
check("bad action", "not 'dance'" in run(action="dance"))

server.shutdown()
print(f"\n{_ok} passed, {_fail} failed")
sys.exit(1 if _fail else 0)
