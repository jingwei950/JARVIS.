"""
Self-test for plugins/chu_lai.py, against a fake Chu Lai Home service.

    python -m plugins._chu_lai_tests

The leading underscore keeps the plugin loader from treating this file as a
plugin. Nothing here touches a real device, the network beyond 127.0.0.1, or
the user's settings file: the settings the plugin reads are swapped for an
in-memory dict for the length of the run.
"""
from __future__ import annotations

import json
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from memory import config_manager  # noqa: E402

_ok = _fail = 0
_failures: list[str] = []


def check(name: str, cond, detail: str = "") -> None:
    global _ok, _fail
    if cond:
        _ok += 1
        print(f"  PASS  {name}")
    else:
        _fail += 1
        _failures.append(name)
        print(f"  FAIL  {name}   {detail}")


def section(title: str) -> None:
    print(f"\n{title}")


# ── Settings, in memory only ──────────────────────────────────────────────────

_SETTINGS: dict[str, dict] = {}
_real_get_config = config_manager.get_plugin_config
config_manager.get_plugin_config = lambda ns: dict(_SETTINGS.get(ns, {}))


# ── Fake Home service ─────────────────────────────────────────────────────────

KEY = "test-home-key"

DEVICES = {"rooms": [
    {"id": "r1", "name": "Jw's room", "devices": [
        {"id": "d1", "name": "Aircon", "kind": "aircon",
         "reading": {"power": True, "mode": "cool", "target": 24},
         "line": "on, cool, set to 24°, fan auto, room 29°"},
        {"id": "d2", "name": "Ceiling fan", "kind": "fan", "remembered": True,
         "line": "I last set it to on, speed 3, light off"},
    ]},
    {"id": "r2", "name": "Living room", "devices": [
        {"id": "d3", "name": "Aircon", "kind": "aircon",
         "line": "off, room 30°"},
        {"id": "d4", "name": "Air purifier", "kind": "purifier",
         "problem": {"reason": "notAnswering", "message": "not answering"},
         "line": "not answering right now"},
    ]},
]}

# The next answer POST /changes gives; each test sets it.
NEXT_CHANGE: dict = {}
LAST: dict = {}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code: int, body=None):
        raw = b"" if body is None else json.dumps(body).encode()
        self.send_response(code)
        if raw:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _authorised(self) -> bool:
        LAST["auth"] = self.headers.get("Authorization")
        if self.headers.get("Authorization") != f"Bearer {KEY}":
            self._send(401)
            return False
        return True

    def do_GET(self):
        LAST["method"], LAST["path"] = "GET", self.path
        if not self._authorised():
            return
        if self.path == "/devices":
            self._send(200, DEVICES)
        else:
            self._send(404, {})

    def do_POST(self):
        LAST["method"], LAST["path"] = "POST", self.path
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n)
        try:
            LAST["body"] = json.loads(raw or b"null")
        except Exception:
            LAST["body"] = raw
        if not self._authorised():
            return
        if self.path == "/changes":
            self._send(200, NEXT_CHANGE)
        else:
            self._send(404, {})


def _start_server() -> HTTPServer:
    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class FakePlayer:
    def __init__(self):
        self.logs: list[str] = []

    def write_log(self, text):
        self.logs.append(text)


# ── Tests ─────────────────────────────────────────────────────────────────────

def main() -> int:
    from plugins import chu_lai

    srv = _start_server()
    port = srv.server_address[1]

    def use(address, key=KEY):
        _SETTINGS["chu_lai"] = {}
        if address is not None:
            _SETTINGS["chu_lai"]["address"] = address
        if key is not None:
            _SETTINGS["chu_lai"]["home_key"] = key

    def change(answer: dict, **params):
        NEXT_CHANGE.clear()
        NEXT_CHANGE.update(answer)
        LAST.clear()
        return chu_lai.run({"action": "change", **params})

    section("Plugin shape")
    p = chu_lai.PLUGIN
    check("name is chu_lai", p.get("name") == "chu_lai")
    props = p["parameters"]["properties"]
    for k in ("action", "room", "kind", "device", "power", "mode", "target",
              "fan_speed", "swing", "purifier_mode", "night_mode", "light",
              "speed", "fan_light", "yuragi", "brightness", "colour", "white"):
        check(f"parameter {k}", k in props)
    check("description says when to use it",
          "aircon" in p["description"].lower() and "light" in p["description"].lower())

    section("Settings")
    check("address normalised: host only",
          chu_lai._base_url("100.1.2.3") == "http://100.1.2.3:7320")
    check("address normalised: scheme kept, port added",
          chu_lai._base_url("http://100.1.2.3/") == "http://100.1.2.3:7320")
    check("address normalised: port kept",
          chu_lai._base_url("100.1.2.3:9000") == "http://100.1.2.3:9000")
    use(None)
    r = chu_lai.run({"action": "read"})
    check("missing address -> where to set it",
          "address" in r.lower() and "plugin settings" in r.lower(), r)
    use(f"127.0.0.1:{port}", key=None)
    r = chu_lai.run({"action": "read"})
    check("missing key -> where to set it",
          "key" in r.lower() and "plugin settings" in r.lower(), r)

    use(f"127.0.0.1:{port}")

    section("Read")
    LAST.clear()
    r = chu_lai.run({"action": "read"})
    check("GET /devices with bearer key",
          LAST.get("path") == "/devices" and LAST.get("auth") == f"Bearer {KEY}", LAST)
    check("lists every device as '<name> in <room>: <line>.'",
          "Aircon in Jw's room: on, cool, set to 24°, fan auto, room 29°." in r
          and "Aircon in Living room: off, room 30°." in r, r)
    check("fan's remembered wording said as given",
          "Ceiling fan in Jw's room: I last set it to on, speed 3, light off." in r, r)
    r = chu_lai.run({"action": "read", "room": "living room"})
    check("filter by room (any case)",
          "Living room" in r and "Jw's room" not in r, r)
    for said in ("J W's room", "jws room", "JW's Room", "Jw\u2019s room"):
        r = chu_lai.run({"action": "read", "room": said})
        check(f"room as the service matches it: {said!r}",
              "Jw's room" in r and "Living room" not in r, r)
    r = chu_lai.run({"action": "read", "room": "Jw's room", "kind": "light"})
    check("no match says 'a light'", "I don't see a light in Jw's room." == r, r)
    r = chu_lai.run({"action": "read", "room": "Living room", "kind": "aircon", "device": "Air con"})
    check("no match says 'an'", r.startswith("I don't see an "), r)
    r = chu_lai.run({"action": "read", "kind": "aircon"})
    check("filter by kind", "Ceiling fan" not in r and r.count("Aircon in") == 2, r)
    r = chu_lai.run({"action": "read", "room": "Jw's room", "kind": "purifier"})
    check("nothing matches -> a sentence", r and "purifier" in r.lower(), r)
    player = FakePlayer()
    chu_lai.run({"action": "read", "room": "Living room"}, player=player)
    check("player gets a log line", player.logs, player.logs)

    section("Change: request body")
    line = "Aircon in Jw's room: on, cool, set to 24°, fan auto, room 29°."
    r = change({"result": "done", "line": line},
               room="Jw's room", kind="aircon", power=True, mode="cool", target=24)
    check("POST /changes", LAST.get("method") == "POST" and LAST.get("path") == "/changes")
    check("body for 'Jw's room aircon on, cool, 24'",
          LAST.get("body") == {"room": "Jw's room", "kind": "aircon",
                               "command": {"power": True, "mode": "cool", "target": 24}},
          LAST.get("body"))
    check("done -> speaks line", r == line, r)

    change({"result": "done", "line": "ok"}, room="Jw's room", kind="aircon",
           fan_speed="quiet", swing="both")
    check("aircon fan_speed/swing -> fan/swing",
          LAST["body"]["command"] == {"fan": "quiet", "swing": "both"}, LAST.get("body"))
    change({"result": "done", "line": "ok"}, room="Living room", kind="purifier",
           power=True, purifier_mode="high", night_mode=False, light=True)
    check("purifier keys",
          LAST["body"]["command"] == {"power": True, "mode": "high", "night": False,
                                      "light": True}, LAST.get("body"))
    change({"result": "done", "line": "ok"}, kind="fan", speed=5, fan_light="low",
           yuragi=True)
    check("fan keys",
          LAST["body"]["command"] == {"speed": 5, "light": "low", "yuragi": True}
          and "room" not in LAST["body"], LAST.get("body"))
    change({"result": "done", "line": "ok"}, room="Living room", kind="light",
           brightness=40, colour="Sunset")
    check("light brightness/colour",
          LAST["body"]["command"] == {"brightness": 40, "colour": "Sunset"}, LAST.get("body"))
    change({"result": "done", "line": "ok"}, kind="light", white="4000")
    check("light white kelvin as a number",
          LAST["body"]["command"] == {"white": 4000}, LAST.get("body"))
    change({"result": "done", "line": "ok"}, kind="light", white="warm")
    check("light white word kept", LAST["body"]["command"] == {"white": "warm"},
          LAST.get("body"))
    change({"result": "done", "line": "ok"}, room="Jw's room", device="Ceiling fan",
           kind="fan", power=False)
    check("device name passed through",
          LAST["body"] == {"room": "Jw's room", "kind": "fan", "device": "Ceiling fan",
                           "command": {"power": False}}, LAST.get("body"))
    change({"result": "done", "line": "ok"}, room="Jw's room", brightness=30)
    check("kind inferred from a light-only setting",
          LAST["body"].get("kind") == "light", LAST.get("body"))
    LAST.clear()
    r = change({"result": "done", "line": "ok"}, kind="aircon", target=40)
    check("out-of-range set point refused before sending",
          "path" not in LAST and "18" in r and "32" in r, r)
    LAST.clear()
    r = change({"result": "done", "line": "ok"}, room="Jw's room", kind="aircon")
    check("no setting -> asks what to change", "path" not in LAST and r, r)

    section("Change: answers")
    q = "Which room: Jw's room or Living room?"
    r = change({"result": "whichRoom", "line": q,
                "rooms": ["Jw's room", "Living room"]}, kind="aircon", power=True)
    check("whichRoom -> the question", r == q, r)
    q = "Which one: Aircon or Ceiling fan?"
    r = change({"result": "whichDevice", "line": q, "devices": ["Aircon", "Ceiling fan"]},
               room="Jw's room", power=False)
    check("whichDevice -> the question", r == q, r)
    q = "I can't find a light in Jw's room."
    r = change({"result": "notFound", "line": q}, room="Jw's room", kind="light", power=True)
    check("notFound -> line", r == q, r)
    q = "The aircon can't be set to dry while it's off."
    r = change({"result": "refused", "line": q}, room="Jw's room", kind="aircon", mode="dry")
    check("refused -> line", r == q, r)
    q = "The air purifier in Living room isn't answering."
    r = change({"result": "cantReach", "line": q}, room="Living room", kind="purifier",
               power=True)
    check("cantReach -> line", r == q, r)
    q = "Aircon in Jw's room: on, cool, set to 25°, fan auto, room 29°."
    r = change({"result": "done", "line": q, "disagrees": {"target": [24, 25]}},
               room="Jw's room", kind="aircon", target=24)
    check("done with disagrees -> line, said as given", r == q, r)
    r = change({"result": "done"}, room="Jw's room", kind="aircon", power=True)
    check("done without a line -> still a sentence", isinstance(r, str) and r, r)

    section("Failures")
    use(f"127.0.0.1:{port}", key="wrong-key")
    r = chu_lai.run({"action": "read"})
    check("wrong key (read)", r == "The Home service turned down JARVIS's Home key. "
          "Paste the current one into JARVIS's settings.", r)
    r = chu_lai.run({"action": "change", "kind": "aircon", "power": True})
    check("wrong key (change)", "turned down JARVIS's Home key" in r, r)

    unreachable = ("The Home service isn't answering. If you're away from home, "
                   "check Tailscale is connected.")
    use(f"127.0.0.1:{_free_port()}")
    r = chu_lai.run({"action": "read"})
    check("connection refused -> sentence", r == unreachable, r)
    r = chu_lai.run({"action": "change", "kind": "aircon", "power": True})
    check("connection refused (change) -> sentence", r == unreachable, r)
    use("no-such-host.invalid")
    r = chu_lai.run({"action": "read"})
    check("DNS failure -> sentence", r == unreachable, r)

    use(f"127.0.0.1:{port}")
    r = chu_lai.run({"action": "dance"})
    check("unknown action -> sentence", isinstance(r, str) and r, r)
    r = chu_lai.run(None)
    check("no parameters -> sentence, no raise", isinstance(r, str) and r, r)

    srv.shutdown()
    print(f"\n{_ok} passed, {_fail} failed")
    if _failures:
        print("Failed: " + ", ".join(_failures))
    return 1 if _fail else 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        config_manager.get_plugin_config = _real_get_config
    sys.exit(code)
