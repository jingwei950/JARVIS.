"""
Stock quotes and a watchlist, from Yahoo Finance's public chart data.

Why this exists: web_search's "price" mode is a shopping lookup. When its
grounded-search quota is spent it falls back to search snippets, which almost
never contain a live quote, so JARVIS had no way to answer "how is Nvidia
doing?". This plugin asks Yahoo's chart endpoint directly — free, no key, and
plain `requests`, which is already in requirements.txt.

Tickers follow Yahoo's form: NVDA, AAPL, TSLA for US listings, D05.SI for DBS
on SGX, 0700.HK for Hong Kong and so on. A company name ("DBS", "Nvidia") is
turned into a ticker through Yahoo's search endpoint, preferring a primary
listing over the OTC copies and futures it also returns.

The watchlist lives in plugin_config["stock_quote"]["watchlist"] through
memory/config_manager.py, so it is editable by voice and from the settings form.
"""

from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

NAMESPACE = "stock_quote"
DEFAULT_WATCHLIST = "NVDA, AAPL, TSLA, D05.SI"

_HEADERS = {"User-Agent": "Mozilla/5.0"}   # Yahoo refuses the default requests UA
_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{}"
_SEARCH_URL = "https://query2.finance.yahoo.com/v1/finance/search"
_TIMEOUT = 6

# Names people say that Yahoo's search gets wrong or answers slowly. Anything
# not here goes through the search endpoint.
_ALIASES = {
    "dbs": "D05.SI", "ocbc": "O39.SI", "uob": "U11.SI", "singtel": "Z74.SI",
    "sia": "C6L.SI", "singapore airlines": "C6L.SI", "capitaland": "9CI.SI",
    "keppel": "BN4.SI", "sgx": "S68.SI", "nvidia": "NVDA", "apple": "AAPL",
    "tesla": "TSLA", "microsoft": "MSFT", "google": "GOOGL", "alphabet": "GOOGL",
    "amazon": "AMZN", "meta": "META", "facebook": "META", "netflix": "NFLX",
    "amd": "AMD", "intel": "INTC", "tsmc": "TSM", "broadcom": "AVGO",
    "procter and gamble": "PG", "procter & gamble": "PG",
    "johnson and johnson": "JNJ", "johnson & johnson": "JNJ",
    "s&p 500": "^GSPC", "s and p 500": "^GSPC", "nasdaq": "^IXIC",
    "dow": "^DJI", "dow jones": "^DJI", "sti": "^STI", "straits times index": "^STI",
    "bitcoin": "BTC-USD", "ethereum": "ETH-USD",
}

# Exchanges ranked ahead of OTC copies when a name search returns several.
_PRIMARY_EXCHANGES = {"NMS", "NGM", "NCM", "NYQ", "ASE", "PCX", "BTS", "SES",
                      "HKG", "LSE", "TOR", "ASX", "JPX", "GER", "PAR"}
_TICKER_RE = re.compile(r"^\^?[A-Z0-9]{1,6}([.\-=][A-Z0-9]{1,4})?$")

PLUGIN = {
    "name": "stock_quote",
    "description": (
        "Live stock, index and crypto prices from Yahoo Finance, plus the user's "
        "watchlist. Use this — NOT web_search — whenever the user asks how a stock "
        "or market is doing, a share price, or 'how's my watchlist'. "
        "action='quote' with symbols (tickers or company names, comma-separated, "
        "e.g. 'NVDA, Apple, DBS'); action='watchlist' reads the whole watchlist; "
        "action='add' / 'remove' change it; action='list' says what is on it. "
        "Singapore listings end in .SI (DBS is D05.SI). Report the numbers only; "
        "do not give buy or sell advice."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {"type": "STRING",
                       "description": "quote | watchlist | add | remove | list (default quote)"},
            "symbols": {"type": "STRING",
                        "description": "Tickers or company names, comma-separated"},
        },
        "required": [],
    },
    "tier": "extra",
    "brief": "Live stock prices and the user's watchlist.",
}

PLUGIN_SETTINGS = {
    "namespace": NAMESPACE,
    "title": "Stock quotes",
    "fields": [
        {"key": "watchlist", "label": "Watchlist (Yahoo tickers)", "type": "text",
         "default": DEFAULT_WATCHLIST, "placeholder": DEFAULT_WATCHLIST},
    ],
    "action": {"label": "TEST QUOTES", "run": lambda values: _test(values)},
}


# ── Data ──────────────────────────────────────────────────────────────────────

def _requests():
    import requests
    return requests


def _fetch_quote(symbol: str) -> dict | None:
    """One quote from the chart endpoint, or None if Yahoo has no such symbol."""
    r = _requests().get(_CHART_URL.format(symbol),
                        params={"range": "1d", "interval": "1d"},
                        headers=_HEADERS, timeout=_TIMEOUT)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    result = (r.json().get("chart") or {}).get("result") or []
    if not result:
        return None
    m = result[0].get("meta") or {}
    price = m.get("regularMarketPrice")
    if price is None:
        return None
    prev = m.get("chartPreviousClose") or m.get("previousClose")
    change = price - prev if prev else None
    pct = (change / prev * 100) if prev else m.get("regularMarketChangePercent")
    t = m.get("regularMarketTime")
    return {
        "symbol": m.get("symbol") or symbol,
        "name": m.get("shortName") or m.get("longName") or symbol,
        "price": float(price),
        "change": change,
        "pct": pct,
        "currency": m.get("currency") or "",
        "exchange": m.get("fullExchangeName") or m.get("exchangeName") or "",
        "time": datetime.fromtimestamp(t, tz=timezone.utc) if t else None,
    }


def _search_symbol(name: str) -> str | None:
    """Company name -> ticker via Yahoo's search, primary listings first."""
    r = _requests().get(_SEARCH_URL,
                        params={"q": name, "quotesCount": 8, "newsCount": 0},
                        headers=_HEADERS, timeout=_TIMEOUT)
    r.raise_for_status()
    quotes = [q for q in (r.json().get("quotes") or []) if q.get("symbol")]
    if not quotes:
        return None
    wanted = {"EQUITY", "ETF", "INDEX", "CRYPTOCURRENCY", "MUTUALFUND"}

    def rank(q):
        return (q.get("quoteType") not in wanted,
                q.get("exchange") not in _PRIMARY_EXCHANGES)
    return sorted(quotes, key=rank)[0]["symbol"]


def _resolve(token: str) -> str | None:
    """A ticker or a spoken name -> a Yahoo symbol."""
    t = token.strip().strip(".")
    if not t:
        return None
    alias = _ALIASES.get(t.lower())
    if alias:
        return alias
    up = t.upper().replace(" ", "")
    looks_like_ticker = _TICKER_RE.match(up) and (
        len(up) <= 5 or "." in up or up.startswith("^"))
    # Only an all-caps token, or one with an exchange suffix, is taken as a
    # ticker as-is. A word like "Ford" or "nike" is a name: searching it finds
    # F / NKE, where upper-casing it would ask Yahoo for "FORD" and get nothing.
    if looks_like_ticker and (t == t.upper() or "." in t or t.startswith("^")):
        return up
    try:
        found = _search_symbol(t)
    except Exception as e:
        # A slow or rate-limited search shouldn't lose a token that is
        # plainly a ticker, e.g. "Pltr".
        if not looks_like_ticker:
            raise
        print(f"[stock_quote] search {t!r}: {e}")
        found = None
    return found or (up if looks_like_ticker else None)


def _split(text: str) -> list[str]:
    """Split on commas, semicolons and newlines, then on "and" — unless the
    piece is a known name that contains "and" ("S and P 500")."""
    out: list[str] = []
    for piece in re.split(r",|;|\n", text or ""):
        piece = piece.strip()
        if not piece:
            continue
        if piece.lower() in _ALIASES:
            out.append(piece)
            continue
        out.extend(p.strip() for p in re.split(r"\band\b", piece) if p.strip())
    return out


# ── Watchlist ─────────────────────────────────────────────────────────────────

def _get_watchlist() -> list[str]:
    try:
        from memory.config_manager import get_plugin_setting
        raw = get_plugin_setting(NAMESPACE, "watchlist", None)
    except Exception:
        raw = None
    if raw is None:
        raw = DEFAULT_WATCHLIST
    out: list[str] = []
    for s in _split(str(raw)):
        s = s.upper()
        if s not in out:
            out.append(s)
    return out


def _save_watchlist(symbols: list[str]) -> None:
    from memory.config_manager import save_plugin_config
    save_plugin_config(NAMESPACE, {"watchlist": ", ".join(symbols)})


# ── Formatting ────────────────────────────────────────────────────────────────

_CCY = {"USD": "US$", "SGD": "S$", "HKD": "HK$", "EUR": "€", "GBP": "£",
        "JPY": "¥", "AUD": "A$", "CAD": "C$"}


def _money(q: dict) -> str:
    if str(q["symbol"]).startswith("^"):     # an index: a level, not a price
        return f"{q['price']:,.2f} points"
    return f"{_CCY.get(q['currency'], q['currency'] + ' ')}{q['price']:,.2f}"


def _spoken(q: dict) -> str:
    line = f"{q['name']} ({q['symbol']}) is at {_money(q)}"
    if q["pct"] is not None:
        if abs(q["pct"]) < 0.005:
            line += ", flat on the day"
        else:
            word = "up" if q["pct"] > 0 else "down"
            line += f", {word} {abs(q['pct']):.2f}%"
    return line + "."


def _row(q: dict) -> str:
    chg = "" if q["change"] is None else f"{q['change']:+,.2f}"
    pct = "" if q["pct"] is None else f"{q['pct']:+.2f}%"
    when = ""
    if q["time"]:
        when = q["time"].astimezone().strftime("%d %b %H:%M")
    return f"{q['symbol']:<9} {_money(q):>13}  {chg:>9}  {pct:>8}  {when}  {q['name']}"


def _quotes(symbols: list[str]) -> tuple[list[dict], list[str]]:
    """Fetch several at once; return (quotes, symbols that failed)."""
    got: dict[str, dict | None] = {}

    def one(s):
        try:
            return s, _fetch_quote(s)
        except Exception as e:
            print(f"[stock_quote] {s}: {e}")
            return s, None

    with ThreadPoolExecutor(max_workers=min(8, max(1, len(symbols)))) as ex:
        for s, q in ex.map(one, symbols):
            got[s] = q
    quotes = [got[s] for s in symbols if got.get(s)]
    missing = [s for s in symbols if not got.get(s)]
    return quotes, missing


def _report(title: str, symbols: list[str], player) -> str:
    quotes, missing = _quotes(symbols)
    if not quotes:
        return ("I couldn't get prices for " + ", ".join(symbols)
                + " from Yahoo Finance just now. The symbols may be wrong or the "
                  "service may be unreachable.")
    if player is not None:
        try:
            table = "\n".join(_row(q) for q in quotes)
            stamp = datetime.now().strftime("%H:%M")
            note = ("\n\nNo data for: " + ", ".join(missing)) if missing else ""
            player.show_content(title, f"Yahoo Finance, fetched {stamp}\n\n{table}{note}")
        except Exception:
            pass
    text = " ".join(_spoken(q) for q in quotes)
    if missing:
        text += " I found no price for " + ", ".join(missing) + "."
    return text


# ── Entry point ───────────────────────────────────────────────────────────────

def run(parameters: dict, player=None, session_memory=None) -> str:
    try:
        return _run(parameters or {}, player)
    except Exception as e:
        print(f"[stock_quote] failed: {e!r}")
        return f"The stock lookup failed: {e}"


def _resolve_all(text: str) -> tuple[list[str], list[str]]:
    """Resolve every token in parallel, so several names cost one search's time."""
    tokens = _split(text)
    resolved: list[str] = []
    unknown: list[str] = []

    def one(tok):
        try:
            return tok, _resolve(tok)
        except Exception as e:
            print(f"[stock_quote] resolve {tok!r}: {e}")
            return tok, None

    if not tokens:
        return resolved, unknown
    with ThreadPoolExecutor(max_workers=min(8, len(tokens))) as ex:
        pairs = list(ex.map(one, tokens))
    for tok, s in pairs:
        if s and s not in resolved:
            resolved.append(s)
        elif not s:
            unknown.append(tok)
    return resolved, unknown


def _run(p: dict, player) -> str:
    action = str(p.get("action") or "").strip().lower()
    symbols_text = str(p.get("symbols") or "").strip()
    if not action:
        action = "quote" if symbols_text else "watchlist"

    if action == "list":
        wl = _get_watchlist()
        return ("Your watchlist is " + ", ".join(wl) + ".") if wl else "Your watchlist is empty."

    if action == "watchlist" or (action == "quote" and not symbols_text):
        wl = _get_watchlist()
        if not wl:
            return "Your watchlist is empty. Tell me which stocks to add."
        return _report("WATCHLIST", wl, player)

    if action in ("add", "remove"):
        if not symbols_text:
            return f"Which stocks should I {action}?"
        # Read-modify-write of the stored list: one change at a time, so two
        # calls made together can't overwrite each other.
        with _WATCHLIST_LOCK:
            return _change_watchlist(action, symbols_text)

    # quote
    resolved, unknown = _resolve_all(symbols_text)
    if not resolved:
        return f"I couldn't match {symbols_text} to a stock symbol."
    text = _report("STOCK QUOTE", resolved, player)
    if unknown:
        text += " I couldn't identify " + ", ".join(unknown) + "."
    return text


_WATCHLIST_LOCK = threading.Lock()


def _change_watchlist(action: str, symbols_text: str) -> str:
    """Add to or remove from the watchlist. Call with _WATCHLIST_LOCK held."""
    wl = _get_watchlist()
    if action == "add":
        resolved, unknown = _resolve_all(symbols_text)
        # Only keep symbols Yahoo actually prices, so the list stays usable.
        good, bad = _quotes(resolved) if resolved else ([], [])
        added = [q["symbol"].upper() for q in good if q["symbol"].upper() not in wl]
        wl += added
        _save_watchlist(wl)
        msg = (f"Added {', '.join(added)} to your watchlist." if added
               else "Those are already on your watchlist." if good else "")
        if bad or unknown:
            msg += " I couldn't find " + ", ".join(bad + unknown) + "."
        return msg.strip() or "I couldn't find those symbols."
    # remove: accept tickers as stored or names that resolve to them
    targets = set()
    for tok in _split(symbols_text):
        targets.add(tok.upper())
        alias = _ALIASES.get(tok.lower())
        if alias:
            targets.add(alias)
        elif tok.upper() not in wl:
            try:
                found = _resolve(tok)       # a name, e.g. "Ford" -> F
            except Exception:
                found = None
            if found:
                targets.add(found.upper())
    removed = [s for s in wl if s in targets]
    if not removed:
        return "None of those are on your watchlist."
    _save_watchlist([s for s in wl if s not in removed])
    return f"Removed {', '.join(removed)} from your watchlist."


def _test(values: dict) -> str:
    """Settings-form button: price the watchlist as typed in the form."""
    try:
        syms = [s.upper() for s in _split(str(values.get("watchlist") or DEFAULT_WATCHLIST))]
        quotes, missing = _quotes(syms)
        ok = ", ".join(f"{q['symbol']} {_money(q)}" for q in quotes)
        bad = f" — no data for {', '.join(missing)}" if missing else ""
        return (ok or "No prices returned") + bad
    except Exception as e:
        return f"Test failed: {e}"
