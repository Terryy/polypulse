import json
import os
from datetime import datetime, timedelta, timezone

import requests

# --- CONFIGURATION ---
# Keep the feed active enough to prove the scanner is working, while the UI still
# highlights larger trades with whale tiers.
MIN_TRADE_USD = int(os.getenv("POLYPULSE_MIN_TRADE_USD", "100"))
LOOKBACK_HOURS = int(os.getenv("POLYPULSE_LOOKBACK_HOURS", "24"))
ARCHIVE_DAYS = int(os.getenv("POLYPULSE_ARCHIVE_DAYS", "365"))
MAX_TRADES = int(os.getenv("POLYPULSE_MAX_TRADES", "10000"))
DATA_API_URL = "https://data-api.polymarket.com/v2/trades"

BASE_DIR = os.path.dirname(__file__)
ROOT_DIR = os.path.abspath(os.path.join(BASE_DIR, ".."))
DATA_PATH = os.path.join(ROOT_DIR, "data", "whales.json")


def utc_now():
    return datetime.now(timezone.utc)


def load_existing_trades():
    if not os.path.exists(DATA_PATH):
        return []

    with open(DATA_PATH, "r") as f:
        payload = json.load(f)

    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict) and isinstance(payload.get("trades"), list):
        return payload["trades"]
    raise ValueError("Existing trade archive has an unexpected format")


def get_trade_amount_usd(trade):
    if trade.get("amountUSD") is not None:
        return float(trade.get("amountUSD") or 0)

    size = float(trade.get("size") or 0)
    price = float(trade.get("price") or 0)
    return abs(size * price)


def get_trade_id(trade):
    parts = [
        trade.get("transaction_hash"),
        trade.get("token_id"),
        str(trade.get("timestamp", "")),
        trade.get("side"),
    ]
    return ":".join(str(part) for part in parts if part) or str(trade.get("id"))


def normalize_trade(trade):
    return {
        "id": get_trade_id(trade),
        "timestamp": int(trade.get("timestamp") or 0),
        "user": {"id": trade.get("proxy_wallet") or "0x00"},
        "market": {"question": trade.get("title") or "Unknown Market"},
        "outcomeIndex": trade.get("outcome_index"),
        "outcome": trade.get("outcome"),
        "amountUSD": f"{get_trade_amount_usd(trade):.2f}",
        "size": trade.get("size"),
        "price": trade.get("price"),
        "type": trade.get("side"),
        "slug": trade.get("slug"),
        "eventSlug": trade.get("event_slug"),
        "transactionHash": trade.get("transaction_hash"),
    }


def fetch_trades(start_time):
    """Fetch newest qualifying trades up to the archive cap."""
    filters = {
        "limit": min(MAX_TRADES, 1000),
        "taker_only": "true",
        "filter_type": "CASH",
        "filter_amount": MIN_TRADE_USD,
    }
    trades = {}
    cursor = None
    seen_cursors = set()
    while len(trades) < MAX_TRADES:
        params = {**filters, **({"cursor": cursor} if cursor else {})}
        response = requests.get(DATA_API_URL, params=params, timeout=30)
        response.raise_for_status()
        payload = response.json()
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("data"), list)
            or not isinstance(payload.get("pagination"), dict)
            or "next_cursor" not in payload["pagination"]
        ):
            raise ValueError("Unexpected Polymarket Data API v2 response")

        # The global endpoint ignores time filters and is ordered newest first.
        # Stop as soon as the requested window (or the archive cap) is reached.
        for row in payload["data"]:
            timestamp = int(row["timestamp"])
            if timestamp < start_time:
                return list(trades.values())
            if get_trade_amount_usd(row) < MIN_TRADE_USD:
                continue
            trade = normalize_trade(row)
            trades.setdefault(trade["id"], trade)
            if len(trades) >= MAX_TRADES:
                return list(trades.values())

        cursor = payload["pagination"]["next_cursor"]
        if cursor is None:
            return list(trades.values())
        if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
            raise ValueError("Invalid or repeated Polymarket pagination cursor")
        seen_cursors.add(cursor)
    return list(trades.values())


def prune_archive(trades):
    cutoff = int((utc_now() - timedelta(days=ARCHIVE_DAYS)).timestamp())
    recent_trades = [trade for trade in trades if int(trade.get("timestamp", 0)) >= cutoff]
    recent_trades.sort(key=lambda trade: int(trade.get("timestamp", 0)), reverse=True)
    return recent_trades[:MAX_TRADES]


def atomic_write_json(path, payload):
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w") as f:
        json.dump(payload, f, indent=2)
        f.write("\n")
    os.replace(tmp_path, path)


def write_database(trades, status, lookback_hours, fetched_count=0):
    checked_at = utc_now().isoformat().replace("+00:00", "Z")
    payload = {
        "meta": {
            "status": status,
            "last_checked_at": checked_at,
            "lookback_hours": lookback_hours,
            "archive_days": ARCHIVE_DAYS,
            "min_trade_usd": MIN_TRADE_USD,
            "fetched_count": fetched_count,
            "stored_count": len(trades),
            "source": "Polymarket Data API /v2/trades",
        },
        "trades": trades,
    }

    os.makedirs(os.path.dirname(DATA_PATH), exist_ok=True)
    atomic_write_json(DATA_PATH, payload)

    print(f"Database wrote {len(trades)} trades. Status: {status}. Checked: {checked_at}")


def update_database(lookback_hours=LOOKBACK_HOURS):
    existing_trades = load_existing_trades()
    start_time = int((utc_now() - timedelta(hours=lookback_hours)).timestamp())
    # Complete the fetch before touching the archive. A failed request (even
    # after successful pages) must fail the job and leave the archive untouched.
    new_trades = fetch_trades(start_time)

    trade_map = {trade["id"]: trade for trade in existing_trades if trade.get("id")}
    for trade in new_trades:
        trade_map[trade["id"]] = trade

    all_trades = prune_archive(list(trade_map.values()))
    status = "ok" if new_trades else "ok_no_new_trades"
    write_database(all_trades, status=status, lookback_hours=lookback_hours, fetched_count=len(new_trades))


if __name__ == "__main__":
    update_database()
