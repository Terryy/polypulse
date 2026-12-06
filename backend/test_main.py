import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import main


NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)
TS = int(NOW.timestamp())


def row(timestamp, tx="0x123", size=400):
    return {
        "transaction_hash": tx,
        "token_id": "12345",
        "timestamp": timestamp,
        "side": "BUY",
        "proxy_wallet": "0x456",
        "title": "Question?",
        "slug": "question",
        "event_slug": "event",
        "outcome": "Yes",
        "outcome_index": 0,
        "size": size,
        "price": 0.5,
    }


def page(rows, cursor):
    response = Mock()
    response.json.return_value = {"data": rows, "pagination": {"next_cursor": cursor}}
    return response


class ScannerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "whales.json"
        for replacement in (
            patch.object(main, "DATA_PATH", str(self.path)),
            patch.object(main, "utc_now", return_value=NOW),
            patch.object(main, "MIN_TRADE_USD", 100),
            patch.object(main, "MAX_TRADES", 10000),
            patch.object(main, "ARCHIVE_DAYS", 365),
        ):
            replacement.start()
            self.addCleanup(replacement.stop)

    @patch("main.requests.get")
    def test_pages_map_v2_and_stop_at_cutoff(self, get):
        new = row(TS - 60)
        get.side_effect = [
            page([new, row(TS - 70, "small", size=2)], "second"),
            page([new, row(TS - 120, "next"), row(TS - 121, "old")], "unused"),
        ]
        trades = main.fetch_trades(TS - 120)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args.args[0], main.DATA_API_URL)
        self.assertEqual(get.call_args.kwargs["params"], {
            "limit": 1000, "taker_only": "true", "filter_type": "CASH",
            "filter_amount": 100, "cursor": "second",
        })
        self.assertEqual([trade["transactionHash"] for trade in trades], ["0x123", "next"])
        self.assertEqual(trades[0], {
            "id": f"0x123:12345:{TS-60}:BUY", "timestamp": TS-60,
            "user": {"id": "0x456"}, "market": {"question": "Question?"},
            "outcomeIndex": 0, "outcome": "Yes", "amountUSD": "200.00",
            "size": 400, "price": 0.5, "type": "BUY", "slug": "question",
            "eventSlug": "event", "transactionHash": "0x123",
        })

    @patch("main.requests.get")
    def test_merge_preserves_history_and_deduplicates(self, get):
        old = main.normalize_trade(row(TS - 45 * 86400, "archive"))
        overlap = row(TS - 120, "same")
        self.path.write_text(json.dumps({"trades": [old, main.normalize_trade(overlap)]}))
        get.return_value = page([row(TS - 60), overlap], None)
        main.update_database(lookback_hours=30 * 24)
        payload = json.loads(self.path.read_text())
        self.assertEqual([t["transactionHash"] for t in payload["trades"]], ["0x123", "same", "archive"])
        self.assertEqual(payload["meta"]["stored_count"], 3)
        self.assertEqual(payload["meta"]["lookback_hours"], 720)
        self.assertEqual(payload["meta"]["status"], "ok")

    @patch("main.requests.get")
    def test_failed_later_page_preserves_archive_bytes(self, get):
        before = json.dumps({"trades": [main.normalize_trade(row(TS - 90, "old"))]})
        self.path.write_text(before)
        failure = Mock()
        failure.raise_for_status.side_effect = requests.HTTPError("503")
        get.side_effect = [page([row(TS - 60)], "second"), failure]
        with self.assertRaises(requests.HTTPError):
            main.update_database()
        self.assertEqual(self.path.read_text(), before)

    @patch("main.requests.get")
    def test_empty_success_preserves_history(self, get):
        old = main.normalize_trade(row(TS - 100))
        self.path.write_text(json.dumps({"trades": [old]}))
        get.return_value = page([], None)
        main.update_database()
        payload = json.loads(self.path.read_text())
        self.assertEqual(payload["trades"], [old])
        self.assertEqual(payload["meta"]["status"], "ok_no_new_trades")

    @patch("main.requests.get")
    def test_repeated_cursor_fails(self, get):
        get.return_value = page([], "same")
        with self.assertRaisesRegex(ValueError, "repeated"):
            main.fetch_trades(TS - 100)
        self.assertEqual(get.call_count, 2)

    @patch("main.requests.get")
    def test_bad_existing_archive_is_not_replaced(self, get):
        self.path.write_text("broken")
        with self.assertRaises(json.JSONDecodeError):
            main.update_database()
        self.assertEqual(self.path.read_text(), "broken")
        get.assert_not_called()

    @patch("main.requests.get")
    def test_stops_at_archive_cap(self, get):
        get.return_value = page([row(TS, "first"), row(TS-1, "second")], "unused")
        with patch.object(main, "MAX_TRADES", 2):
            self.assertEqual(len(main.fetch_trades(TS - 100)), 2)
        get.assert_called_once()


if __name__ == "__main__":
    unittest.main()
