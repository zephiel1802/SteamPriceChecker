"""
Steam Price Checker - a small desktop app for looking up the current
Steam price (in VND and UAH) and historical lowest price of a PC game.

Accepts either a game title OR a Steam store URL like
    https://store.steampowered.com/app/<appid>/<slug>/
    https://store.steampowered.com/sub/<packageid>/

Sources:
  * Steam appdetails / packagedetails  - live regional prices (VND, UAH)
  * CheapShark API                     - historical lowest price across stores
  * IsThereAnyDeal API                 - Steam-only historical lowest price
  * open.er-api.com                    - USD -> VND/UAH conversion

------------------------------------------------------------------
Setup (run these once before launching the script):

    pip install customtkinter requests

Optional - enable the IsThereAnyDeal source (recommended):
    1. Register a free app at https://isthereanydeal.com/apps/my/
    2. Copy the API key it issues.
    3. Either set the ITAD_API_KEY env var:
           export ITAD_API_KEY=your_key_here
       OR paste it into the ITAD_API_KEY constant below.

Run:

    python steam_price_checker.py
------------------------------------------------------------------
"""

from __future__ import annotations

import os
import re
import sqlite3
import threading
import time
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import customtkinter as ctk
import requests


def _load_itad_key() -> str:
    """Read the ITAD key from $ITAD_API_KEY or a sibling `.itad_key` file."""
    env = os.environ.get("ITAD_API_KEY", "").strip()
    if env:
        return env
    key_path = Path(__file__).resolve().parent / ".itad_key"
    if key_path.exists():
        return key_path.read_text(encoding="utf-8").strip()
    return ""

CHEAPSHARK_BASE = "https://www.cheapshark.com/api/1.0"
STEAM_API_BASE = "https://store.steampowered.com/api"
ITAD_BASE = "https://api.isthereanydeal.com"
ITAD_STEAM_SHOP_ID = 61
FX_API = "https://open.er-api.com/v6/latest/USD"
STEAM_STORE_ID = "1"
REQUEST_TIMEOUT = 10

# Resolved at startup: env var first, then the gitignored `.itad_key` file.
ITAD_API_KEY = _load_itad_key()

STEAM_URL_RE = re.compile(
    r"store\.steampowered\.com/(app|sub|bundle)/(\d+)", re.IGNORECASE
)

DB_PATH = Path(__file__).resolve().parent / "price_history.db"
TRACKER_POLL_INTERVAL_SEC = 6 * 60 * 60  # poll watchlist every 6 hours
STEAMDB_URLS = {
    "app": "https://steamdb.info/app/{}/",
    "sub": "https://steamdb.info/sub/{}/",
}


class LookupError_(Exception):
    """Raised when we can't resolve a game or its price."""


# ---------- local price tracker (SQLite) ----------

class PriceStore:
    """Tiny SQLite-backed log of Steam regional prices over time."""

    SCHEMA = [
        """
        CREATE TABLE IF NOT EXISTS watchlist (
            ref_id  TEXT NOT NULL,
            kind    TEXT NOT NULL,
            title   TEXT,
            added_at TEXT NOT NULL,
            PRIMARY KEY (ref_id, kind)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS price_history (
            ref_id      TEXT NOT NULL,
            kind        TEXT NOT NULL,
            country     TEXT NOT NULL,
            price_minor INTEGER NOT NULL,
            currency    TEXT NOT NULL,
            captured_at TEXT NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_price_history_ref ON price_history(ref_id, kind, country)",
    ]

    def __init__(self, path: Path = DB_PATH) -> None:
        self.path = path
        self._lock = threading.Lock()
        with self._connect() as conn:
            for stmt in self.SCHEMA:
                conn.execute(stmt)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def add_to_watchlist(self, ref_id: str, kind: str, title: str | None) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO watchlist(ref_id, kind, title, added_at) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(ref_id, kind) DO UPDATE SET title=COALESCE(excluded.title, title)",
                (ref_id, kind, title, now),
            )

    def record_observation(
        self, ref_id: str, kind: str, country: str, price_minor: int, currency: str
    ) -> None:
        """Insert only if the price differs from the latest stored observation."""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT price_minor, currency FROM price_history "
                "WHERE ref_id=? AND kind=? AND country=? "
                "ORDER BY captured_at DESC LIMIT 1",
                (ref_id, kind, country),
            ).fetchone()
            if row and row["price_minor"] == price_minor and row["currency"] == currency:
                return  # no change since last poll → skip
            conn.execute(
                "INSERT INTO price_history(ref_id, kind, country, price_minor, currency, captured_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (ref_id, kind, country, price_minor, currency, now),
            )

    def get_low(self, ref_id: str, kind: str, country: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT price_minor, currency, captured_at FROM price_history "
                "WHERE ref_id=? AND kind=? AND country=? "
                "ORDER BY price_minor ASC, captured_at ASC LIMIT 1",
                (ref_id, kind, country),
            ).fetchone()
            if not row:
                return None
            return {
                "minor": row["price_minor"],
                "currency": row["currency"],
                "captured_at": row["captured_at"],
            }

    def get_tracking_info(self, ref_id: str, kind: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            wl = conn.execute(
                "SELECT added_at FROM watchlist WHERE ref_id=? AND kind=?",
                (ref_id, kind),
            ).fetchone()
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM price_history WHERE ref_id=? AND kind=?",
                (ref_id, kind),
            ).fetchone()["n"]
        if not wl:
            return None
        return {"added_at": wl["added_at"], "observations": count}

    def get_watchlist(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT ref_id, kind, title FROM watchlist").fetchall()
        return [dict(r) for r in rows]


_PRICE_STORE: PriceStore | None = None


def get_price_store() -> PriceStore:
    global _PRICE_STORE
    if _PRICE_STORE is None:
        _PRICE_STORE = PriceStore()
    return _PRICE_STORE


def _record_current_prices(
    ref_id: str, kind: str, current: dict[str, dict[str, Any] | None]
) -> None:
    """Push the regional prices returned by Steam into the local store."""
    store = get_price_store()
    for code, entry in current.items():
        if not entry:
            continue
        country = "vn" if code == "VND" else "ua"
        store.record_observation(
            ref_id, kind, country, int(entry["minor"]), entry["currency"]
        )


def _local_low_block(ref_id: str, kind: str) -> dict[str, Any]:
    """Build the result block describing the locally-observed lowest price."""
    store = get_price_store()
    info = store.get_tracking_info(ref_id, kind)
    if not info:
        return {"tracked": False}
    out: dict[str, Any] = {
        "tracked": True,
        "added_at": info["added_at"],
        "observations": info["observations"],
        "regions": {"VND": None, "UAH": None},
    }
    for country, code in (("vn", "VND"), ("ua", "UAH")):
        low = store.get_low(ref_id, kind, country)
        if not low:
            continue
        display_amount = low["minor"] / 100
        when = low["captured_at"][:10]  # YYYY-MM-DD
        out["regions"][code] = f"{format_currency(display_amount, low['currency'])}  (on {when})"
    return out


# ---------- background poller ----------

class BackgroundTracker(threading.Thread):
    """Wakes periodically and re-polls Steam for every watched ref."""

    def __init__(self, interval_sec: int = TRACKER_POLL_INTERVAL_SEC) -> None:
        super().__init__(daemon=True, name="price-tracker")
        self.interval = interval_sec
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        # Small startup delay so we don't double-poll right after a user search.
        if self._stop.wait(timeout=60):
            return
        while not self._stop.is_set():
            try:
                self._poll_once()
            except Exception:
                pass  # don't let one bad cycle kill the thread
            if self._stop.wait(timeout=self.interval):
                return

    def _poll_once(self) -> None:
        store = get_price_store()
        for entry in store.get_watchlist():
            if self._stop.is_set():
                return
            ref_id = entry["ref_id"]
            kind = entry["kind"]
            try:
                if kind == "app":
                    prices = _current_prices_for_app(ref_id)
                elif kind == "sub":
                    prices, _ = _current_prices_for_package(ref_id)
                else:
                    continue
                _record_current_prices(ref_id, kind, prices)
            except requests.RequestException:
                continue


# ---------- input parsing ----------

def extract_steam_ref(text: str) -> tuple[str, str] | None:
    """Return (kind, id) where kind is 'app', 'sub', or 'bundle'."""
    match = STEAM_URL_RE.search(text)
    if not match:
        return None
    return match.group(1).lower(), match.group(2)


# ---------- CheapShark ----------

def cheapshark_lookup_by_steam_app_id(steam_app_id: str) -> dict[str, Any] | None:
    """Find a CheapShark game entry for a given Steam appID, or None."""
    resp = requests.get(
        f"{CHEAPSHARK_BASE}/games",
        params={"steamAppID": steam_app_id},
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    results = resp.json()
    if not results:
        return None
    # API may return a list or a single object depending on version
    if isinstance(results, list):
        return results[0]
    return results


def cheapshark_search_by_title(title: str) -> dict[str, Any]:
    """Title search on CheapShark; returns the best-matching entry."""
    resp = requests.get(
        f"{CHEAPSHARK_BASE}/games",
        params={"title": title, "limit": 10},
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    results = resp.json()
    if not results:
        raise LookupError_(f'No games found matching "{title}".')

    needle = title.strip().lower()
    for entry in results:
        if entry.get("external", "").lower() == needle:
            return entry
    return results[0]


def cheapshark_fetch_details(game_id: str) -> dict[str, Any]:
    resp = requests.get(
        f"{CHEAPSHARK_BASE}/games",
        params={"id": game_id},
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json()
    if not data or "info" not in data:
        raise LookupError_("Game details were not available on CheapShark.")
    return data


# ---------- Steam ----------

def steam_fetch_price(app_id: str, country_code: str) -> dict[str, Any] | None:
    """Return Steam's price_overview block for the given appID & cc, or None."""
    resp = requests.get(
        f"{STEAM_API_BASE}/appdetails",
        params={"appids": app_id, "cc": country_code, "filters": "price_overview"},
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    payload = resp.json() or {}
    entry = payload.get(str(app_id)) or {}
    if not entry.get("success"):
        return None
    data = entry.get("data") or {}
    # When a game is free or unavailable in that region, price_overview is absent.
    return data.get("price_overview")


def steam_fetch_title(app_id: str) -> str | None:
    """Pull the canonical Steam title via appdetails (basic filter)."""
    resp = requests.get(
        f"{STEAM_API_BASE}/appdetails",
        params={"appids": app_id, "filters": "basic"},
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    payload = resp.json() or {}
    entry = payload.get(str(app_id)) or {}
    if not entry.get("success"):
        return None
    return (entry.get("data") or {}).get("name")


def steam_fetch_editions(app_id: str) -> list[dict[str, Any]]:
    """Return the list of purchasable editions (subs) tied to an app.

    Steam exposes them in `package_groups[0].subs`. Each entry maps to a
    separate package SKU (Standard / Deluxe / Ultimate / etc.).

    Note: Steam's `appdetails` endpoint ignores `filters=package_groups`
    (it silently returns an empty `data`), so we deliberately fetch the
    full payload here.
    """
    resp = requests.get(
        f"{STEAM_API_BASE}/appdetails",
        params={"appids": app_id, "cc": "us", "l": "en"},
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    payload = resp.json() or {}
    entry = payload.get(str(app_id)) or {}
    if not entry.get("success"):
        return []
    groups = (entry.get("data") or {}).get("package_groups") or []
    if not groups:
        return []
    subs = groups[0].get("subs") or []

    tag_re = re.compile(r"<[^>]+>")
    price_tail_re = re.compile(r"\s*-\s*\$[\d,.]+.*$")
    editions: list[dict[str, Any]] = []
    for sub in subs:
        pid = sub.get("packageid")
        if not pid:
            continue
        raw = sub.get("option_text") or ""
        name = tag_re.sub("", raw)
        name = price_tail_re.sub("", name).strip()
        editions.append({"package_id": str(pid), "name": name or f"Package {pid}"})
    return editions


def steam_fetch_package(package_id: str, country_code: str) -> dict[str, Any] | None:
    """Return the `data` block of packagedetails for a sub/package id."""
    resp = requests.get(
        f"{STEAM_API_BASE}/packagedetails",
        params={"packageids": package_id, "cc": country_code},
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    payload = resp.json() or {}
    entry = payload.get(str(package_id)) or {}
    if not entry.get("success"):
        return None
    return entry.get("data") or None


# ---------- IsThereAnyDeal ----------

def itad_lookup(app_id: str | None = None, title: str | None = None) -> dict[str, Any] | None:
    """Resolve a Steam appID (or title) into ITAD's internal game id."""
    if not ITAD_API_KEY:
        return None
    params: dict[str, str] = {"key": ITAD_API_KEY}
    if app_id:
        params["appid"] = str(app_id)
    elif title:
        params["title"] = title
    else:
        return None
    resp = requests.get(f"{ITAD_BASE}/games/lookup/v1", params=params, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    data = resp.json() or {}
    if not data.get("found"):
        return None
    return data.get("game")


def itad_steam_historical_low(game_id: str, country: str) -> tuple[float, str, str] | None:
    """Return (price, currency, date_str) for Steam's all-time low in `country`."""
    if not ITAD_API_KEY:
        return None
    resp = requests.post(
        f"{ITAD_BASE}/games/storelow/v2",
        params={"key": ITAD_API_KEY, "country": country, "shops": str(ITAD_STEAM_SHOP_ID)},
        json=[game_id],
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json() or []
    if not data:
        return None
    lows = data[0].get("lows") or []
    for low in lows:
        shop = low.get("shop") or {}
        if shop.get("id") != ITAD_STEAM_SHOP_ID:
            continue
        price = (low.get("price") or {}).get("amount")
        currency = (low.get("price") or {}).get("currency") or ""
        if price is None:
            return None
        ts = low.get("timestamp")
        if ts:
            try:
                date_str = datetime.fromisoformat(ts.replace("Z", "+00:00")).strftime("%b %d, %Y")
            except ValueError:
                date_str = "unknown date"
        else:
            date_str = "unknown date"
        return float(price), currency, date_str
    return None


def steam_storesearch(term: str) -> dict[str, Any] | None:
    """Fall back to Steam's own search; returns the first app-typed hit."""
    items = steam_storesearch_all(term)
    for item in items:
        if item.get("type") == "app" and item.get("id"):
            return item
    return items[0] if items else None


def steam_storesearch_all(term: str, limit: int = 20) -> list[dict[str, Any]]:
    """Return all Steam-search hits (app-typed first)."""
    resp = requests.get(
        f"{STEAM_API_BASE}/storesearch",
        params={"term": term, "cc": "us", "l": "en"},
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    payload = resp.json() or {}
    items = payload.get("items") or []
    # Apps first, then everything else, then truncate
    apps = [i for i in items if i.get("type") == "app" and i.get("id")]
    others = [i for i in items if i not in apps and i.get("id")]
    return (apps + others)[:limit]


# ---------- FX ----------

def fetch_fx_rates() -> dict[str, float]:
    """Get current USD-based FX rates; returns {} on failure (non-fatal)."""
    try:
        resp = requests.get(FX_API, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json() or {}
        if data.get("result") != "success":
            return {}
        return data.get("rates") or {}
    except requests.RequestException:
        return {}


def format_currency(amount: float, currency: str) -> str:
    if currency == "VND":
        return f"{amount:,.0f} ₫"
    if currency == "UAH":
        return f"{amount:,.2f} ₴"
    if currency == "USD":
        return f"${amount:,.2f}"
    return f"{amount:,.2f} {currency}"


# ---------- orchestration ----------

def _current_prices_for_app(app_id: str) -> dict[str, dict[str, Any] | None]:
    """For each region: {'display': str, 'minor': int, 'currency': str} or None."""
    current: dict[str, dict[str, Any] | None] = {"VND": None, "UAH": None}
    for cc, code in (("vn", "VND"), ("ua", "UAH")):
        overview = steam_fetch_price(app_id, cc)
        if not overview or overview.get("final") is None:
            continue
        minor = int(overview["final"])
        currency = overview.get("currency") or code
        display = overview.get("final_formatted") or format_currency(minor / 100, currency)
        current[code] = {"display": display, "minor": minor, "currency": currency}
    return current


def _current_prices_for_package(
    package_id: str,
) -> tuple[dict[str, dict[str, Any] | None], str | None]:
    current: dict[str, dict[str, Any] | None] = {"VND": None, "UAH": None}
    name: str | None = None
    for cc, code in (("vn", "VND"), ("ua", "UAH")):
        data = steam_fetch_package(package_id, cc)
        if not data:
            continue
        name = name or data.get("name")
        price = data.get("price") or {}
        if price.get("final") is None:
            continue
        minor = int(price["final"])
        currency = price.get("currency") or code
        display = format_currency(minor / 100, currency)
        current[code] = {"display": display, "minor": minor, "currency": currency}
    return current, name


def _historical_low_from_cheapshark(cs_entry: dict[str, Any] | None) -> tuple[float, str] | None:
    if not cs_entry:
        return None
    details = cs_entry.get("_details")
    if details is None:
        game_id = cs_entry.get("gameID")
        if not game_id:
            return None
        details = cheapshark_fetch_details(str(game_id))
    cheapest = (details or {}).get("cheapestPriceEver") or {}
    price = cheapest.get("price")
    if price is None:
        return None
    ts = cheapest.get("date")
    date_str = (
        datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%b %d, %Y")
        if ts else "unknown date"
    )
    return float(price), date_str


def _convert_historical(historical_usd: tuple[float, str] | None) -> tuple[str | None, str | None]:
    if historical_usd is None:
        return None, None
    rates = fetch_fx_rates()
    usd_amount = historical_usd[0]
    vnd = format_currency(usd_amount * rates["VND"], "VND") if rates.get("VND") else None
    uah = format_currency(usd_amount * rates["UAH"], "UAH") if rates.get("UAH") else None
    return vnd, uah


def _itad_steam_low_block(app_id: str | None, title: str | None) -> dict[str, Any] | None:
    """Look up ITAD's Steam-only historical low in VN and UA regions.

    For each region we try to get a native-currency price. If ITAD answers
    in USD (i.e. no per-region history for that title), we render the USD
    figure with today's FX as a clearly-labeled fallback.
    """
    if not ITAD_API_KEY:
        return {"status": "missing_key"}
    try:
        game = itad_lookup(app_id=app_id, title=title)
        if not game or not game.get("id"):
            return {"status": "not_found"}

        regions: dict[str, dict[str, Any] | None] = {"VND": None, "UAH": None}
        rates_cache: dict[str, float] | None = None  # lazily fetched

        for country, code in (("VN", "VND"), ("UA", "UAH")):
            low = itad_steam_historical_low(game["id"], country)
            if low is None:
                continue
            price, currency, date_str = low
            currency_norm = (currency or "").upper()

            if currency_norm == code:
                # Native regional price — what we actually want
                regions[code] = {
                    "kind": "native",
                    "display": f"{format_currency(price, code)}  (on {date_str})",
                }
            else:
                # ITAD returned a non-native (typically USD) price for this region.
                if rates_cache is None:
                    rates_cache = fetch_fx_rates()
                base_label = format_currency(price, currency_norm or "USD")
                converted = None
                if currency_norm == "USD" and rates_cache.get(code):
                    converted = format_currency(price * rates_cache[code], code)
                if converted:
                    display = (
                        f"{converted}  (≈ {base_label}, on {date_str}; "
                        f"ITAD has no native {code} history — FX approx.)"
                    )
                else:
                    display = (
                        f"{base_label}  (on {date_str}; "
                        f"ITAD has no native {code} history)"
                    )
                regions[code] = {"kind": "fx", "display": display}

        if not any(regions.values()):
            return {"status": "no_low"}

        return {"status": "ok", "regions": regions}
    except requests.RequestException as exc:
        return {"status": "error", "detail": str(exc)}


def resolve_game(user_input: str) -> dict[str, Any]:
    """
    Resolve a Steam URL (app/sub) or a title into a result dict:
        {
            "title": str,
            "kind": "app" | "sub",
            "ref_id": str,
            "current": {"VND": str|None, "UAH": str|None},
            "historical": {
                "usd": (price_usd: float, date_str: str) | None,
                "vnd": str | None,
                "uah": str | None,
            },
            "notes": list[str],
        }
    """
    notes: list[str] = []
    ref = extract_steam_ref(user_input)

    # ---- Package / sub URL ----
    if ref and ref[0] == "sub":
        package_id = ref[1]
        current, pkg_name = _current_prices_for_package(package_id)
        title = pkg_name or f"Steam package {package_id}"
        if not any(current.values()):
            raise LookupError_(f"Steam returned no price for package {package_id}.")
        # Try to also look up a historical low by package name (often misses)
        cs_entry = None
        if pkg_name:
            try:
                cs_entry = cheapshark_search_by_title(pkg_name)
            except LookupError_:
                cs_entry = None
        historical_usd = _historical_low_from_cheapshark(cs_entry)
        if historical_usd is None:
            notes.append("CheapShark doesn't track historical lows for Steam packages/bundles.")
        h_vnd, h_uah = _convert_historical(historical_usd)
        # ITAD doesn't have package-level history either, but try by name as a courtesy.
        itad_block = _itad_steam_low_block(app_id=None, title=pkg_name)
        get_price_store().add_to_watchlist(package_id, "sub", title)
        _record_current_prices(package_id, "sub", current)
        return {
            "title": title,
            "kind": "sub",
            "ref_id": package_id,
            "current": current,
            "historical": {"usd": historical_usd, "vnd": h_vnd, "uah": h_uah},
            "itad": itad_block,
            "local": _local_low_block(package_id, "sub"),
            "notes": notes,
        }

    # ---- Bundle URL (Steam doesn't expose a clean public API) ----
    if ref and ref[0] == "bundle":
        raise LookupError_(
            "Steam bundle URLs aren't supported — Steam doesn't expose a public price API for bundles. "
            "Try the individual app URL instead."
        )

    # ---- App URL ----
    if ref and ref[0] == "app":
        app_id = ref[1]
        title = steam_fetch_title(app_id) or f"Steam appID {app_id}"
        cs_entry = cheapshark_lookup_by_steam_app_id(app_id)
    else:
        # ---- Title search: CheapShark first, then Steam storesearch fallback ----
        try:
            cs_entry = cheapshark_search_by_title(user_input)
        except LookupError_:
            cs_entry = None

        app_id: str | None = None
        title: str | None = None

        if cs_entry:
            game_id = cs_entry.get("gameID")
            if game_id:
                details_tmp = cheapshark_fetch_details(str(game_id))
                info = details_tmp.get("info", {}) or {}
                app_id = str(info.get("steamAppID") or "") or None
                title = info.get("title") or cs_entry.get("external")
                cs_entry["_details"] = details_tmp

        if not app_id:
            # Ask Steam's search directly
            hit = steam_storesearch(user_input)
            if not hit or not hit.get("id"):
                raise LookupError_(f'No games found matching "{user_input}" on CheapShark or Steam.')
            app_id = str(hit["id"])
            title = title or hit.get("name") or f"Steam appID {app_id}"
            if cs_entry is None:
                cs_entry = cheapshark_lookup_by_steam_app_id(app_id)
                if cs_entry is None:
                    notes.append("CheapShark has no historical-low data for this title.")

    current = _current_prices_for_app(app_id)
    historical_usd = _historical_low_from_cheapshark(cs_entry)
    h_vnd, h_uah = _convert_historical(historical_usd)
    itad_block = _itad_steam_low_block(app_id=app_id, title=title)
    try:
        editions = steam_fetch_editions(app_id)
    except requests.RequestException:
        editions = []
    resolved_title = title or f"Steam appID {app_id}"
    get_price_store().add_to_watchlist(app_id, "app", resolved_title)
    _record_current_prices(app_id, "app", current)

    return {
        "title": resolved_title,
        "kind": "app",
        "ref_id": app_id,
        "current": current,
        "historical": {"usd": historical_usd, "vnd": h_vnd, "uah": h_uah},
        "itad": itad_block,
        "local": _local_low_block(app_id, "app"),
        "editions": editions,
        "notes": notes,
    }


# ---------- UI ----------

class PriceCheckerApp(ctk.CTk):
    def __init__(self) -> None:
        super().__init__()
        ctk.set_appearance_mode("System")
        ctk.set_default_color_theme("blue")

        self.title("Steam Price Checker")
        self.geometry("600x560")
        self.minsize(520, 500)

        self.grid_columnconfigure(0, weight=1)

        header = ctk.CTkLabel(
            self,
            text="Steam Price Checker",
            font=ctk.CTkFont(size=22, weight="bold"),
        )
        header.grid(row=0, column=0, padx=24, pady=(24, 8), sticky="w")

        search_row = ctk.CTkFrame(self, fg_color="transparent")
        search_row.grid(row=1, column=0, padx=24, pady=(0, 16), sticky="ew")
        search_row.grid_columnconfigure(0, weight=1)

        self.entry = ctk.CTkEntry(
            search_row,
            placeholder_text="Game title or Steam URL (e.g. https://store.steampowered.com/app/1145360/)",
            height=38,
        )
        self.entry.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.entry.bind("<Return>", lambda _e: self.start_search())

        self.search_button = ctk.CTkButton(
            search_row,
            text="Search",
            width=110,
            height=38,
            command=self.start_search,
        )
        self.search_button.grid(row=0, column=1)

        # Action row: Back to candidates + SteamDB deep-link. Both disabled until applicable.
        self._last_steamdb_url: str | None = None
        self._last_candidates_query: str | None = None
        self._last_candidates: list[dict[str, Any]] = []
        self.action_row = ctk.CTkFrame(self, fg_color="transparent")
        self.action_row.grid(row=2, column=0, padx=24, pady=(0, 8), sticky="ew")
        self.back_button = ctk.CTkButton(
            self.action_row,
            text="← Back to matches",
            width=160,
            height=32,
            command=self._go_back_to_candidates,
            state="disabled",
        )
        self.back_button.grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.steamdb_button = ctk.CTkButton(
            self.action_row,
            text="Open in SteamDB ↗",
            width=180,
            height=32,
            command=self._open_steamdb,
            state="disabled",
        )
        self.steamdb_button.grid(row=0, column=1, sticky="w")

        self.grid_rowconfigure(3, weight=1)
        self.result_frame = ctk.CTkFrame(self)
        self.result_frame.grid(row=3, column=0, padx=24, pady=(0, 16), sticky="nsew")
        self.result_frame.grid_columnconfigure(0, weight=1)
        self.result_frame.grid_rowconfigure(0, weight=1)

        # Scrollable read-only text view for normal results
        self.result_textbox = ctk.CTkTextbox(
            self.result_frame,
            wrap="word",
            font=ctk.CTkFont(size=13),
            activate_scrollbars=True,
        )
        self.result_textbox.grid(row=0, column=0, padx=12, pady=12, sticky="nsew")
        self._set_textbox(
            "Enter a game title or paste a Steam store URL, then press Search."
        )

        # Scrollable list of candidate matches (shown only when ambiguous)
        self.candidates_frame = ctk.CTkScrollableFrame(
            self.result_frame,
            label_text="Multiple matches — click one to look it up",
        )
        self.candidates_frame.grid_columnconfigure(0, weight=1)
        # Don't grid it yet — toggled in _show_candidates / _show_text_view

        # Editions strip — shown beneath the result text when an app has multiple SKUs
        self.editions_frame = ctk.CTkScrollableFrame(
            self.result_frame,
            label_text="Editions — click to price this version",
            height=150,
        )
        self.editions_frame.grid_columnconfigure(0, weight=1)
        # Not gridded by default; populated in _show_editions_panel

        self.status_label = ctk.CTkLabel(
            self,
            text="Steam · CheapShark · IsThereAnyDeal · Local tracker (SQLite, polled every 6h)",
            font=ctk.CTkFont(size=11),
            text_color=("gray40", "gray70"),
        )
        self.status_label.grid(row=4, column=0, padx=24, pady=(0, 14), sticky="w")

    def start_search(self) -> None:
        query = self.entry.get().strip()
        if not query:
            self.show_message("Please type a game title or paste a Steam URL first.", is_error=True)
            return

        # If the user is starting a fresh search unrelated to the cached candidate
        # list, drop the cache so the back button doesn't lead somewhere stale.
        if self._last_candidates:
            cached_ids = {str(c.get("id")) for c in self._last_candidates}
            ref = extract_steam_ref(query)
            is_from_candidates = (
                query == self._last_candidates_query
                or (ref is not None and ref[1] in cached_ids)
            )
            if not is_from_candidates:
                self._last_candidates = []
                self._last_candidates_query = None

        self.search_button.configure(state="disabled", text="Searching…")
        self.show_message(f"Looking up {query!r}…")
        threading.Thread(target=self._do_search, args=(query,), daemon=True).start()

    def _do_search(self, query: str) -> None:
        # For free-text titles, give the user a picker when there's ambiguity.
        try:
            if extract_steam_ref(query) is None:
                candidates = steam_storesearch_all(query)
                if len(candidates) > 1:
                    self.after(0, lambda c=candidates: self._finish_candidates(query, c))
                    return
        except requests.RequestException:
            # If even the search call fails, fall through to resolve_game which
            # has its own error handling, so the user sees one consistent error.
            pass

        try:
            result = resolve_game(query)
        except requests.Timeout:
            self.after(0, lambda: self._finish(error="The request timed out. Check your network and try again."))
            return
        except requests.ConnectionError:
            self.after(0, lambda: self._finish(error="Could not reach the network. Are you online?"))
            return
        except requests.HTTPError as exc:
            msg = f"HTTP error from upstream API: {exc}."
            self.after(0, lambda m=msg: self._finish(error=m))
            return
        except LookupError_ as exc:
            msg = str(exc)
            self.after(0, lambda m=msg: self._finish(error=m))
            return
        except Exception as exc:
            msg = f"Unexpected error: {exc}"
            self.after(0, lambda m=msg: self._finish(error=m))
            return

        formatted = self._format_result(result)
        url = self._steamdb_url_for(result)
        editions = result.get("editions") or []
        ref_id = result.get("ref_id") or ""
        self.after(
            0,
            lambda r=formatted, u=url, e=editions, rid=ref_id: self._finish(
                result=r, steamdb_url=u, editions=e, ref_id=rid
            ),
        )

    @staticmethod
    def _steamdb_url_for(result: dict[str, Any]) -> str | None:
        kind = result.get("kind")
        ref_id = result.get("ref_id")
        if not kind or not ref_id or kind not in STEAMDB_URLS:
            return None
        return STEAMDB_URLS[kind].format(ref_id)

    def _open_steamdb(self) -> None:
        if self._last_steamdb_url:
            webbrowser.open(self._last_steamdb_url)

    @staticmethod
    def _format_result(result: dict[str, Any]) -> str:
        lines = [f"🎮  {result['title']}"]
        kind = result.get("kind", "app")
        ref_id = result.get("ref_id")
        if ref_id:
            label = "Steam appID" if kind == "app" else "Steam packageID"
            lines.append(f"{label}: {ref_id}")
        lines.append("")

        lines.append("Current price on Steam")
        vnd_entry = result["current"].get("VND")
        uah_entry = result["current"].get("UAH")
        lines.append(f"  VND : {vnd_entry['display'] if vnd_entry else 'not available in this region'}")
        lines.append(f"  UAH : {uah_entry['display'] if uah_entry else 'not available in this region'}")
        lines.append("")

        hist = result["historical"]
        lines.append("Historical low — CheapShark (across all tracked stores)")
        if hist["usd"] is not None:
            usd_amount, date_str = hist["usd"]
            lines.append(f"  USD : {format_currency(usd_amount, 'USD')}  (on {date_str})")
            lines.append(f"  VND : {hist['vnd'] if hist['vnd'] else 'FX unavailable'} (approx., today's FX)")
            lines.append(f"  UAH : {hist['uah'] if hist['uah'] else 'FX unavailable'} (approx., today's FX)")
        else:
            lines.append("  not available")
        lines.append("")

        itad = result.get("itad") or {}
        lines.append("Historical low — IsThereAnyDeal (Steam store, native regional price)")
        status = itad.get("status")
        if status == "ok":
            regions = itad.get("regions") or {}
            for code, label in (("VND", "VND"), ("UAH", "UAH")):
                entry = regions.get(code)
                if entry:
                    lines.append(f"  {label} : {entry['display']}")
                else:
                    lines.append(f"  {label} : no Steam {code} low recorded")
        elif status == "missing_key":
            lines.append("  Set ITAD_API_KEY env var (or .itad_key file) to enable.")
            lines.append("  Free key at https://isthereanydeal.com/apps/my/")
        elif status == "not_found":
            lines.append("  IsThereAnyDeal has no record of this title.")
        elif status == "no_low":
            lines.append("  No Steam-store historical low recorded for VN/UA.")
        elif status == "error":
            lines.append(f"  Lookup failed: {itad.get('detail', 'unknown error')}")
        else:
            lines.append("  not available")

        editions = result.get("editions") or []
        if editions:
            lines.append("")
            label = "edition" if len(editions) == 1 else "editions"
            lines.append(f"Available on Steam ({len(editions)} {label} — click below to price)")
            for ed in editions:
                lines.append(f"  • {ed['name']}    [SUB {ed['package_id']}]")

        local = result.get("local") or {}
        if local.get("tracked"):
            lines.append("")
            lines.append("Local tracker — lowest price you've personally observed")
            added = local.get("added_at", "")[:10]
            obs = local.get("observations", 0)
            lines.append(f"  Tracking since {added} · {obs} observation(s) recorded")
            regions = local.get("regions") or {}
            for code in ("VND", "UAH"):
                entry = regions.get(code)
                lines.append(f"  {code} : {entry if entry else 'no observations yet'}")

        for note in result.get("notes") or []:
            lines.append("")
            lines.append(f"Note: {note}")

        return "\n".join(lines)

    def _finish(
        self,
        result: str | None = None,
        error: str | None = None,
        steamdb_url: str | None = None,
        editions: list[dict[str, Any]] | None = None,
        ref_id: str = "",
    ) -> None:
        self.search_button.configure(state="normal", text="Search")
        self._last_steamdb_url = steamdb_url
        self.steamdb_button.configure(state="normal" if steamdb_url else "disabled")
        has_cached_list = bool(self._last_candidates and self._last_candidates_query)
        self.back_button.configure(
            state="normal" if has_cached_list and result is not None else "disabled"
        )
        if error is not None:
            self.show_message(error, is_error=True)
            self.editions_frame.grid_forget()
        elif result is not None:
            self.show_message(result)
            self._show_editions_panel(ref_id, editions or [])

    def _finish_candidates(self, query: str, candidates: list[dict[str, Any]]) -> None:
        self.search_button.configure(state="normal", text="Search")
        self._show_candidates(query, candidates)

    def show_message(self, text: str, *, is_error: bool = False) -> None:
        self._show_text_view()
        color = ("#b00020", "#ff6b6b") if is_error else ("gray10", "gray90")
        self.result_textbox.configure(text_color=color)
        self._set_textbox(text)

    def _set_textbox(self, text: str) -> None:
        self.result_textbox.configure(state="normal")
        self.result_textbox.delete("1.0", "end")
        self.result_textbox.insert("1.0", text)
        self.result_textbox.configure(state="disabled")

    def _show_text_view(self) -> None:
        self.candidates_frame.grid_forget()
        self.result_textbox.grid(row=0, column=0, padx=12, pady=(12, 6), sticky="nsew")

    def _show_candidates_view(self) -> None:
        self.result_textbox.grid_forget()
        self.editions_frame.grid_forget()
        self.candidates_frame.grid(row=0, column=0, padx=12, pady=12, sticky="nsew")

    def _show_editions_panel(self, ref_id: str, editions: list[dict[str, Any]]) -> None:
        # Clear any previously rendered edition rows
        for child in self.editions_frame.winfo_children():
            child.destroy()

        if not editions:
            self.editions_frame.grid_forget()
            self.result_frame.grid_rowconfigure(0, weight=1)
            self.result_frame.grid_rowconfigure(1, weight=0)
            return

        for i, ed in enumerate(editions):
            label = f"{ed['name']}    [SUB {ed['package_id']}]"
            btn = ctk.CTkButton(
                self.editions_frame,
                text=label,
                anchor="w",
                height=32,
                fg_color=("gray85", "gray25"),
                hover_color=("gray75", "gray35"),
                text_color=("gray10", "gray90"),
                command=lambda p=ed["package_id"]: self._open_package(p),
            )
            btn.grid(row=i, column=0, sticky="ew", padx=4, pady=2)

        # Give the textbox most of the vertical space, editions a fixed strip
        self.result_frame.grid_rowconfigure(0, weight=1)
        self.result_frame.grid_rowconfigure(1, weight=0)
        self.editions_frame.grid(row=1, column=0, padx=12, pady=(0, 12), sticky="ew")

    def _open_package(self, package_id: str) -> None:
        # Preserve the candidates cache so Back can still return to the original list
        cached_query = self._last_candidates_query
        cached_list = list(self._last_candidates)
        url = f"https://store.steampowered.com/sub/{package_id}/"
        self.entry.delete(0, "end")
        self.entry.insert(0, url)
        self.start_search()
        self._last_candidates_query = cached_query
        self._last_candidates = cached_list

    def _show_candidates(self, query: str, candidates: list[dict[str, Any]]) -> None:
        # Remember so the user can come back from a drilled-in result
        self._last_candidates_query = query
        self._last_candidates = list(candidates)

        # Clear previous candidate widgets
        for child in self.candidates_frame.winfo_children():
            child.destroy()

        hint = ctk.CTkLabel(
            self.candidates_frame,
            text=f'Steam search for "{query}" returned {len(candidates)} matches.',
            anchor="w",
            font=ctk.CTkFont(size=12),
            text_color=("gray30", "gray70"),
        )
        hint.grid(row=0, column=0, sticky="ew", padx=8, pady=(4, 8))

        for i, item in enumerate(candidates, start=1):
            app_id = str(item.get("id") or "")
            name = item.get("name") or f"Steam appID {app_id}"
            item_type = (item.get("type") or "app").upper()
            price_block = item.get("price") or {}
            price_hint = ""
            if price_block.get("final") is not None:
                price_hint = f" · {format_currency(price_block['final'] / 100, 'USD')}"
            label = f"{name}    [{item_type} {app_id}]{price_hint}"

            btn = ctk.CTkButton(
                self.candidates_frame,
                text=label,
                anchor="w",
                height=36,
                fg_color=("gray85", "gray25"),
                hover_color=("gray75", "gray35"),
                text_color=("gray10", "gray90"),
                command=lambda a=app_id: self._pick_candidate(a),
            )
            btn.grid(row=i, column=0, sticky="ew", padx=4, pady=2)

        self._show_candidates_view()
        self._last_steamdb_url = None
        self.steamdb_button.configure(state="disabled")
        self.back_button.configure(state="disabled")  # already on the list

    def _pick_candidate(self, app_id: str) -> None:
        # Treat the selection as if the user pasted that game's Steam URL,
        # but keep the candidate list cached so "Back" can restore it.
        cached_query = self._last_candidates_query
        cached_list = list(self._last_candidates)
        url = f"https://store.steampowered.com/app/{app_id}/"
        self.entry.delete(0, "end")
        self.entry.insert(0, url)
        self.start_search()
        self._last_candidates_query = cached_query
        self._last_candidates = cached_list

    def _go_back_to_candidates(self) -> None:
        if not self._last_candidates or not self._last_candidates_query:
            return
        self.entry.delete(0, "end")
        self.entry.insert(0, self._last_candidates_query)
        self._show_candidates(self._last_candidates_query, self._last_candidates)


def main() -> None:
    get_price_store()  # initialize schema before any thread touches it
    tracker = BackgroundTracker()
    tracker.start()
    app = PriceCheckerApp()
    try:
        app.mainloop()
    finally:
        tracker.stop()


if __name__ == "__main__":
    main()
