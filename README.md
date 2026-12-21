# UOB Singapore Daily FX Rate Tracker

Zero-dependency Python application that extracts all published foreign exchange rates from **UOB Singapore** daily, stores them in CSV and JSON with both the fetch timestamp (`Asia/Singapore`) and UOB's page timestamp, and triggers failsafes and alerts if the page is unavailable or changes layout.

- **Source URL:** `https://www.uobgroup.com/online-rates/foreign-exchange-rates-against-singapore-dollar.page`
- **Dependencies:** Python 3.10+ standard library only (no `pip install` needed)

## Files Produced

| File | Purpose |
| :--- | :--- |
| `data/uob_fx_rates.csv` | Append-only flat table of every currency rate per run |
| `data/uob_fx_rates.json` | Append-only array of daily snapshots with metadata and rates |
| `data/status.json` | Latest run health (`ok` / `failed`), consecutive failures, last success |
| `data/errors.jsonl` | Structured append-only log of failed runs |
| `logs/uob_fx.log` | Detailed execution log |
| `logs/alerts.log` | Record of every alert triggered |
| `logs/failed_pages/` | Raw HTML snapshots saved when parsing/validation fails |

## Failsafes

- **Automatic retries:** 3 attempts with exponential backoff (`5s`, `10s`) on timeouts, network errors, or HTTP errors.
- **Validation gate:** Verifies minimum currency count (`>= 20`), required currencies (`USD`, `EUR`, `JPY`), no duplicate codes, and positive numeric values before writing.
- **Atomic writes:** Writes to a temporary file and swaps into place so CSV/JSON are never left half-written.
- **Deduplication:** Skips duplicate entries when UOB's `"Rates as at ..."` timestamp hasn't changed since the last saved snapshot.
- **History preservation:** Failures never overwrite or delete prior data.

## Alerts

All failures are always written to `logs/alerts.log` and exit with status code `1`. Additional channels are configured in `config.json`:

1. **Windows Desktop Notification:** Enabled by default (`"windows_toast_enabled": true`).
2. **Webhook (Slack / Discord / Teams):** Set `"webhook_enabled": true` and export `ALERT_WEBHOOK_URL`.
3. **Email (SMTP):** Set `"email_enabled": true` and export `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `ALERT_EMAIL_FROM`, `ALERT_EMAIL_TO`.

Test alerts anytime:

```powershell
python uob_fx_tracker.py --test-alert
```

## Usage

```powershell
# Run once (fetch, validate, store)
python uob_fx_tracker.py

# Dry run (fetch and validate without writing files)
python uob_fx_tracker.py --dry-run

# Run unit tests
python -m unittest test_uob_fx_tracker.py
```

## Daily Scheduling at 12:00 PM (Asia/Singapore)

### Option A: Windows Task Scheduler (works even when Antigravity is closed)

```powershell
.\setup_windows_task.ps1 -Time "12:00"
```

### Option B: Antigravity Scheduled Automation

Enable **Daily UOB FX Rates** in the Automations dashboard (configured for `CRON_TZ=Asia/Singapore 0 12 * * *`).
