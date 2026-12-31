# Operations

## Architecture

One Render web service, `bagel-inventory` (Python 3.14, gunicorn: 2 workers x
4 threads, region virginia), serves the Flask app and stores **all state as
JSON files on one 1 GB disk mounted at `data/`**. There is no database. Writes
are atomic (temp file + rename, previous copy kept as `<name>.bak`),
serialised across workers by a file lock (`data/.data.lock`), and on-hand +
ledger are committed together through a small journal (`data/.txn`). An
in-process scheduler (APScheduler, started once by the gunicorn arbiter) runs
the light jobs by POSTing to the app's own endpoints on localhost. One Render
cron runs the heavy mailbox scan every 6 hours; cloud scheduled tasks run the
chasers and the off-site backup pull.

## Jobs

| Job (feed name) | When (UTC) | Where | What |
|---|---|---|---|
| mailbox-scan | 00/06/12/18:00 | Render cron `bagel-inventory-6h-scan` | `POST /api/email/scan`, then `/api/freight/scan` |
| forecast-burn | 05:05 | in-process | daily usage off stock; fills missed days (last 7) |
| toast-nightly | 08:15 | in-process | `POST /api/toast/nightly-pull` |
| history | 07:10 | in-process | adds yesterday to `history.sqlite3` (History tab); days before June 2026 were loaded by hand with `POST /api/history/import` |
| graph-renew | 09:00, 21:00 | in-process | renew mailbox subscriptions (expire after ~71 h) |
| production-scan | 23:30 | in-process | Daily Production sheets, 14-day lookback |
| delivery-sync | :07/:27/:47, 10:00-03:59 | in-process | read Lineage delivery confirmations |
| backup | hourly :20 | in-process | snapshot `data/*.json` to `data/backups/` |
| watchdog | hourly :40 | in-process | checks below; urgent alert email; books check 07:40; morning email 13:40 |
| scheduler | every 5 min | in-process | heartbeat |
| catch-up | 90 s after start | in-process | re-runs any job that missed its slot |
| lineage-po-followups | 14:50, 20:50 Mon-Fri | Render cron (to be created) | `scripts/lineage_followups.py` |
| production-ocr | every 10 min | Render cron `production-ocr` | `scripts/cowork_graph_scan.py --production-ocr-only` |
| external-watchdog | every 30 min | Render cron `external-watchdog` | `scripts/external_watchdog.py`: checks `/readyz` and the `scheduler` / `watchdog` / `backup` feeds from OUTSIDE the web service; on a problem mails `ALERT_EMAIL_TO` (once per UTC day per problem set) and exits 1 so Render emails the owner. Needs `APP_URL`, `INVENTORY_API_TOKEN` (read + send); `EXTERNAL_WATCHDOG_EMAIL=off` = exit status only. |
| backup-offsite | daily 09:37 UTC | GitHub Actions `offsite-backup.yml`: gpg-encrypted 30-day artifact (secrets `BACKUP_API_TOKEN`, `BACKUP_PASSPHRASE`; passphrase copy in the project folder `backup_offsite.env`) | pulls `/api/admin/backups/latest`, then `POST /api/admin/backup/offsite-ack` |
| inventory chasers | Mon/Tue | cloud tasks | remind warehouses for the weekly count (`/api/email/send`) |

`INPROCESS_SCHEDULER=off` stops every in-process job. A watchdog run during a
run answers 409. **Builds** run `pip install -r requirements.lock` (exact pins,
tested against `requirements.txt`); every dashboard Build Command must match.

## Environment variables (web service unless noted)

| Variable | Default | Meaning |
|---|---|---|
| `INVENTORY_API_TOKEN` | none | Master key, full access. The in-process jobs need it. Also on the scan cron. |
| `INVENTORY_API_TOKENS` | none | Extra keys: `name:token:scope,...`; scope `full`, `read`, `ingest`, `send`, `backup` (join with `+`). |
| `DELIVERY_API_TOKEN` | none | Limited key for the Lineage delivery task and the follow-ups cron. |
| `INVENTORY_USERNAMES` | none | Login allowlist, comma-separated. |
| `INVENTORY_PASSWORD` | none | The one shared login password. |
| `INVENTORY_ADMINS` | empty = everyone | Who may run seed reset / restore / backup restore. |
| `FLASK_SECRET_KEY` | a random key generated once in `data/.session_key` | Signs the login cookie. Unset: the generated key is used (same for every worker and across deploys) and the `session-key-not-set` issue is raised; if that file cannot be written, a random per-process key (logins bounce between workers). It is no longer derived from the API token or password. Set it; changing it signs everyone out once. |
| `SESSION_REQUIRE_PWV` | `on` | A login cookie must carry the current password's fingerprint, so changing `INVENTORY_PASSWORD` signs everyone out. `off` = cookies from before password-versioned sessions keep working (still subject to the username allowlist). |
| `TRUSTED_PROXY_HOPS`, `BUSINESS_TZ` | `1`, `America/New_York` | Proxies appending to `X-Forwarded-For` (the login throttle keys on the IP left of them; `CF-Connecting-IP` wins); business calendar zone. |
| `ALERT_EMAIL_TO` | `jd@hhbagels.com` | Where alert emails go (comma-separated). |
| `ALERTS_ENABLED` | `on` | `off` = evaluate and record, send nothing. |
| `APP_URL` | the Render URL | Link in alert emails; base URL for the crons. |
| `FORECAST_BACKFILL_DAYS` | `7` | Missed burn days the 05:05 job may fill; `0` = none. |
| `MAX_UPLOAD_MB` | `25` | Largest request body. |
| `INPROCESS_SCHEDULER` | `on` | See above. |
| `MS365_TENANT_ID`, `MS365_CLIENT_ID`, `MS365_CLIENT_SECRET`; `MS365_USER`, `MS365_FOLDER` | none; none, `Inbox` | Microsoft Graph app (read + send mail); mailboxes scanned (comma-separated). |
| `MS365_SEND_AS` | first `MS365_USER` | Sender for `/api/email/send` and alerts. |
| `EMAIL_SEND_ALLOWED_DOMAINS`, `EMAIL_SEND_ALLOWED_FROM` | built in | Who may be emailed / named as sender. An API key may reply in-thread only to a partner / rep message, or to our own message whose To/Cc includes a partner / rep address; internal-only mail is refused (400). A key's sends always go to Sent Items. |
| `MS365_SCAN_ALL_FOLDERS`, `MS365_SCOPE` | `on`, Graph `.default` | Scan every folder but Sent / Drafts / Deleted (`off` or a non-Inbox `MS365_FOLDER` = that folder); Graph token scope. |
| `EMAIL_IMAP_HOST`/`_PORT`/`_USER`/`_PASSWORD`/`_FOLDER`/`_SEARCH`, `EMAIL_IMAP_MARK_READ` | none; off | IMAP fallback. The scan peeks (never marks read) unless `EMAIL_IMAP_MARK_READ=1`; INTERNALDATE dates a message with no Date header. |
| `GRAPH_WEBHOOK_BASE`, `GRAPH_SUB_CLIENT_STATE`, `GRAPH_SUB_LIFECYCLE` | none, none, `on` | Real-time Daily Production webhook; `GRAPH_SUB_LIFECYCLE=off` drops the lifecycle URL (`/webhooks/graph/lifecycle`). |
| `PRODUCTION_SENDERS`, `PRODUCTION_SCAN_FOLDERS` | `gabo@,isaiah@,jd@hhbagels.com`; `all` | The only From addresses whose "Daily Production" mail is ingested (webhook + scan; others: `sender-not-allowed`); `inbox` = scan the Inbox only. |
| `SCAN_ON_NOTIFY`, `PLAUSIBILITY_HOLD`, `PO_GAP_IGNORE` | `on`, `on`, none | Distributor mail triggers a debounced scan; hold a report repeating the last count; DCs the PO-gap check skips (`;`). |
| `PICKUP_NOTICE_TO`, `DELIVERY_CARRIER_DOMAINS`, `DELIVERY_LABELS` | `Gabo@hhbagels.com`, none, `1` | Lineage pickup notices; extra carrier domains; `0` = no mailbox labels. |
| `PLANNING_CONFIG_FILE`, `REP_MAP_FILE`, `DATA_CACHE_MAX_BYTES`, `SELF_BASE_URL` | `data/...json`, 8 MB, localhost | File overrides; parsed-file cache cap; where the scheduler calls the app. |
| `TOAST_CLIENT_ID`, `TOAST_CLIENT_SECRET`, `TOAST_API_HOSTNAME`, `TOAST_USER_ACCESS_TYPE` | none | Toast sales pulls. |
| `PO_LEAD_DAYS` | `30` | Placeholder ETA for a PO with no ship date. |
| `ALLOWED_ORIGINS` | none | CORS allowlist (Shopify embed). |
| `WEB_CONCURRENCY`, `GUNICORN_THREADS`, `GUNICORN_TIMEOUT` | 2, 4, 180 | gunicorn. |
| `MAILBOXES`, `SCAN_MODE`, `USF_SCREENSHOT_OCR` | (scan cron) | See `render.yaml`. |
| `LOOKBACK_HOURS_OVERRIDE`, `USF_OCR_DEPS_DIR`, `USF_SCREENSHOT_SELFTEST`, `PRODUCTION_OCR_SELFTEST` | (scan cron) | One-off lookback; OCR deps dir; `1` = OCR self-test. `EXTERNAL_WATCHDOG_EMAIL=off`: that cron only exits 1. |
| `CHENEY_SFTP_HOST`/`_USER`/`_PASSWORD`/`_PORT`/`_KEY`/`_DIR`/`_PROCESSED_DIR`/`_CSV_GLOB`/`_810_GLOB` (or `SFTP_*`), `CHENEY_FEED_TRANSPORT` | `incoming`, `processed`; `ftps` | Cheney feed (`scripts/sync_cheney_feeds.py`). `SFTP_SETTLE_SECONDS` (5) / `SFTP_MIN_FILE_AGE_SECONDS` (120): a file still changing waits. |
| `FTPS_TLS_SERVER_NAME`, `FTPS_TLS_ALLOWED_SUFFIXES` | none, `.secureserver.net` | FTPS cert name check: that name, else the host or a host under a listed suffix. The chain is always verified. |

GitHub Actions secrets: `RENDER_DEPLOY_HOOK_URL` (web), optional
`RENDER_CRON_DEPLOY_HOOK_URL` (scan cron, deployed only after the web
service is healthy).

## Count dates

A count is dated by the report, else the email's send time, else its received
time (`source_received_at`, stamped by every scanner); with none it is refused.
The Cheney CSV route uses a row timestamp, the file name's date, or `as_of`
(the drop's file time, sent by `sync_cheney_feeds.py`). Houston screens may
omit seasonal / LTO rows (`OPTIONAL_SCREENSHOT_ITEMS`); an unreadable typed
usage line drops only that message's usage. `/api/email/ingest-events` takes
optional `issues` (raised as `ingest:<key>`); `/api/sync` raises its issues.

## Health endpoints

- `/healthz` open, shallow: version + commit. Render's health check.
- `/readyz` open: `ok` + reason codes (`data_dir_not_writable`,
  `inventory_unreadable`, `inventory_empty`, `scheduler_no_heartbeat`,
  `scheduler_heartbeat_stale`, `data_lock_busy`, `disk_full`).
- `/healthz/deep` (login/token): the same with details and file sizes.
- `/api/feeds/health` (login/token): every feed and every open issue.

## What an alert means

| Issue key | Meaning | First thing to do |
|---|---|---|
| `feed-stale:<job>` | The job has not succeeded within its allowed time. | Check Render logs for that job; for `mailbox-scan`, the cron service. |
| `feed-failing:<job>` | It ran but failed for 3+ hours. | Read `detail` in `/api/feeds/health`. |
| `scheduler-no-token` | `INVENTORY_API_TOKEN` is unset; no in-process job can run. | Set it in the dashboard. |
| `unparsed:<id>` | A report email was recognised but could not be read (6+ h). | Open the email; enter the count by hand or fix the parser. |
| `scan-po-failure:<id>` | A PO email was dropped by the last scan. | Open the PO; it is NOT on the Pending tab. |
| `warehouse-stale:<name>` | No count from that warehouse in 8+ days. | Chase the rep. |
| `books:<sku>` | On-hand does not equal last count + deliveries - usage since. | Compare the ledger for that SKU; correct on-hand. |
| `burn-missing` | Yesterday's usage was not taken off stock. | Check the `forecast-burn` feed. |
| `backup-failed`, `backup-disk-low` | The hourly snapshot did not complete / under 150 MB free. | Free space; `POST /api/admin/backup/run`. |
| `disk-low` | Data disk over 80% full. | Download and prune `data/backups/`, or grow the disk. |
| `data-corrupt:<file>` | A file was unreadable and was restored from its `.bak`. | Check the latest changes are present; the bad copy is `<file>.corrupt-<ts>`. |
| `data-commit-rolled-back` | A save was interrupted and abandoned. | Redo the last change made before the restart. |
| `save-refused:inventory` / `:usage` | A save that would have dropped many rows was blocked. | Nothing was lost; find what ran (activity log). |
| `inventory-empty`, `inventory-unreadable` | 0 SKUs / the file will not parse. | Restore (below). |
| `audit-write-failed` | A change was saved but its history row was not. | Usually disk space. |
| `data-nonfinite:<file>` | A NaN/Infinity number is stored in the file. | Find and correct the value. |
| `session-key-not-set` | `FLASK_SECRET_KEY` is unset; cookies are signed with the generated `data/.session_key` (or a per-process key). | Set `FLASK_SECRET_KEY` (signs everyone out once). |
| `inventory-shrunk`, `inventory-missing` | 20%+ of SKUs or cases gone since the newest backup / the file is gone but backups exist. | If not deliberate, restore (below). |
| `planning-config:*` | `data/planning_config.json` unreadable / bad production days; defaults used. | Fix the file. |
| `po-gap:<distributor>\|<warehouse>` | No PO for over twice the DC's usual gap (keyed by distributor now; old `po-gap:<warehouse>` keys are cleared). | Look for a missed PO; `PO_GAP_IGNORE` for a closed DC. |
| `onhand-undated:`, `onhand-rejected:`, `unit-rejected:`, `sync-rejected:` | A count was refused (no date / implausible / units); the previous count stands. | Read the message named in the key. |
| `ingest:usf-screenshot-usage:<wh>:<msg>` | Houston usage line unreadable; counts applied, usage not. | Ask Tom for `<USF item #> - N cases a week`. |

Issues clear themselves. Who gets emailed about what: `integrations/alert_text.py` (tiers now / soon / tracker).

## Restore procedure

1. Stop making changes. `GET /api/admin/backups` and pick the snapshot from
   before the problem (names are `<UTC time>-<label>.tar.gz`).
2. Dry run: `POST /api/admin/backups/<name>/restore` with `{}`. Read the
   per-file summary: SKUs added / dropped / changed, ledger `rows_delta`.
3. Apply: same call with `{"dry_run": false}`. To restore only some files
   add `"files": ["inventory.json", "usage.json"]`. The current state is
   saved first as `...-pre-restore.tar.gz`; restore that to undo.
4. `feed_health.json` and `graph_subscriptions.json` are skipped unless named.
5. Anything ingested after the snapshot is gone: run the mailbox scan
   (`POST /api/email/scan`, 14-day lookback) to re-read recent POs and counts.
6. Disk lost entirely: redeploy, then `POST /api/admin/backups/upload` with
   the off-site `.tar.gz` as the body, and restore it as above.

A single file can also be recovered by hand from `data/<name>.bak` (the previous write) over a Render shell.

`POST /api/admin/restore-inventory` (rebuild `inventory.json` from a saved
`/api/inventory` response) still exists: `dry_run` defaults to true and
`"confirm": true` is required when SKUs would be dropped.
