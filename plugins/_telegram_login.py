"""
Sign JARVIS in to your Telegram account, once.

    python -m plugins._telegram_login

Reads api_id, api_hash and phone from ⚙ PLUGIN SETTINGS → Telegram account
(asks for any that are missing and saves them there). Telegram sends a login
code to your Telegram app; type it here. If the account has a 2-step password,
it is asked for without echo and never stored.

The login is saved to config/telegram/jarvis.session (gitignored). Run this
while JARVIS is closed, or at least before it first uses Telegram.
"""
from __future__ import annotations

import asyncio
import getpass
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from memory import config_manager  # noqa: E402
from plugins import telegram_account as tg  # noqa: E402


def _ask_missing() -> dict:
    cfg = dict(config_manager.get_plugin_config(tg.NAMESPACE))
    changed = {}
    if not str(cfg.get("api_id") or "").strip():
        changed["api_id"] = input("api_id (from my.telegram.org): ").strip()
    if not str(cfg.get("api_hash") or "").strip():
        changed["api_hash"] = getpass.getpass("api_hash (hidden): ").strip()
    if not str(cfg.get("phone") or "").strip():
        changed["phone"] = input("Phone number with country code (+65...): ").strip()
    if changed:
        config_manager.save_plugin_config(tg.NAMESPACE, changed)
        cfg.update(changed)
    return cfg


async def _login(api_id: int, api_hash: str, phone: str) -> None:
    from telethon import TelegramClient
    path = tg.session_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(path), api_id, api_hash)
    await client.start(
        phone=lambda: phone or input("Phone number: ").strip(),
        code_callback=lambda: input("Code Telegram sent to your app: ").strip(),
        password=lambda: getpass.getpass("2-step verification password (hidden): "),
    )
    me = await client.get_me()
    handle = f" (@{me.username})" if me.username else ""
    print(f"Signed in as {tg._person(me)}{handle}. JARVIS can use Telegram now.")
    await client.disconnect()


def main() -> int:
    try:
        import telethon  # noqa: F401
    except ImportError:
        print(tg.SAY_NO_LIB)
        return 1
    cfg = _ask_missing()
    try:
        api_id, api_hash, phone = tg.settings(cfg)
    except Exception as e:
        print(e)
        return 1
    try:
        asyncio.run(_login(api_id, api_hash, phone))
    except KeyboardInterrupt:
        print("\nCancelled.")
        return 1
    except Exception as e:
        print(tg._explain(e))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
