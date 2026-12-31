# Changelog

All notable changes to the H&H Bagels Inventory Tracker. Versions follow
[semantic versioning](https://semver.org/); the current version is in `VERSION`
and is reported live at `/healthz`.

## [1.8.0] — 2026-12-31

### Added
- The History tab can hold usage and stock from before the tracker started,
  taken from old rep reports and spreadsheets (`POST /api/history/import`).
  A drop between two counts is used only when no delivery could be hidden in
  it. Kept apart from what the tracker records, and in every backup.
- "NYC store usage" in the History tab, by month and variety.

### Changed
- A period in the History tab is marked partial when a warehouse we know was
  stocked has no figures for it, so gaps never look like a drop in usage.

## [1.7.0] — 2026-12-31

### Added
- **History tab**: usage (ours and the reps'), on hand, ordered, delivered,
  baked, shipped, freight cost and bakery sales by week, month, quarter or
  year, over time or year against year, by warehouse, variety or distributor,
  with a CSV download.
- **History database** (`history.sqlite3`): one row per SKU per day, kept for
  good and included in every backup. It fills itself from what is on file
  (warehouse stock from June 2026, POs from May 2026, baking from June 2024,
  Lineage invoices and bakery sales from 2021) and adds a day every night.

### Fixed
- In the history, a Lineage lumper invoice adds its dollars but not the PO's
  cases a second time, and a count corrected the same day is not usage.

## [1.6.1] — 2026-12-30

### Changed
- Cheney "next PO" notes are split by category manager: Erin Windebank for
  Ocala and Punta Gorda, Jordan Beller for Riviera Beach.

## [1.6.0] — 2026-12-30

### Changed
- The alert email now lists only what a person has to do, sorted into Today
  and This Week, each with why it matters and one next step. The subject line
  is the first item. Problems the tracker can clear itself never cause an
  email unless they last 3 days. "This week" items repeat every third day,
  not every morning. Wording and routing live in `integrations/alert_text.py`.
- One bad document is one alert, not three.
- `/api/feeds/health` issues also carry `tier`, `group`, `title`, `why` and
  `action`; the page banner uses them.

### Added
- Out-of-office replies from reps are read (`integrations/rep_absence.py`):
  the alert names who is covering, with a ready-to-send email, and the
  cover's own count is accepted while they stand in.
- Chefs Warehouse item numbers are learned from POs on file, so a reworded
  product name still resolves.

### Fixed
- Zebulon weekly usage was not refreshed since its report split the heading
  over two rows (12/21).
- "BAGELS EVERYTHING" (CW item 10507825) reads as Everything.
- A US Foods letter that mentions purchase orders is no longer a lost order,
  and a sale flyer is no longer an unknown rep's count.

## [1.5.3] — 2026-12-29

### Fixed
- **Whole Wheat Everything** (discontinued November 2026) is no longer
  suggested anywhere: not in the weekly low-stock emails, Suggested Orders
  (including as pallet filler) or Buffer Watch. It stays on the Inventory tab
  while the DCs sell through. The list is `ordering.discontinued_varieties`
  in the planning config.

### Changed
- Cheney "next PO" notes go to Jordan Beller; Marbel Fox left Cheney.

## [1.5.2] — 2026-12-23

### Changed
- Our own usage moved from the Weekly Usage tab to an **Our Usage** column
  beside **Rep Usage** on the Inventory tab, red only when the rep is off by
  half or more. The Weekly Usage tab and `/api/usage/own-weekly` are gone;
  the column reads `/api/usage/own`.

## [1.5.1] — 2026-12-23

### Fixed
- US Foods **Plainfield** (DC B5), which replaces Bensenville, now rolls up to
  Chicago, IL: POs, Lineage freight and production sheets. Its first
  PO (442439B5, 448 cs) had been skipped on every scan since 12/17.

## [1.5.0] — 2026-12-23

### Added
- **Weekly Usage tab**: our own usage per SKU and DC from counts and
  deliveries (weekly and a 4-week average) next to the reps' figures, with
  flags for gaps, spikes and old rep figures, and a holiday-spike table.
  Comparison only: no plan, burn or order changes.
- **Lots & quality** in the Production Log: every lot with where it went,
  quality checks (the old spreadsheet's fields), issues, holds, and an import
  of the spreadsheet.
- **Permanent count history** (`count_history.json`): counts used to drop off
  with the 5,000-row audit trail after about 15 weeks.

### Changed
- The Daily Production tab is now **Production Log**.

## [1.4.0] — 2026-12-01

### Added
- **Hourly snapshots** of every data file, with restore and upload.
- **Feed health and an hourly watchdog** that emails once per problem;
  `/readyz` and authenticated `/healthz/deep`.
- **Scanned production sheets read by OCR** every 10 minutes, with a self-test
  on Render; Toast sales moved into SQLite with a nightly pull.
- Mailbox scans fire when distributor mail arrives (debounced), across every
  folder except Sent, Drafts, Deleted and Junk.
- One rep registry (`GET /api/reps`); cross-check of distributor-reported
  on-order against pending POs; alert when a warehouse goes quiet on POs.
- Cheney EDI 810 invoices stored and checked against reported usage.
- Lineage: carrier delivery confirmations accepted, follow-ups run through the
  cutover, and H&H can set the planned Woodside pickup date.
- Order plan shows each DC's data age and a seasonal uplift.
- Auto-merge: PRs merge on their own once CI is green and Claude Ship's Code
  Review and Approvals pass; releases publish when `VERSION` changes.

### Changed
- UI shows failed saves and loads, a health banner, and data-age / stale cues;
  late POs read as Late on Pending POs, same rule as the Planner.
- Production planner: one capacity model; late POs stay in the bake queue.
- Bakery workbook is ingested on the server.
- Auth: stable session key, password-versioned sessions, scoped tokens, admins.
  The session password fingerprint is now PBKDF2 (everyone signs in once more).
- CI serialises deploys, verifies the release on `/healthz`, and pins the route list.
- Merges to `main` go only through PRs that pass Claude Ship's review gate.

### Fixed
- Production sheets no longer lose lines, sheets or whole weeks quietly.
- Large unexplained shrinks of inventory or the ledger are refused; on-hand
  counts are bounded; reports that repeat the last count are held.
- PO parsers reconcile lines against the PDF total; Chefs Warehouse's newest
  document wins; duplicate PO revisions collapse by document order.
- Atomic saves everywhere; Graph subscription state is read and written safely
  and survives a Microsoft 503.
- The same email is never sent twice within 24 hours.
- Relabeled US Foods and Manassas report columns are read.
- Nightly out-of-memory restart stopped.
- CodeQL: linear-time production-sheet regexes, contained backup paths, no
  exception text in API responses, validated Graph sender.

## [1.3.0] — 2026-11-04

### Added
- **Lineage delivery tracking** per PO (requested → scheduled → delivered),
  learned ship-to-delivery transit per location, and server-sent follow-ups
  that run without the laptop.
- **Counted vs Theoretical**, Count Check and Suggested Orders; orders now feed
  the Production Planner, with a reps-vs-counts backtest.
- **Activity Log** tab; Pending POs and Inventory kept in step.
- Arrived POs can be adjusted in place instead of only reopened.
- Cheney Brothers: daily on-hand CSV feed (HTTPS receiver + FTPS bridge),
  EDI 810 invoice parser, pasted usage-grid OCR, and stacked on-hand grid reader.
- US Foods: Houston (DC B2) and both Chicago-metro DCs (Aurora, Bensenville)
  mapped and seeded; Houston buyer-screen screenshots read into counts.
- Email send: optional inline (cid) images for branded HTML mail.
- `/healthz` now reports `version` and the deployed `commit`.

### Changed
- Mobile layout: every tab slimmed to 1–2 line rows that fit on a phone.
- One live ingest path — the 6h cron delegates to `/api/email/scan`.
- PO revisions ordered by source email date, not revision number.
- CI runs the whole test suite plus a file-integrity gate, and can trigger
  the Render deploy hook after tests pass.

### Fixed
- Counts no longer erase deliveries that arrived after them, and PO re-applies
  no longer claw back count-absorbed deliveries.
- A torn concurrent write can no longer empty `inventory.json`.
- RFC 2047-encoded subjects and attachment names (Manassas report, USF count dates).
- Chicago worksheet reads weekly usage from "USE" columns as well as "WKLY USE".
- Production-record flow: dates, dedup, PO links and the real-time webhook.
- Many PO-lifecycle fixes from the 10/8 audit (ghost Cheney rows, Reverse,
  locking, duplicate on-order rows).

### Repo housekeeping
- Root-level `test_*.py` files moved into `tests/` (with a `conftest.py`).
- Change notes and handoffs moved into `docs/changes/` and `docs/handoffs/`;
  `REFACTOR_PLAN.md` and `DISTRIBUTOR_EMAIL_DRAFTS.md` into `docs/`.
- Added `README.md`, `CHANGELOG.md` and `VERSION`; broader `.gitignore`.

## [1.2.0] — 2026-07-01
Weekly Production Planner, reliability work and PO consolidation.

## [1.1.0] — 2026-06-21
Blueprint refactor and security hardening.

## [1.0.0] — 2026-06-10
First tagged release of the H&H Bagels Inventory Tracker.

[1.3.0]: https://github.com/winnerlose2026/Inventory-Tracker/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/winnerlose2026/Inventory-Tracker/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/winnerlose2026/Inventory-Tracker/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/winnerlose2026/Inventory-Tracker/releases/tag/v1.0.0
