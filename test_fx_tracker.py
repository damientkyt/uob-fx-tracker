#!/usr/bin/env python3
"""Unit tests for fx_tracker.py."""

from __future__ import annotations

import csv
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import fx_tracker as tracker

SAMPLE_CODE_HTML = """
<!doctype html>
<html>
<body>
  <p>Rates as at 21 December 2026 04:57:51 PM</p>
  <table>
    <thead>
      <tr>
        <th rowspan="2">Code</th>
        <th rowspan="2">Foreign Currency</th>
        <th rowspan="2">Unit</th>
        <th rowspan="2">Selling TT/OD</th>
        <th colspan="2">Buying</th>
      </tr>
      <tr><th>TT</th><th>OD</th></tr>
    </thead>
    <tbody>
      <tr><td>USD</td><td>US DOLLAR</td><td>1</td><td>1.3147</td><td>1.2907</td><td>1.2872</td></tr>
      <tr><td>EUR</td><td>EURO</td><td>1</td><td>1.4105</td><td>1.3725</td><td>1.3695</td></tr>
      <tr><td>JPY</td><td>JAPANESE YEN</td><td>100</td><td>0.8237</td><td>0.7897</td><td>0.7877</td></tr>
    </tbody>
  </table>
</body>
</html>
"""

SAMPLE_NAME_HTML = """
<html><body>
  <span>Effective Date: <b>26 December 2026</b></span>
  <table>
    <tr><th>Currency</th><th>Unit</th><th>SellingTT/OD</th><th>BuyingTT</th><th>BuyingOD</th></tr>
    <tr><td>US Dollar</td><td>1</td><td>1.3277</td><td>1.2847</td><td>1.2792</td></tr>
    <tr><td>Euro</td><td>1</td><td>1.4368</td><td>1.3735</td><td>1.3680</td></tr>
    <tr><td>Japanese Yen</td><td>100</td><td>0.8293</td><td>0.7926</td><td>0.7886</td></tr>
  </table>
</body></html>
"""

EMPTY_HTML = "<html><body><h1>Maintenance</h1></body></html>"


class TestFxTracker(unittest.TestCase):
    def test_parse_code_html_table_and_timestamp(self) -> None:
        result = tracker.parse_code_html_table(
            SAMPLE_CODE_HTML,
            source_url="https://example.com/rates",
            source_bank="BankA",
        )
        self.assertEqual(result.source_bank, "BankA")
        self.assertEqual(result.page_timestamp, "Rates as at 21 December 2026 04:57:51 PM")
        self.assertEqual(len(result.rates), 3)
        self.assertEqual(result.rates[0].code, "USD")
        self.assertAlmostEqual(result.rates[0].selling_tt_od, 1.3147)

    def test_parse_name_html_table_and_timestamp(self) -> None:
        code_map = {"us dollar": "USD", "euro": "EUR", "japanese yen": "JPY"}
        result = tracker.parse_name_html_table(
            SAMPLE_NAME_HTML,
            source_url="https://example.com/rates-b",
            source_bank="BankB",
            currency_code_map=code_map,
        )
        self.assertEqual(result.source_bank, "BankB")
        self.assertEqual(result.page_timestamp, "Effective Date: 26 December 2026")
        self.assertEqual(len(result.rates), 3)
        self.assertEqual(result.rates[0].code, "USD")
        self.assertEqual(result.rates[2].code, "JPY")
        self.assertEqual(result.rates[2].unit, 100)
        date_s, time_s, tz_s = tracker.split_page_timestamp(result.page_timestamp)
        self.assertEqual(date_s, "2026-12-26")
        self.assertEqual(time_s, "")
        self.assertEqual(tz_s, "Asia/Singapore")

    def test_parse_json_fx_payload_handles_zero_rates(self) -> None:
        payload = json.dumps(
            {
                "currentDate": "21 December 2026 04:57:51 PM",
                "types": [
                    {
                        "code": "USD",
                        "currency": "US DOLLAR",
                        "unit": "1",
                        "bankSell": "1.3147",
                        "bankBuy": "1.2907",
                        "bankBuyOD": "1.2872",
                    },
                    {
                        "code": "AED",
                        "currency": "UAE DIRHAM",
                        "unit": "100",
                        "bankSell": "35.9900",
                        "bankBuy": "0.0000",
                        "bankBuyOD": "0.0000",
                    },
                ],
            }
        )
        result = tracker.parse_json_fx_payload(payload, source_url="https://example.com", source_bank="BankA")
        self.assertEqual(result.page_timestamp, "Rates as at 21 December 2026 04:57:51 PM")
        self.assertEqual(len(result.rates), 2)
        self.assertIsNone(result.rates[1].buying_tt)
        self.assertIsNone(result.rates[1].buying_od)

    def test_validate_result_flags_missing_currency_or_low_count(self) -> None:
        result = tracker.parse_code_html_table(SAMPLE_CODE_HTML, source_url="https://example.com", source_bank="BankA")
        tracker.validate_result(result, min_expected_currencies=3, required_currencies=["USD", "EUR", "JPY"])
        with self.assertRaises(tracker.ExtractionError):
            tracker.validate_result(result, min_expected_currencies=20, required_currencies=["USD"])
        with self.assertRaises(tracker.ExtractionError):
            tracker.validate_result(result, min_expected_currencies=1, required_currencies=["GBP"])

    def test_parse_missing_table_raises(self) -> None:
        with self.assertRaises(tracker.ExtractionError):
            tracker.parse_code_html_table(EMPTY_HTML, source_url="https://example.com", source_bank="BankA")

    def test_persist_and_deduplicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            csv_path = root / "fx_rates.csv"
            json_path = root / "fx_rates.json"
            result = tracker.parse_code_html_table(
                SAMPLE_CODE_HTML,
                source_url="https://example.com/rates",
                source_bank="BankA",
            )

            written1, count1 = tracker.persist_result(result, csv_path, json_path, deduplicate_by_page_timestamp=True)
            self.assertTrue(written1)
            self.assertEqual(count1, 3)

            written2, _ = tracker.persist_result(result, csv_path, json_path, deduplicate_by_page_timestamp=True)
            self.assertFalse(written2)

            with csv_path.open("r", encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[2]["source_bank"], "BankA")
            self.assertEqual(rows[2]["source_url"], "https://example.com/rates")
            self.assertEqual(rows[2]["page_date"], "2026-12-21")
            self.assertEqual(rows[2]["page_time"], "16:57:51")
            self.assertEqual(rows[2]["page_timezone"], "Asia/Singapore")
            self.assertEqual(rows[2]["fetched_timezone"], "Asia/Singapore")

            data = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(len(data), 1)
            self.assertEqual(data[0]["source_bank"], "BankA")
            self.assertEqual(data[0]["source_url"], "https://example.com/rates")

    def test_failure_preserves_history_and_sends_alert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = {
                "source_name": "BankA",
                "source_url": "https://example.com/rates",
                "parser": "code_html_table",
                "csv_file": "data/fx_rates.csv",
                "json_file": "data/fx_rates.json",
                "status_file": "data/status.json",
                "errors_file": "data/errors.jsonl",
                "log_file": "logs/fx_tracker.log",
                "alert_log_file": "logs/alerts.log",
                "failed_pages_dir": "logs/failed_pages",
                "min_expected_currencies": 3,
                "required_currencies": ["USD", "EUR", "JPY"],
                "alerts": {"windows_toast_enabled": False, "webhook_enabled": False, "email_enabled": False},
            }
            cfg_path = root / "config.json"
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

            good_html = root / "good.html"
            good_html.write_text(SAMPLE_CODE_HTML, encoding="utf-8")
            bad_html = root / "bad.html"
            bad_html.write_text(EMPTY_HTML, encoding="utf-8")

            self.assertEqual(
                tracker.run_once(cfg_path, input_html=good_html, now_sgt=datetime(2026, 12, 21, 12, 0, tzinfo=tracker.SGT)),
                0,
            )
            self.assertEqual(
                tracker.run_once(cfg_path, input_html=bad_html, now_sgt=datetime(2026, 12, 21, 12, 0, tzinfo=tracker.SGT)),
                1,
            )

            stored = json.loads((root / "data/fx_rates.json").read_text(encoding="utf-8"))
            self.assertEqual(len(stored), 1)
            status = json.loads((root / "data/status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["status"], "failed")
            self.assertEqual(status["consecutive_failures"], 1)
            self.assertEqual(status["source_bank"], "BankA")
            self.assertIsNotNone(status["last_success_at"])
            alert_text = (root / "logs/alerts.log").read_text(encoding="utf-8")
            self.assertIn("[ALERT] FX Rate Extraction Failed (BankA)", alert_text)

    def test_validate_freshness_weekday_vs_weekend(self) -> None:
        result = tracker.parse_code_html_table(SAMPLE_CODE_HTML, source_url="https://example.com", source_bank="BankA")
        tracker.validate_freshness(result, now_sgt=datetime(2026, 12, 21, 12, 0, tzinfo=tracker.SGT))
        with self.assertRaises(tracker.ExtractionError):
            tracker.validate_freshness(result, now_sgt=datetime(2026, 12, 22, 12, 0, tzinfo=tracker.SGT))
        tracker.validate_freshness(result, now_sgt=datetime(2026, 12, 26, 12, 0, tzinfo=tracker.SGT))
        tracker.validate_freshness(
            result,
            now_sgt=datetime(2026, 12, 22, 12, 0, tzinfo=tracker.SGT),
            require_current_day_on_weekdays=False,
        )

    def test_fetch_retries_then_succeeds(self) -> None:
        class _FakeResp:
            status = 200
            headers = mock.Mock(get_content_charset=lambda: "utf-8")

            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self) -> bytes:
                return b"<html>ok</html>"

        calls = {"n": 0}

        def fake_open(*args: object, **kwargs: object) -> _FakeResp:
            calls["n"] += 1
            if calls["n"] < 2:
                raise OSError("temporary network hiccup")
            return _FakeResp()

        with mock.patch("time.sleep", return_value=None):
            body = tracker.fetch_with_retries(
                "https://example.com",
                max_retries=3,
                retry_backoff_seconds=0.1,
                opener=fake_open,
            )
        self.assertEqual(body, "<html>ok</html>")
        self.assertEqual(calls["n"], 2)


if __name__ == "__main__":
    unittest.main()
