# Daily Singapore FX Rate Tracker

Zero-dependency Python application that extracts daily foreign exchange rates from the source bank configured in `config.json`, stores them in CSV and JSON with separated `date`, `time`, and `timezone` columns plus `source_bank` and `source_url`, and triggers failsafes and alerts if the source is unavailable or stale.

- **Trigger:** External schedule via `cron-job.org` calling GitHub Actions (`workflow_dispatch` in `.github/workflows/daily-fx-rates.yml`)
- **Dependencies:** Python 3.10+ standard library only (no `pip install` needed)

## Files Produced

| File | Purpose |
| :--- | :--- |
| `data/fx_rates.csv` | Append-only flat table of every currency rate per run (includes `source_bank` and `source_url`) |
| `data/fx_rates.json` | Append-only array of daily snapshots with metadata and rates (includes `source_bank` and `source_url`) |
| `data/status.json` | Latest run health (`ok` / `failed`), active source, consecutive failures, last success |
| `data/errors.jsonl` | Structured append-only log of failed runs |
| `logs/fx_tracker.log` | Detailed execution log |
| `logs/alerts.log` | Record of every alert triggered |
| `logs/failed_pages/` | Raw response snapshots saved when parsing/validation fails |

## Failsafes & Alerts

- **Automatic retries:** 3 attempts with exponential backoff (`5s`, `10s`) on timeouts, network errors, or HTTP errors.
- **Validation gate:** Verifies minimum currency count, required currencies (`USD`, `EUR`, `JPY`), no duplicate codes, and positive numeric values before writing.
- **Freshness check:** On weekdays (Mon–Fri), fails and alerts if the source timestamp does not match today's date in `Asia/Singapore` (weekends allowed).
- **Atomic writes & history preservation:** Never corrupts or overwrites existing CSV/JSON data on failure.
- **Deduplication:** Skips duplicate entries when the source bank and page timestamp haven't changed since the last saved snapshot.
- **Alerts:** Always logs failures to `logs/alerts.log` and exits with code `1` so GitHub Actions sends a failure email. Optional webhook (`ALERT_WEBHOOK_URL`) and SMTP email secrets are supported via GitHub Repository Secrets and `config.json`.
