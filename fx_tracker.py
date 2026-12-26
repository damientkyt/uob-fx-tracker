#!/usr/bin/env python3
"""Daily Singapore Foreign Exchange Rate Extractor (source-agnostic).

Zero third-party dependencies (Python stdlib only).
Features:
- Source bank, URL, and parser strategy are configured in config.json.
- Every stored CSV/JSON record records source_bank and source_url.
- Separates date, time, and timezone for both fetch and page timestamps.
- Validates data integrity and (optionally) current-day freshness on weekdays.
- Atomically appends to CSV and JSON logs without corrupting historical data.
- Retries transient failures with exponential backoff.
- Saves failed response snapshots for debugging and updates data/status.json.
- Sends configurable alerts (alert log, Windows notification, webhook, SMTP email).
"""

from __future__ import annotations

import argparse
import csv
import html as html_lib
import io
import json
import logging
import os
import re
import smtplib
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable

# Singapore does not observe daylight saving time (permanently UTC+8).
SGT = timezone(timedelta(hours=8), name="Asia/Singapore")

CSV_COLUMNS = [
    "fetched_date",
    "fetched_time",
    "fetched_timezone",
    "page_date",
    "page_time",
    "page_timezone",
    "page_timestamp",
    "source_bank",
    "source_url",
    "code",
    "foreign_currency",
    "unit",
    "selling_tt_od",
    "buying_tt",
    "buying_od",
]

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-SG,en;q=0.9",
}


class ExtractionError(RuntimeError):
    """Raised when fetching, parsing, or validating FX rates fails."""


@dataclass(frozen=True)
class FxRate:
    code: str
    foreign_currency: str
    unit: int
    selling_tt_od: float | None
    buying_tt: float | None
    buying_od: float | None


@dataclass(frozen=True)
class ExtractionResult:
    fetched_at: str
    page_timestamp: str | None
    source_bank: str
    source_url: str
    rates: list[FxRate]


class _TableParser(HTMLParser):
    """Minimal stdlib HTML parser that extracts tables as lists of rows of cell text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._in_table = 0
        self._current_table: list[list[str]] | None = None
        self._current_row: list[str] | None = None
        self._current_cell: list[str] | None = None
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in ("script", "style", "noscript"):
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if tag == "table":
            self._in_table += 1
            if self._in_table == 1:
                self._current_table = []
        elif tag == "tr" and self._in_table == 1 and self._current_table is not None:
            self._current_row = []
        elif tag in ("td", "th") and self._in_table == 1 and self._current_row is not None:
            self._current_cell = []
        elif tag == "br" and self._current_cell is not None:
            self._current_cell.append(" ")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("script", "style", "noscript"):
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if tag in ("td", "th") and self._current_cell is not None and self._current_row is not None:
            text = _normalize_ws("".join(self._current_cell))
            self._current_row.append(text)
            self._current_cell = None
        elif tag == "tr" and self._current_row is not None and self._current_table is not None:
            if any(cell for cell in self._current_row):
                self._current_table.append(self._current_row)
            self._current_row = None
        elif tag == "table" and self._in_table > 0:
            self._in_table -= 1
            if self._in_table == 0 and self._current_table is not None:
                if self._current_table:
                    self.tables.append(self._current_table)
                self._current_table = None

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._current_cell is not None:
            self._current_cell.append(data)


def _normalize_ws(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _strip_tags_for_text(raw_html: str) -> str:
    cleaned = re.sub(r"<(script|style|noscript)\b[^>]*>.*?</\1>", " ", raw_html, flags=re.I | re.S)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    return _normalize_ws(html_lib.unescape(cleaned))


def _parse_optional_float(value: Any) -> float | None:
    if value is None:
        return None
    cleaned = str(value).replace(",", "").strip()
    if not cleaned or cleaned in {"-", "--", "N/A", "NA", "n/a"}:
        return None
    try:
        num = float(cleaned)
    except ValueError as exc:
        raise ExtractionError(f"Expected numeric FX rate, got {value!r}") from exc
    if num == 0:
        return None
    if num < 0:
        raise ExtractionError(f"FX rate must be positive, got {num}")
    return num


def extract_page_timestamp(raw_html: str) -> str | None:
    text = _strip_tags_for_text(raw_html)
    patterns = [
        r"(Effective\s+Date\s*:\s*\d{1,2}\s+[A-Za-z]+\s+\d{4}(?:\s+\d{1,2}:\d{2}(?::\d{2})?\s*(?:AM|PM)?)?)",
        r"(Rates\s+as\s+at\s+\d{1,2}\s+[A-Za-z]+\s+\d{4}(?:\s+\d{1,2}:\d{2}(?::\d{2})?\s*(?:AM|PM)?)?)",
        r"(As\s+at\s+\d{1,2}\s+[A-Za-z]+\s+\d{4}(?:\s+\d{1,2}:\d{2}(?::\d{2})?\s*(?:AM|PM)?)?)",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.I)
        if match:
            return _normalize_ws(match.group(1))
    return None


def parse_json_fx_payload(raw_json: str, source_url: str, source_bank: str) -> ExtractionResult:
    """Parse a structured JSON FX payload containing 'types' and 'currentDate'."""
    if not raw_json or not raw_json.strip():
        raise ExtractionError("Received empty JSON response from FX API.")
    try:
        payload = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ExtractionError(f"Invalid JSON from FX API: {exc}") from exc

    if not isinstance(payload, dict) or not isinstance(payload.get("types"), list):
        raise ExtractionError("Unexpected JSON structure: missing 'types' list.")

    rates: list[FxRate] = []
    for item in payload["types"]:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code", "")).strip().upper()
        if not re.fullmatch(r"[A-Z]{3}", code):
            continue
        currency_name = _normalize_ws(str(item.get("currency", "")))
        unit_raw = str(item.get("unit", "")).replace(",", "").strip()
        if not unit_raw.isdigit():
            raise ExtractionError(f"Invalid unit for {code}: {item.get('unit')!r}")
        unit = int(unit_raw)
        selling = _parse_optional_float(item.get("bankSell"))
        buying_tt = _parse_optional_float(item.get("bankBuy"))
        buying_od = _parse_optional_float(item.get("bankBuyOD"))
        if selling is None and buying_tt is None and buying_od is None:
            continue
        rates.append(
            FxRate(
                code=code,
                foreign_currency=currency_name,
                unit=unit,
                selling_tt_od=selling,
                buying_tt=buying_tt,
                buying_od=buying_od,
            )
        )

    if not rates:
        raise ExtractionError("No valid FX rates found in JSON payload.")

    fetched_at = datetime.now(SGT).isoformat(timespec="seconds")
    raw_date = str(payload.get("currentDate", "")).strip()
    page_timestamp = f"Rates as at {raw_date}" if raw_date else None
    return ExtractionResult(
        fetched_at=fetched_at,
        page_timestamp=page_timestamp,
        source_bank=source_bank,
        source_url=source_url,
        rates=rates,
    )


def parse_code_html_table(raw_html: str, source_url: str, source_bank: str) -> ExtractionResult:
    """Parse an HTML FX table whose columns are Code | Currency | Unit | Selling | Buying TT | Buying OD."""
    if not raw_html or not raw_html.strip():
        raise ExtractionError("Received empty HTML response from FX page.")

    parser = _TableParser()
    parser.feed(raw_html)
    parser.close()

    candidate_rates: list[FxRate] = []
    for table in parser.tables:
        header_blob = " ".join(" ".join(row).lower() for row in table[:2])
        if "selling" not in header_blob or "buying" not in header_blob:
            continue

        parsed_rows: list[FxRate] = []
        for row in table:
            if len(row) < 6:
                continue
            code = row[0].strip().upper()
            if not re.fullmatch(r"[A-Z]{3}", code):
                continue
            currency_name = _normalize_ws(row[1])
            unit_raw = row[2].replace(",", "").strip()
            if not unit_raw.isdigit():
                continue
            unit = int(unit_raw)
            selling = _parse_optional_float(row[3])
            buying_tt = _parse_optional_float(row[4])
            buying_od = _parse_optional_float(row[5])
            if selling is None and buying_tt is None and buying_od is None:
                continue
            parsed_rows.append(
                FxRate(
                    code=code,
                    foreign_currency=currency_name,
                    unit=unit,
                    selling_tt_od=selling,
                    buying_tt=buying_tt,
                    buying_od=buying_od,
                )
            )
        if len(parsed_rows) > len(candidate_rates):
            candidate_rates = parsed_rows

    if not candidate_rates:
        raise ExtractionError(
            "Could not locate or parse a valid FX rates table (expected Code/Selling/Buying columns)."
        )

    fetched_at = datetime.now(SGT).isoformat(timespec="seconds")
    page_timestamp = extract_page_timestamp(raw_html)
    return ExtractionResult(
        fetched_at=fetched_at,
        page_timestamp=page_timestamp,
        source_bank=source_bank,
        source_url=source_url,
        rates=candidate_rates,
    )


def parse_name_html_table(
    raw_html: str,
    source_url: str,
    source_bank: str,
    currency_code_map: dict[str, str] | None = None,
) -> ExtractionResult:
    """Parse an HTML FX table whose columns are Currency | Unit | Selling | Buying TT | Buying OD."""
    if not raw_html or not raw_html.strip():
        raise ExtractionError("Received empty HTML response from FX page.")

    code_map = {k.lower(): v.upper() for k, v in (currency_code_map or {}).items()}
    parser = _TableParser()
    parser.feed(raw_html)
    parser.close()

    candidate_rates: list[FxRate] = []
    for table in parser.tables:
        header_blob = " ".join(" ".join(row).lower() for row in table[:2])
        if "selling" not in header_blob or "buying" not in header_blob or "currency" not in header_blob:
            continue

        parsed_rows: list[FxRate] = []
        for row in table:
            if len(row) < 5:
                continue
            currency_name = _normalize_ws(row[0])
            lower_name = currency_name.lower()
            if lower_name == "currency":
                continue
            unit_raw = row[1].replace(",", "").strip()
            if not unit_raw.isdigit():
                continue
            unit = int(unit_raw)
            selling = _parse_optional_float(row[2])
            buying_tt = _parse_optional_float(row[3])
            buying_od = _parse_optional_float(row[4])
            if selling is None and buying_tt is None and buying_od is None:
                continue
            code = code_map.get(lower_name, re.sub(r"[^A-Z0-9]", "", currency_name.upper())[:6])
            parsed_rows.append(
                FxRate(
                    code=code,
                    foreign_currency=currency_name.upper(),
                    unit=unit,
                    selling_tt_od=selling,
                    buying_tt=buying_tt,
                    buying_od=buying_od,
                )
            )
        if len(parsed_rows) > len(candidate_rates):
            candidate_rates = parsed_rows

    if not candidate_rates:
        raise ExtractionError(
            "Could not locate or parse a valid FX rates table (expected Currency/Unit/Selling/Buying columns)."
        )

    fetched_at = datetime.now(SGT).isoformat(timespec="seconds")
    page_timestamp = extract_page_timestamp(raw_html)
    return ExtractionResult(
        fetched_at=fetched_at,
        page_timestamp=page_timestamp,
        source_bank=source_bank,
        source_url=source_url,
        rates=candidate_rates,
    )


def parse_page_timestamp_date(page_timestamp: str | None) -> date | None:
    """Extract calendar date from strings like 'Effective Date: 26 December 2026' or 'Rates as at ...'."""
    if not page_timestamp:
        return None
    match = re.search(r"(\d{1,2}\s+[A-Za-z]+\s+\d{4})", page_timestamp)
    if not match:
        return None
    raw_date = _normalize_ws(match.group(1))
    for fmt in ("%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(raw_date, fmt).date()
        except ValueError:
            continue
    return None


def split_page_timestamp(page_timestamp: str | None) -> tuple[str, str, str]:
    """Split a page timestamp string into (date, time, timezone)."""
    if not page_timestamp:
        return "", "", ""
    page_dt = parse_page_timestamp_date(page_timestamp)
    date_str = page_dt.isoformat() if page_dt else ""

    time_str = ""
    time_match = re.search(r"(\d{1,2}:\d{2}(?::\d{2})?\s*(?:AM|PM)?)", page_timestamp, flags=re.I)
    if time_match:
        raw_time = _normalize_ws(time_match.group(1)).upper()
        for fmt in ("%I:%M:%S %p", "%I:%M %p", "%H:%M:%S", "%H:%M"):
            try:
                time_str = datetime.strptime(raw_time, fmt).strftime("%H:%M:%S")
                break
            except ValueError:
                continue

    return date_str, time_str, "Asia/Singapore" if (date_str or time_str) else ""


def split_fetched_timestamp(fetched_at: str) -> tuple[str, str, str]:
    """Split an ISO-8601 fetched_at string into (date, time, timezone)."""
    try:
        dt = datetime.fromisoformat(fetched_at).astimezone(SGT)
        return dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M:%S"), "Asia/Singapore"
    except ValueError:
        return "", "", ""


def validate_freshness(
    result: ExtractionResult,
    now_sgt: datetime | None = None,
    require_current_day_on_weekdays: bool = True,
) -> None:
    """Raise ExtractionError on weekdays (Mon-Fri) if the page timestamp is not today (SGT)."""
    if not require_current_day_on_weekdays:
        return
    current = now_sgt.astimezone(SGT) if now_sgt else datetime.now(SGT)
    if current.weekday() >= 5:
        return
    page_date = parse_page_timestamp_date(result.page_timestamp)
    if page_date is None:
        raise ExtractionError(
            f"Stale/unparseable rate timestamp: got {result.page_timestamp!r}, "
            f"expected date {current.date().isoformat()} (Asia/Singapore)."
        )
    if page_date != current.date():
        raise ExtractionError(
            f"Stale rates detected: {result.source_bank} timestamp is '{result.page_timestamp}' "
            f"({page_date.isoformat()}), expected today {current.date().isoformat()} (Asia/Singapore)."
        )


def validate_result(
    result: ExtractionResult,
    min_expected_currencies: int = 10,
    required_currencies: list[str] | None = None,
) -> None:
    if len(result.rates) < min_expected_currencies:
        raise ExtractionError(
            f"Too few currencies extracted: got {len(result.rates)}, "
            f"expected at least {min_expected_currencies}."
        )
    codes = {r.code for r in result.rates}
    for required in required_currencies or ["USD", "EUR", "JPY"]:
        if required.upper() not in codes:
            raise ExtractionError(
                f"Required currency {required.upper()!r} missing from extracted table."
            )
    if len(codes) != len(result.rates):
        raise ExtractionError("Duplicate currency codes detected in extracted table.")


def fetch_with_retries(
    url: str,
    timeout_seconds: int = 20,
    max_retries: int = 3,
    retry_backoff_seconds: float = 5.0,
    logger: logging.Logger | None = None,
    opener: Callable[..., Any] | None = None,
) -> str:
    """Fetch URL content with exponential backoff retries on transient failures."""
    open_fn = opener or urllib.request.urlopen
    last_error: Exception | None = None

    for attempt in range(1, max_retries + 1):
        req = urllib.request.Request(url, headers=DEFAULT_HEADERS)
        try:
            with open_fn(req, timeout=timeout_seconds) as resp:
                status = getattr(resp, "status", 200)
                if status >= 400:
                    raise ExtractionError(f"HTTP {status} returned by {url}")
                charset = resp.headers.get_content_charset() or "utf-8"
                return resp.read().decode(charset, errors="replace")
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError, ExtractionError) as exc:
            last_error = exc
            if logger:
                logger.warning(
                    "Fetch attempt %d/%d failed for %s: %s",
                    attempt,
                    max_retries,
                    url,
                    exc,
                )
            if attempt < max_retries:
                time.sleep(retry_backoff_seconds * (2 ** (attempt - 1)))

    raise ExtractionError(
        f"Failed to fetch {url} after {max_retries} attempts. Last error: {last_error}"
    )


def _atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as tmp_file:
            tmp_file.write(content)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _load_json_list(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    data = json.loads(raw)
    if not isinstance(data, list):
        raise ExtractionError(f"Expected JSON array in {path}, found {type(data).__name__}")
    return data


def _load_json_object(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}


def persist_result(
    result: ExtractionResult,
    csv_path: Path,
    json_path: Path,
    deduplicate_by_page_timestamp: bool = True,
) -> tuple[bool, int]:
    """Atomically store the extracted rates in JSON and CSV with source bank & URL."""
    existing_json = _load_json_list(json_path)
    if (
        deduplicate_by_page_timestamp
        and result.page_timestamp
        and existing_json
        and existing_json[-1].get("page_timestamp") == result.page_timestamp
        and existing_json[-1].get("source_bank") == result.source_bank
    ):
        return False, len(result.rates)

    fetched_date, fetched_time, fetched_tz = split_fetched_timestamp(result.fetched_at)
    page_date, page_time, page_tz = split_page_timestamp(result.page_timestamp)

    record = {
        "fetched_at": result.fetched_at,
        "fetched_date": fetched_date,
        "fetched_time": fetched_time,
        "fetched_timezone": fetched_tz,
        "page_date": page_date,
        "page_time": page_time,
        "page_timezone": page_tz,
        "page_timestamp": result.page_timestamp,
        "source_bank": result.source_bank,
        "source_url": result.source_url,
        "currency_count": len(result.rates),
        "rates": [asdict(rate) for rate in result.rates],
    }
    existing_json.append(record)
    _atomic_write_text(json_path, json.dumps(existing_json, indent=2) + "\n")

    csv_path.parent.mkdir(parents=True, exist_ok=True)
    existing_csv = csv_path.read_text(encoding="utf-8") if csv_path.exists() else ""

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_COLUMNS, lineterminator="\n")
    if not existing_csv.strip():
        writer.writeheader()
    else:
        buf.write(existing_csv)
        if not existing_csv.endswith("\n"):
            buf.write("\n")

    for rate in result.rates:
        writer.writerow(
            {
                "fetched_date": fetched_date,
                "fetched_time": fetched_time,
                "fetched_timezone": fetched_tz,
                "page_date": page_date,
                "page_time": page_time,
                "page_timezone": page_tz,
                "page_timestamp": result.page_timestamp or "",
                "source_bank": result.source_bank,
                "source_url": result.source_url,
                "code": rate.code,
                "foreign_currency": rate.foreign_currency,
                "unit": rate.unit,
                "selling_tt_od": "" if rate.selling_tt_od is None else f"{rate.selling_tt_od:.4f}",
                "buying_tt": "" if rate.buying_tt is None else f"{rate.buying_tt:.4f}",
                "buying_od": "" if rate.buying_od is None else f"{rate.buying_od:.4f}",
            }
        )
    _atomic_write_text(csv_path, buf.getvalue())
    return True, len(result.rates)


def record_status(
    status_path: Path,
    errors_path: Path,
    ok: bool,
    message: str,
    page_timestamp: str | None = None,
    currency_count: int = 0,
    source_bank: str = "",
    source_url: str = "",
) -> dict[str, Any]:
    now_iso = datetime.now(SGT).isoformat(timespec="seconds")
    prev = _load_json_object(status_path)
    consecutive_failures = 0 if ok else int(prev.get("consecutive_failures", 0)) + 1

    status_doc = {
        "last_run_at": now_iso,
        "status": "ok" if ok else "failed",
        "message": message,
        "source_bank": source_bank,
        "source_url": source_url,
        "consecutive_failures": consecutive_failures,
        "last_success_at": now_iso if ok else prev.get("last_success_at"),
        "last_page_timestamp": page_timestamp if ok else prev.get("last_page_timestamp"),
        "last_currency_count": currency_count if ok else prev.get("last_currency_count", 0),
    }
    _atomic_write_text(status_path, json.dumps(status_doc, indent=2) + "\n")

    if not ok:
        errors_path.parent.mkdir(parents=True, exist_ok=True)
        err_entry = {
            "timestamp": now_iso,
            "source_bank": source_bank,
            "source_url": source_url,
            "consecutive_failures": consecutive_failures,
            "error": message,
        }
        with errors_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(err_entry) + "\n")

    return status_doc


def save_failed_snapshot(raw_payload: str | None, failed_pages_dir: Path) -> Path | None:
    if not raw_payload:
        return None
    failed_pages_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(SGT).strftime("%Y%m%d_%H%M%S")
    out_path = failed_pages_dir / f"fx_failed_{stamp}.html"
    out_path.write_text(raw_payload, encoding="utf-8", errors="replace")
    return out_path


def send_alerts(
    subject: str,
    body: str,
    alert_cfg: dict[str, Any],
    alert_log_path: Path,
    logger: logging.Logger | None = None,
) -> list[str]:
    """Dispatch failure alert across all enabled channels."""
    sent: list[str] = []
    now_iso = datetime.now(SGT).isoformat(timespec="seconds")

    alert_log_path.parent.mkdir(parents=True, exist_ok=True)
    with alert_log_path.open("a", encoding="utf-8") as fh:
        fh.write(f"[{now_iso}] {subject} | {body}\n")
    sent.append("alert_log")

    if alert_cfg.get("windows_toast_enabled", False) and sys.platform == "win32":
        try:
            ps_subject = subject.replace("'", "''")
            ps_body = body.replace("'", "''")[:240]
            ps_script = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$n = New-Object System.Windows.Forms.NotifyIcon; "
                "$n.Icon = [System.Drawing.SystemIcons]::Warning; "
                "$n.BalloonTipTitle = '" + ps_subject + "'; "
                "$n.BalloonTipText = '" + ps_body + "'; "
                "$n.Visible = $true; "
                "$n.ShowBalloonTip(10000); "
                "Start-Sleep -Seconds 3; "
                "$n.Dispose()"
            )
            subprocess.Popen(
                ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            sent.append("windows_toast")
        except Exception as exc:
            if logger:
                logger.warning("Windows notification failed: %s", exc)

    if alert_cfg.get("webhook_enabled", False):
        webhook_url = os.environ.get(alert_cfg.get("webhook_url_env", "ALERT_WEBHOOK_URL"), "").strip()
        if webhook_url:
            payload = json.dumps({"text": f"*{subject}*\n{body}", "content": f"**{subject}**\n{body}"}).encode("utf-8")
            req = urllib.request.Request(
                webhook_url,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    if 200 <= getattr(resp, "status", 200) < 300:
                        sent.append("webhook")
            except Exception as exc:
                if logger:
                    logger.warning("Webhook alert failed: %s", exc)
        elif logger:
            logger.warning("Webhook alerts enabled but env var not set.")

    if alert_cfg.get("email_enabled", False):
        host = os.environ.get(alert_cfg.get("smtp_host_env", "SMTP_HOST"), "").strip()
        port = int(os.environ.get(alert_cfg.get("smtp_port_env", "SMTP_PORT"), "587"))
        user = os.environ.get(alert_cfg.get("smtp_user_env", "SMTP_USER"), "").strip()
        password = os.environ.get(alert_cfg.get("smtp_password_env", "SMTP_PASSWORD"), "")
        email_from = os.environ.get(alert_cfg.get("email_from_env", "ALERT_EMAIL_FROM"), user).strip()
        email_to = os.environ.get(alert_cfg.get("email_to_env", "ALERT_EMAIL_TO"), "").strip()

        if host and email_from and email_to:
            try:
                msg = EmailMessage()
                msg["Subject"] = subject
                msg["From"] = email_from
                msg["To"] = email_to
                msg.set_content(body)
                with smtplib.SMTP(host, port, timeout=15) as server:
                    server.starttls()
                    if user and password:
                        server.login(user, password)
                    server.send_message(msg)
                sent.append("email")
            except Exception as exc:
                if logger:
                    logger.warning("Email alert failed: %s", exc)
        elif logger:
            logger.warning("Email alerts enabled but SMTP env vars are incomplete.")

    return sent


def load_config(config_path: Path) -> dict[str, Any]:
    return json.loads(config_path.read_text(encoding="utf-8"))


def _close_logger_handlers(logger: logging.Logger) -> None:
    for handler in list(logger.handlers):
        handler.flush()
        handler.close()
        logger.removeHandler(handler)


def setup_logger(log_path: Path) -> logging.Logger:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("fx_tracker")
    logger.setLevel(logging.INFO)
    _close_logger_handlers(logger)
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)
    return logger


def run_once(
    config_path: Path,
    dry_run: bool = False,
    input_html: Path | None = None,
    input_json: Path | None = None,
    test_alert: bool = False,
    now_sgt: datetime | None = None,
) -> int:
    base_dir = config_path.resolve().parent
    cfg = load_config(config_path)

    def _p(key: str) -> Path:
        raw = Path(cfg[key])
        return raw if raw.is_absolute() else base_dir / raw

    logger = setup_logger(_p("log_file"))
    alert_cfg = cfg.get("alerts", {})
    source_url = cfg["source_url"]
    api_url = cfg.get("api_url", "").strip()
    source_bank = cfg.get("source_name", "Unknown Bank")
    parser_mode = cfg.get("parser", "name_html_table").strip().lower()
    currency_code_map = cfg.get("currency_code_map")

    try:
        if test_alert:
            channels = send_alerts(
                subject="FX Tracker — Test Alert",
                body=f"This is a test alert from FX Tracker (active source: {source_bank}).",
                alert_cfg=alert_cfg,
                alert_log_path=_p("alert_log_file"),
                logger=logger,
            )
            logger.info("Test alert dispatched via: %s", ", ".join(channels))
            return 0

        raw_payload: str | None = None
        try:
            if input_json is not None:
                logger.info("Reading local JSON snapshot: %s", input_json)
                raw_payload = input_json.read_text(encoding="utf-8", errors="replace")
                result = parse_json_fx_payload(raw_payload, source_url=source_url, source_bank=source_bank)
            elif input_html is not None:
                logger.info("Reading local HTML snapshot: %s", input_html)
                raw_payload = input_html.read_text(encoding="utf-8", errors="replace")
                if parser_mode == "code_html_table":
                    result = parse_code_html_table(raw_payload, source_url=source_url, source_bank=source_bank)
                else:
                    result = parse_name_html_table(
                        raw_payload,
                        source_url=source_url,
                        source_bank=source_bank,
                        currency_code_map=currency_code_map,
                    )
            elif parser_mode == "json_payload" or api_url:
                logger.info("Fetching %s rates from API %s", source_bank, api_url)
                raw_payload = fetch_with_retries(
                    url=api_url,
                    timeout_seconds=int(cfg.get("request_timeout_seconds", 20)),
                    max_retries=int(cfg.get("max_retries", 3)),
                    retry_backoff_seconds=float(cfg.get("retry_backoff_seconds", 5)),
                    logger=logger,
                )
                result = parse_json_fx_payload(raw_payload, source_url=source_url, source_bank=source_bank)
            else:
                logger.info("Fetching %s rates from %s", source_bank, source_url)
                raw_payload = fetch_with_retries(
                    url=source_url,
                    timeout_seconds=int(cfg.get("request_timeout_seconds", 20)),
                    max_retries=int(cfg.get("max_retries", 3)),
                    retry_backoff_seconds=float(cfg.get("retry_backoff_seconds", 5)),
                    logger=logger,
                )
                if parser_mode == "code_html_table":
                    result = parse_code_html_table(raw_payload, source_url=source_url, source_bank=source_bank)
                else:
                    result = parse_name_html_table(
                        raw_payload,
                        source_url=source_url,
                        source_bank=source_bank,
                        currency_code_map=currency_code_map,
                    )

            validate_result(
                result,
                min_expected_currencies=int(cfg.get("min_expected_currencies", 10)),
                required_currencies=cfg.get("required_currencies", ["USD", "EUR", "JPY"]),
            )
            validate_freshness(
                result,
                now_sgt=now_sgt,
                require_current_day_on_weekdays=bool(cfg.get("require_current_day_on_weekdays", True)),
            )

            if dry_run:
                logger.info(
                    "DRY RUN OK [%s]: parsed %d currencies | page_timestamp=%s",
                    source_bank,
                    len(result.rates),
                    result.page_timestamp,
                )
                for rate in result.rates[:5]:
                    logger.info(
                        "  %s (%s) unit=%d sell=%s buy_tt=%s buy_od=%s",
                        rate.code,
                        rate.foreign_currency,
                        rate.unit,
                        rate.selling_tt_od,
                        rate.buying_tt,
                        rate.buying_od,
                    )
                return 0

            was_written, count = persist_result(
                result=result,
                csv_path=_p("csv_file"),
                json_path=_p("json_file"),
                deduplicate_by_page_timestamp=bool(cfg.get("deduplicate_by_page_timestamp", True)),
            )
            msg = (
                f"Saved {count} currencies from {source_bank} (page_timestamp={result.page_timestamp})"
                if was_written
                else f"Skipped duplicate snapshot from {source_bank} ({result.page_timestamp}); already recorded."
            )
            record_status(
                status_path=_p("status_file"),
                errors_path=_p("errors_file"),
                ok=True,
                message=msg,
                page_timestamp=result.page_timestamp,
                currency_count=count,
                source_bank=source_bank,
                source_url=source_url,
            )
            logger.info("SUCCESS: %s", msg)
            return 0

        except Exception as exc:
            err_msg = str(exc)
            logger.error("FAILED: %s", err_msg)
            snapshot_path = save_failed_snapshot(raw_payload, _p("failed_pages_dir"))
            if snapshot_path:
                logger.info("Saved failed response snapshot to %s", snapshot_path)

            status_doc = record_status(
                status_path=_p("status_file"),
                errors_path=_p("errors_file"),
                ok=False,
                message=err_msg,
                source_bank=source_bank,
                source_url=source_url,
            )
            alert_body = (
                f"Failed to retrieve {source_bank} FX rates from {source_url}.\n"
                f"Error: {err_msg}\n"
                f"Consecutive failures: {status_doc['consecutive_failures']}\n"
                f"Last success: {status_doc.get('last_success_at') or 'Never'}"
            )
            if snapshot_path:
                try:
                    display_snapshot = snapshot_path.resolve().relative_to(base_dir).as_posix()
                except ValueError:
                    display_snapshot = snapshot_path.name
                alert_body += f"\nDebug snapshot: {display_snapshot}"
            channels = send_alerts(
                subject=f"[ALERT] FX Rate Extraction Failed ({source_bank})",
                body=alert_body,
                alert_cfg=alert_cfg,
                alert_log_path=_p("alert_log_file"),
                logger=logger,
            )
            logger.info("Alert dispatched via: %s", ", ".join(channels))
            return 1
    finally:
        _close_logger_handlers(logger)


def main(argv: list[str] | None = None) -> int:
    default_config = Path(__file__).resolve().parent / "config.json"
    parser = argparse.ArgumentParser(description="Daily Singapore FX rate extractor.")
    parser.add_argument("--config", type=Path, default=default_config, help="Path to config.json")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and validate without writing data files")
    parser.add_argument("--input-html", type=Path, help="Parse a local HTML file instead of fetching live")
    parser.add_argument("--input-json", type=Path, help="Parse a local JSON payload instead of fetching live")
    parser.add_argument("--test-alert", action="store_true", help="Send a test alert across enabled channels")
    args = parser.parse_args(argv)
    return run_once(
        config_path=args.config,
        dry_run=args.dry_run,
        input_html=args.input_html,
        input_json=args.input_json,
        test_alert=args.test_alert,
    )


if __name__ == "__main__":
    raise SystemExit(main())
