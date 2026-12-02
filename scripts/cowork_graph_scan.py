#!/usr/bin/env python3
"""Mailbox scan entry point for the Render cron -- and a manual fallback.

ONE LIVE INGEST PATH (2026-10-08)
---------------------------------
The Render cron `bagel-inventory-6h-scan` runs THIS script (its dashboard
startCommand is `python scripts/cowork_graph_scan.py --lookback-hours 24
--lineage-lookback-hours 2160`; render.yaml is documentation only). Until
2026-10-08 that meant it parsed mail locally and POSTed /api/email/ingest-events
at 00/06/12/18 UTC, while the Cowork `inventory-mailbox-scan` task on JD's
laptop POSTed /api/email/scan at ~04/10/16/22 UTC. Two parsers, two
ingest paths, and two different timestamps for the same email: this script
stamped Graph `receivedDateTime` (different in JD@ and info@, and seconds to
minutes after sending) while the server stamps the MIME Date header. PO copies
are ordered by that stamp, so each path could read the other's booking as an
older document and reverse + re-book it.

Now the default `--mode server` does no parsing at all: it asks the web
service to scan (POST /api/email/scan, then /api/freight/scan for Lineage).
Every ingest -- this cron, the laptop task, "Scan now" in the UI -- runs the
same deployed code under the same ingest lock.

The one exception is Houston (since 2026-10-15): Tom Foley reports as a
PICTURE of his USF buyer screen, which the web service can't read (no OCR
engine there, by design). So server mode then asks
GET /api/email/usf-screenshots whether a Houston reply newer than the last
count is waiting; only if one is does it pip-install the OCR deps
(requirements-ocr-usf.txt) into /tmp and run scripts/usf_screenshot_ocr.py,
which posts the counts to /api/email/ingest-events. A reader that blocks (a
row it can't prove) fails the run so Render emails JD. Off switch:
`--no-screenshot-ocr` or USF_SCREENSHOT_OCR=off. The same switch covers the
scanned production sheets (since 2026-11-16): GET /api/production/unreadable
pre-check, then scripts/production_ocr.py --commit.

`--mode local` (or SCAN_MODE=local) keeps the old Graph-direct parse for when
the web service itself cannot reach Graph. It now stamps documents with
`sentDateTime`, which IS the MIME Date header the server uses, and is the same
in both mailboxes.

Replaces the Outlook-MCP path used by the `inventory-mailbox-scan-4h` Cowork
scheduled task. The Outlook MCP that ships with Claude Cowork does not surface
attachment bytes (its `read_resource` URI scheme has no `/attachments` path),
which made the original SKILL.md flow unworkable. This script bypasses the MCP
entirely: it talks to Microsoft Graph from PowerShell-launched Python, using
the same client-credentials flow the Render web service already uses.

Usage:
    python scripts\\cowork_graph_scan.py [--dry-run] [--lookback-hours 8]
                                         [--state <path>] [--verbose]

Required environment variables (or pass via flags / use `--graph-creds-file`):
    MS365_TENANT_ID
    MS365_CLIENT_ID
    MS365_CLIENT_SECRET
    INVENTORY_API_TOKEN          token for the Render service
    APP_URL                      e.g. https://bagel-inventory.onrender.com
    MAILBOXES                    comma-separated; default
                                 "JD@ms.hhbagels.com,info@ms.hhbagels.com"

Optional:
    SEEN_STATE_FILE              path to a plain-text file with one Graph
                                 message ID per line (created if missing,
                                 truncated to last 500 entries)

Exit codes:
    0   nothing-new OR ingest-events returned 200 OK
    1   transient or recoverable failure (caller may retry)
    2   misconfiguration (missing creds, bad APP_URL, etc.)

Outputs a single one-line summary on stdout suitable for the Cowork scheduled
task's `.log` line, plus optional verbose details on stderr.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from base64 import b64decode
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

# Ensure the repo root is on sys.path so we can import `integrations`.
HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))

from integrations.email_scanner import (  # noqa: E402
    _msg_event_candidate,
    _usfoods_po_to_events,
    _cheney_po_to_events,
    _chefs_warehouse_po_to_record,
    _inventory_worksheet_to_events,
    _usfoods_inventory_report_to_events,
)
from integrations.bagel_inventory_worksheet import (  # noqa: E402
    warehouse_for_sender as _worksheet_warehouse_for_sender,
)
from integrations.lineage_freight_parser import (  # noqa: E402
    parse_freight_pdf,
)


GRAPH_BASE = "https://graph.microsoft.com/v1.0"
GRAPH_TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
GRAPH_DEFAULT_SCOPE = "https://graph.microsoft.com/.default"

DEFAULT_MAILBOXES = "JD@ms.hhbagels.com,info@ms.hhbagels.com"

# Keys we treat as PO-bearing senders. Other senders are ignored even if
# the subject contains "Purchase Order".
USF_DOMAINS     = {"usfoods.com", "usfood.com"}
CHENEY_DOMAINS  = {"cheneybrothers.com", "cheney.com"}
CHEFS_DOMAINS   = {"chefswarehouse.com"}
# Lineage Freight TMS sends invoice notification emails from a BluJay
# Solutions noreply address. The subject always contains "Billable
# Invoice(s) from LINEAGE FREIGHT MANAGEMENT LLC".
LINEAGE_DOMAINS = {"tms.blujaysolutions.net", "blujaysolutions.net",
                   "tms.e2open.com", "e2open.com",
                   "lineagelogistics.com", "onelineage.com"}


# ---------------------------------------------------------------------------
# small utils
# ---------------------------------------------------------------------------

def _vlog(verbose: bool, *args, **kwargs) -> None:
    if verbose:
        print(*args, file=sys.stderr, **kwargs)


def _redact(text: str, secrets: Iterable[str]) -> str:
    out = text
    for s in secrets:
        if s:
            out = out.replace(s, "***")
    return out


def _domain_of(addr: str) -> str:
    m = re.search(r"@([\w.\-]+)", addr or "")
    return m.group(1).lower() if m else ""


def _classify(sender: str, subject: str) -> str | None:
    """Return 'US Foods' | 'Cheney Brothers' | 'Chefs Warehouse' | None."""
    dom = _domain_of(sender)
    for d in USF_DOMAINS:
        if dom == d or dom.endswith("." + d):
            return "US Foods"
    for d in CHENEY_DOMAINS:
        if dom == d or dom.endswith("." + d):
            return "Cheney Brothers"
    for d in CHEFS_DOMAINS:
        if dom == d or dom.endswith("." + d):
            return "Chefs Warehouse"
    # Lineage Freight TMS — sender domain check first (the noreply
    # address from BluJay Solutions), then fall back to a subject
    # match in case Lineage migrates to a different relay later.
    # Lineage Freight TMS: by sender domain ONLY. A subject match from any
    # sender ("LINEAGE FREIGHT" + "BILLABLE INVOICE") let anyone get a PDF
    # parsed into the freight ledger; a relay migration shows up instead as
    # a "Lineage-looking subject from unknown sender" line in the run log
    # (see _lineage_subject_from_unknown_sender).
    for d in LINEAGE_DOMAINS:
        if dom == d or dom.endswith("." + d):
            return "Lineage Freight"
    # Known inventory-worksheet reps may email from any address; honor the
    # explicit rep map so their weekly worksheets qualify even if the domain
    # isn't one of the distributor domains above.
    rep_dist, _rep_wh = _worksheet_warehouse_for_sender(sender)
    if rep_dist:
        return rep_dist
    # Some PO confirmations get forwarded by internal staff. We do NOT
    # accept those automatically — the original PDF is the source of truth
    # and will arrive in the original distributor message too.
    return None


def _lineage_subject_from_unknown_sender(sender: str, subject: str) -> bool:
    """A Lineage invoice subject from a sender outside LINEAGE_DOMAINS --
    not ingested, but logged so a new relay domain is noticed."""
    subj_u = (subject or "").upper()
    return ("LINEAGE FREIGHT" in subj_u and "BILLABLE INVOICE" in subj_u
            and _classify(sender, subject) is None)


# ---------------------------------------------------------------------------
# Graph auth + HTTP
# ---------------------------------------------------------------------------

def _graph_token(tenant: str, client_id: str, client_secret: str,
                 verbose: bool = False) -> str:
    """Mint an app-only access token via client_credentials."""
    url = GRAPH_TOKEN_URL.format(tenant=tenant)
    body = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "scope": GRAPH_DEFAULT_SCOPE,
        "grant_type": "client_credentials",
    }).encode("utf-8")
    req = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    _vlog(verbose, f"Graph token: POST {url}")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body_txt = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Graph token failed: {exc.code} {exc.reason}: {body_txt[:300]}") from exc
    tok = payload.get("access_token")
    if not tok:
        raise RuntimeError(f"Graph token response missing access_token (keys={sorted(payload.keys())})")
    return tok


def _graph_get(token: str, path: str, *, verbose: bool = False) -> dict:
    """GET on Graph. `path` may be a relative path or a full URL."""
    url = path if path.startswith("http") else f"{GRAPH_BASE}{path}"
    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {token}"}, method="GET"
    )
    _vlog(verbose, f"Graph GET {url}")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body_txt = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Graph GET {url} failed: {exc.code} {exc.reason}: {body_txt[:400]}") from exc


def _graph_get_bytes(token: str, path: str, *, verbose: bool = False) -> bytes:
    url = path if path.startswith("http") else f"{GRAPH_BASE}{path}"
    req = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {token}"}, method="GET"
    )
    _vlog(verbose, f"Graph GET (bytes) {url}")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        body_txt = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Graph GET {url} failed: {exc.code} {exc.reason}: {body_txt[:400]}") from exc


# ---------------------------------------------------------------------------
# mailbox scan
# ---------------------------------------------------------------------------

# Well-known folders the scan leaves out, as on the server
# (email_scanner._EXCLUDED_WELL_KNOWN_FOLDERS). The first three must resolve
# or the scan falls back to the Inbox only: reading our own Sent Items would
# re-apply JD's outgoing CSVs / forwarded POs.
EXCLUDED_FOLDERS = ("sentitems", "drafts", "deleteditems", "junkemail", "outbox")
REQUIRED_EXCLUDED_FOLDERS = ("sentitems", "drafts", "deleteditems")

# Listing pages per mailbox (x $top=100). Hitting it with a nextLink left
# means older mail in the window was never looked at -- reported, not silent.
MAX_LIST_PAGES = 10


class _Listing(list):
    """Messages from one listing, plus whether the page cap cut it short and
    whether the folder exclusion fell back to Inbox-only."""
    truncated = False
    inbox_only = False


def _excluded_folder_ids(token: str, mailbox: str, *,
                         verbose: bool = False) -> set[str]:
    """Ids of the excluded well-known folders (and their subfolders, 3 deep).
    Raises if a REQUIRED folder can't be resolved."""
    user = urllib.parse.quote(mailbox)
    out: set[str] = set()

    def _children(fid: str, depth: int) -> set[str]:
        if depth >= 3:
            return set()
        page = _graph_get(token, f"/users/{user}/mailFolders/"
                          f"{urllib.parse.quote(fid)}/childFolders"
                          "?$select=id,childFolderCount&$top=200", verbose=verbose)
        ids: set[str] = set()
        for c in page.get("value") or []:
            if c.get("id"):
                ids.add(c["id"])
                if int(c.get("childFolderCount") or 0) > 0:
                    ids |= _children(c["id"], depth + 1)
        return ids

    for name in EXCLUDED_FOLDERS:
        try:
            f = _graph_get(token, f"/users/{user}/mailFolders/{name}"
                           "?$select=id,childFolderCount", verbose=verbose)
            ids = {f["id"]}
            if int(f.get("childFolderCount") or 0) > 0:
                ids |= _children(f["id"], 0)
        except Exception:
            if name in REQUIRED_EXCLUDED_FOLDERS:
                raise
            continue
        out |= ids
    return out


def _list_recent_messages(token: str, mailbox: str, since_dt: datetime,
                          *, verbose: bool = False) -> list[dict]:
    """Recent candidate messages for one mailbox, newest first.

    Every folder except Sent Items / Drafts / Deleted Items / Junk / Outbox
    (excluded by parentFolderId, as the server scan does). If those folders
    can't be identified, the Inbox only.

    Pre-qualified by SENDER like the server (_msg_event_candidate / a tracked
    distributor) -- NOT by hasAttachments, which dropped body-pasted reports
    (Zebulon's weekly table arrives with only an inline signature image).

    Filtered on receivedDateTime with a matching $orderby (Graph rejects
    hasAttachments in the filter alongside it). Returns a _Listing whose
    ``truncated`` is set when MAX_LIST_PAGES ran out with a nextLink left.
    """
    since_iso = since_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    qs = urllib.parse.urlencode({
        "$select": ("id,subject,from,toRecipients,ccRecipients,receivedDateTime,"
                    "sentDateTime,hasAttachments,internetMessageId,parentFolderId"),
        "$filter": f"receivedDateTime ge {since_iso}",
        "$orderby": "receivedDateTime desc",
        "$top": "100",
    })
    out = _Listing()
    user = urllib.parse.quote(mailbox)
    try:
        excluded = _excluded_folder_ids(token, mailbox, verbose=verbose)
        next_url: str | None = f"/users/{user}/messages?{qs}"
    except Exception as exc:
        print(f"WARNING: {mailbox}: could not identify Sent/Drafts/Deleted "
              f"folders ({str(exc)[:160]}); scanning the Inbox only",
              file=sys.stderr)
        excluded = set()
        out.inbox_only = True
        next_url = f"/users/{user}/mailFolders/inbox/messages?{qs}"
    pages = 0
    while next_url and pages < MAX_LIST_PAGES:
        pages += 1
        page = _graph_get(token, next_url, verbose=verbose)
        for m in page.get("value") or []:
            if excluded and m.get("parentFolderId") in excluded:
                continue
            sender = ((m.get("from") or {}).get("emailAddress") or {}).get("address") or ""
            if not (_classify(sender, m.get("subject") or "")
                    or _msg_event_candidate(m)
                    or _lineage_subject_from_unknown_sender(
                        sender, m.get("subject") or "")):
                continue
            out.append(m)
        nxt = page.get("@odata.nextLink")
        next_url = nxt if nxt else None
    out.truncated = bool(next_url)
    return out


def _list_message_attachments(token: str, mailbox: str, message_id: str,
                              *, verbose: bool = False) -> list[dict]:
    # Note: Graph rejects `@odata.type` in $select. The OData type is returned
    # automatically on each item alongside the selected fields, so just request
    # the user fields and let Graph annotate the results itself.
    qs = urllib.parse.urlencode({
        "$select": "id,name,contentType,size",
    })
    path = (f"/users/{urllib.parse.quote(mailbox)}"
            f"/messages/{urllib.parse.quote(message_id)}/attachments?{qs}")
    page = _graph_get(token, path, verbose=verbose)
    return page.get("value") or []


def _fetch_attachment_bytes(token: str, mailbox: str, message_id: str,
                            attachment_id: str, *, verbose: bool = False) -> bytes:
    """Fetch one attachment's raw bytes.

    Two paths:
      1. `/$value` returns raw bytes for FileAttachment (works for typical
         PDFs). It can return 415 for ItemAttachment / ReferenceAttachment.
      2. Fallback: GET the JSON form and decode `contentBytes` (base64).
    """
    base = (f"/users/{urllib.parse.quote(mailbox)}"
            f"/messages/{urllib.parse.quote(message_id)}"
            f"/attachments/{urllib.parse.quote(attachment_id)}")
    try:
        return _graph_get_bytes(token, f"{base}/$value", verbose=verbose)
    except RuntimeError as exc:
        _vlog(verbose, f"  /$value failed, falling back to JSON: {exc}")
        meta = _graph_get(token, base, verbose=verbose)
        content_b64 = meta.get("contentBytes")
        if not content_b64:
            raise RuntimeError(
                f"attachment {attachment_id[:12]}… has no contentBytes "
                f"(odata.type={meta.get('@odata.type')!r})"
            ) from exc
        return b64decode(content_b64)


def _fetch_message_body(token: str, mailbox: str, message_id: str,
                        *, verbose: bool = False) -> tuple[str, str]:
    """Return (html, text) for a message body via Graph.

    Prefers ``uniqueBody`` (just the latest reply, no quoted thread) so a
    US Foods rep's inline inventory table is parsed without the older quoted
    reports beneath it; falls back to the full ``body``.
    """
    path = (f"/users/{urllib.parse.quote(mailbox)}"
            f"/messages/{urllib.parse.quote(message_id)}"
            f"?$select=body,uniqueBody")
    meta = _graph_get(token, path, verbose=verbose)
    for key in ("uniqueBody", "body"):
        b = meta.get(key) or {}
        content = b.get("content") or ""
        if not content:
            continue
        if (b.get("contentType") or "").lower() == "html":
            return content, ""
        return "", content
    return "", ""


# ---------------------------------------------------------------------------
# state (seen-IDs file)
# ---------------------------------------------------------------------------

def _read_seen_state(path: Path) -> set[str]:
    if not path.exists():
        return set()
    try:
        return {line.strip() for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()}
    except OSError:
        return set()


def _write_seen_state(path: Path, ids: list[str], *, max_lines: int = 500) -> None:
    """Append new ids and truncate to the last max_lines rows."""
    existing = []
    if path.exists():
        try:
            existing = [line.strip() for line in
                        path.read_text(encoding="utf-8").splitlines()
                        if line.strip()]
        except OSError:
            existing = []
    seen = set(existing)
    for x in ids:
        if x and x not in seen:
            existing.append(x)
            seen.add(x)
    trimmed = existing[-max_lines:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(trimmed) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# pipeline
# ---------------------------------------------------------------------------

def _post_ingest(app_url: str, token: str, payload: dict,
                 *, path: str = "/api/email/ingest-events",
                 verbose: bool = False) -> tuple[int, dict | str]:
    url = f"{app_url.rstrip('/')}{path}"
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-Inventory-Token": token,
    }
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    _vlog(verbose, f"POST {url}  ({len(body)} bytes)")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            payload_text = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(payload_text)
            except ValueError:
                return resp.status, payload_text
    except urllib.error.HTTPError as exc:
        body_txt = exc.read().decode("utf-8", errors="replace")
        return exc.code, body_txt


def _plausible_sent(sent_iso: str, received_iso: str) -> str:
    """sentDateTime unless it is >24 h after / >7 d before receivedDateTime."""
    from integrations.email_scanner import _trusted_sent_time
    used, err = _trusted_sent_time(sent_iso, received_iso)
    if err:
        print(f"WARNING: {err}", file=sys.stderr)
    return used or received_iso or ""


def _cheney_inventory_report_to_events(xlsx_bytes, filename, mid, subject):
    """Parse a Cheney per-facility inventory .xlsx into on_hand event dicts
    (warehouse keyed off the filename). Returns (events, errors)."""
    from integrations.cheney_inventory_report import parse_report_xlsx
    events, errors = parse_report_xlsx(xlsx_bytes, filename)
    for e in events:
        e["source_message_id"] = mid
        e["source_subject"] = (subject or "")[:120]
    return events, errors


def _post_json(url: str, token: str, payload: dict, *, timeout: int) -> tuple:
    """POST JSON, return (status, parsed body or text). Never raises on HTTP
    errors -- the caller decides."""
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "X-Inventory-Token": token,
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8", errors="replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", errors="replace")
        status = exc.code
    try:
        return status, json.loads(text)
    except ValueError:
        return status, text


def _run_server_mode(args) -> int:
    """Have the web service run the scan. See the module docstring."""
    import time
    app_url = (args.app_url or "").rstrip("/")
    token = args.api_token or ""
    if not app_url or not token:
        print("ERROR: server mode needs APP_URL and INVENTORY_API_TOKEN",
              file=sys.stderr)
        return 2
    if args.lookback_hours != 24 or args.lineage_lookback_hours:
        _vlog(True, f"server mode: --lookback-hours {args.lookback_hours} / "
                    f"--lineage-lookback-hours {args.lineage_lookback_hours} "
                    f"are local-mode flags; using --server-lookback-days "
                    f"{args.server_lookback_days} and --freight-lookback-days "
                    f"{args.freight_lookback_days}")

    # 1) Mail: POs, weekly reports, Chefs Warehouse. The route holds a
    #    NON-blocking ingest lock and answers 409 when another scan is
    #    running (the laptop task, a "Scan now" click). Wait and retry
    #    rather than skip a whole 6-hour slot.
    payload = {"dry_run": bool(args.dry_run),
               "lookback_days": int(args.server_lookback_days),
               "max_messages": int(args.server_max_messages)}
    #    A dead connection or a gateway error (status 0 / 502 / 503 / 504 --
    #    a deploy in progress, a cold instance, a worker recycled mid-scan)
    #    is retried twice after 60 s: the apply path is idempotent, and
    #    skipping the slot means a 6-hour hole.
    status, body = 0, None
    busy_tries = net_tries = 0
    while True:
        try:
            status, body = _post_json(f"{app_url}/api/email/scan", token,
                                      payload, timeout=600)
        except Exception as exc:  # noqa: BLE001 -- network / timeout
            print(f"ERROR: /api/email/scan: "
                  f"{_redact(str(exc), [token])}", file=sys.stderr)
            status, body = 0, None
        if status == 409 and busy_tries < 3:
            busy_tries += 1
            print(f"email scan busy (409), retrying in 90s "
                  f"(attempt {busy_tries}/3)", file=sys.stderr)
            time.sleep(90)
            continue
        if status in (0, 502, 503, 504) and net_tries < 2:
            net_tries += 1
            print(f"email scan got HTTP {status}, retrying in 60s "
                  f"(retry {net_tries}/2)", file=sys.stderr)
            time.sleep(60)
            continue
        break
    rc = 0
    if status != 200 or not isinstance(body, dict):
        text = body if isinstance(body, str) else json.dumps(body)[:400]
        print(f"ERROR: /api/email/scan HTTP {status}: "
              f"{_redact(str(text)[:400], [token])}", file=sys.stderr)
        rc = 1
    else:
        rep = (body.get("reports") or [{}])[0]
        cw = rep.get("chefs_warehouse") or {}
        print("email-scan: status={s} seen={seen} parsed={p} updated={u} "
              "unchanged={uc} skipped_revs={sk} superseded={sup} "
              "gained={g} canceled_skipped={cs} cw_added={cwa} "
              "cw_updated={cwu} errors={e} mailbox_failures={mf} "
              "po_failures={pf}".format(
                  s=rep.get("status"), seen=rep.get("messages_seen"),
                  p=rep.get("messages_parsed"), u=rep.get("updated"),
                  uc=rep.get("unchanged"),
                  sk=len(rep.get("po_revisions_skipped") or []),
                  sup=len(rep.get("po_revisions_superseded") or []),
                  g=len(rep.get("reparse_gained_skus") or []),
                  cs=len(rep.get("canceled_skipped") or []),
                  cwa=cw.get("added", 0), cwu=cw.get("updated", 0),
                  e=len(rep.get("errors") or []),
                  mf=len(rep.get("mailbox_failures") or []),
                  pf=len(rep.get("po_failures") or [])))
        for k in ("mailbox_failures", "po_failures", "errors", "warnings",
                  "po_revisions_superseded", "reparse_gained_skus",
                  "gained_booked", "gained_absorbed", "po_identical_skipped"):
            for line in (rep.get(k) or [])[:10]:
                print(f"  {k}: {line}")
        # Exit non-zero (Render emails JD) only when the scan itself failed or
        # a whole MAILBOX could not be read. "partial" from a dropped PO, and
        # item-level errors/warnings, are printed above but do not fail the
        # run -- otherwise the alert fires every 6 h for a week over one
        # unmapped SKU and stops meaning anything. Before 2026-10-22 the route
        # never reported mailbox failures at all and this line read a key that
        # did not exist, so it always logged errors=0.
        if rep.get("status") not in (None, "ok", "partial") \
                or rep.get("mailbox_failures"):
            rc = 1
        # ...and when the scan reports a failure it has NOT reported before
        # (a dropped PO, an unmapped item #, a held or unreadable report, a
        # rejected on-hand ...). The service remembers each one by key, so a
        # given problem fails exactly one run instead of every run for the
        # two weeks its email stays in the window.
        new_failures = body.get("new_failures") or rep.get("new_failures") or []
        if new_failures and not args.dry_run:
            print(f"NEW FAILURES: {len(new_failures)} problem(s) seen for the "
                  "first time in this scan:", file=sys.stderr)
            for nf in new_failures[:25]:
                if isinstance(nf, dict):
                    print(f"  - [{nf.get('key')}] {nf.get('message')}",
                          file=sys.stderr)
                else:
                    print(f"  - {nf}", file=sys.stderr)
            rc = 1

    # 2) Lineage freight invoices (actual ship dates). Server-side too, so
    #    the ship-date stamping onto pending POs runs in the same process.
    #    One retry after 60 s: a Graph 5xx inside the route comes back as
    #    200 {"ok": false, "error": "internal error (graph)"} and failed the
    #    10/8 18:00 run. An invoice is re-read for 14 days, so a slot that
    #    still fails loses nothing -- but it still exits 1 so Render alerts.
    fstatus, fbody = 0, None
    for attempt in (1, 2):
        try:
            fstatus, fbody = _post_json(
                f"{app_url}/api/freight/scan", token,
                {"dry_run": bool(args.dry_run),
                 "lookback_days": int(args.freight_lookback_days),
                 "max_messages": 500},
                timeout=600)
        except Exception as exc:  # noqa: BLE001
            print(f"ERROR: /api/freight/scan attempt {attempt}: "
                  f"{_redact(str(exc), [token])}", file=sys.stderr)
            fstatus, fbody = 0, None
        if fstatus == 200 and isinstance(fbody, dict) and fbody.get("ok"):
            break
        if attempt == 1:
            text = fbody if isinstance(fbody, str) else json.dumps(fbody)[:200]
            print(f"freight scan failed (HTTP {fstatus}: "
                  f"{_redact(str(text)[:200], [token])}); retrying in 60s",
                  file=sys.stderr)
            time.sleep(60)
    if fstatus != 200 or not isinstance(fbody, dict) or not fbody.get("ok"):
        text = fbody if isinstance(fbody, str) else json.dumps(fbody)[:400]
        print(f"ERROR: /api/freight/scan HTTP {fstatus}: "
              f"{_redact(str(text)[:400], [token])}", file=sys.stderr)
        rc = 1
    else:
        frep = fbody.get("report") or {}
        print("freight-scan: seen={s} parsed={p} added={a} updated={u} "
              "notes={e}".format(
                  s=frep.get("messages_seen"), p=frep.get("invoices_parsed"),
                  a=frep.get("invoices_added"), u=frep.get("invoices_updated"),
                  e=frep.get("error_count", len(frep.get("errors") or []))))

    # 3) Screenshot warehouses (Houston): the one rep who reports as a picture.
    #    Independent of the two scans above, so it runs even if they failed.
    if args.screenshot_ocr:
        if _run_screenshot_ocr(app_url, token, dry_run=bool(args.dry_run)):
            rc = 1
        # 4) Scanned (image-only) Daily Production sheets, same OCR engine.
        if _run_production_ocr(app_url, token, dry_run=bool(args.dry_run)):
            rc = 1
    return rc


def _run_production_ocr(app_url: str, token: str, *, dry_run: bool) -> int:
    """OCR the image-only production sheets the web service could not read
    (scripts/production_ocr.py). Pre-check first (meta_only): the deps are
    installed and the reader run only when a scanned sheet is waiting. 0 =
    fine, 1 = blocked / failed (the run fails, Render emails JD; the sheet
    stays listed and is retried every run)."""
    import subprocess
    # PRODUCTION_OCR_SELFTEST=1 (cron env): re-read the sheets already stored
    # by OCR, dry run -- proves the on-demand install and the OCR fit this
    # instance without waiting for Gabo's next scan. Changes nothing.
    selftest = os.environ.get("PRODUCTION_OCR_SELFTEST", "").strip() == "1"
    if selftest:
        print("production-ocr: SELF-TEST -- re-reading stored OCR sheets, dry run")
        env = _ocr_env(app_url, token)
        why = _ensure_ocr_deps(env)
        if why:
            print(f"ERROR: production-ocr: {_redact(why, [token])}", file=sys.stderr)
            return 1
        proc = subprocess.run([sys.executable, str(HERE / "production_ocr.py"), "--selftest"],
                              env=env, capture_output=True, text=True, timeout=900)
        for line in (proc.stdout or "").splitlines():
            print(_redact(line, [token]))
        for line in (proc.stderr or "").splitlines()[-20:]:
            print(_redact(line, [token]), file=sys.stderr)
        return 1 if proc.returncode else 0
    try:
        req = urllib.request.Request(
            f"{app_url}/api/production/unreadable?meta_only=1", method="GET",
            headers={"X-Inventory-Token": token})
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: production-ocr: pre-check failed: "
              f"{_redact(str(exc), [token])}", file=sys.stderr)
        return 1
    if not data.get("sheets"):
        print("production-ocr: no scanned sheets waiting")
        return 0
    env = _ocr_env(app_url, token)
    why = _ensure_ocr_deps(env)
    if why:
        print(f"ERROR: production-ocr: {_redact(why, [token])}", file=sys.stderr)
        return 1
    cmd = [sys.executable, str(HERE / "production_ocr.py")]
    if not dry_run:
        cmd.append("--commit")
    try:
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=900)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: production-ocr: reader did not finish: {exc}", file=sys.stderr)
        return 1
    for line in (proc.stdout or "").splitlines():
        print(_redact(line, [token]))
    for line in (proc.stderr or "").splitlines()[-20:]:
        print(_redact(line, [token]), file=sys.stderr)
    return 1 if proc.returncode else 0


# ---------------------------------------------------------------------------
# Screenshot warehouses (Houston) -- OCR off the web service
# ---------------------------------------------------------------------------

SCREENSHOT_WAREHOUSES = ("Houston, TX",)
OCR_REQUIREMENTS = REPO / "requirements-ocr-usf.txt"
OCR_DEPS_DIR = os.environ.get("USF_OCR_DEPS_DIR", "/tmp/usf-ocr-deps")


def _ocr_env(app_url: str, token: str) -> dict:
    env = os.environ.copy()
    env["APP_URL"] = app_url
    env["INVENTORY_API_TOKEN"] = token
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (OCR_DEPS_DIR, str(REPO), env.get("PYTHONPATH", "")) if p)
    return env


def _ensure_ocr_deps(env: dict) -> str:
    """Make rapidocr importable for the OCR subprocess; '' when ready, else
    the reason. Installs into OCR_DEPS_DIR (pip --target) so the cron build
    itself stays OCR-free -- this only happens on a run with a screenshot
    waiting, i.e. about once a week."""
    import subprocess
    probe = [sys.executable, "-c", "import rapidocr, onnxruntime, pypdfium2"]
    if subprocess.run(probe, env=env, capture_output=True).returncode == 0:
        return ""
    print(f"usf-screenshots: installing OCR deps into {OCR_DEPS_DIR} ...")
    try:
        pip = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--quiet",
             "--disable-pip-version-check", "--no-warn-script-location",
             "--target", OCR_DEPS_DIR, "-r", str(OCR_REQUIREMENTS)],
            env=env, capture_output=True, text=True, timeout=900)
    except Exception as exc:  # noqa: BLE001 -- timeout / no pip
        return f"pip install failed: {exc}"
    if pip.returncode != 0:
        return "pip install failed: " + (pip.stderr or pip.stdout)[-600:]
    if subprocess.run(probe, env=env, capture_output=True).returncode != 0:
        return "OCR deps installed but rapidocr still won't import"
    return ""


def _run_screenshot_ocr(app_url: str, token: str, *, dry_run: bool) -> int:
    """Ingest a screenshot warehouse's pending reply. 0 = fine (including
    nothing to do), 1 = blocked or failed (the cron run fails, Render emails
    JD; the reply stays pending and is retried every run).

    The cheap pre-check (meta_only) decides whether anything is waiting; the
    OCR deps are installed and the reader run only when something is."""
    import subprocess
    rc = 0
    # USF_SCREENSHOT_SELFTEST=1 (cron env): re-read the replies already
    # counted, as a DRY RUN -- proves the on-demand install and the OCR fit
    # this instance without waiting for Tom's next reply. Changes nothing.
    selftest = os.environ.get("USF_SCREENSHOT_SELFTEST", "").strip() == "1"
    if selftest:
        dry_run = True
        print("usf-screenshots: SELF-TEST -- re-reading counted replies, dry run")
    for wh in SCREENSHOT_WAREHOUSES:
        q = urllib.parse.urlencode({"warehouse": wh, "lookback_days": 10,
                                    "pending_only": 0 if selftest else 1,
                                    "meta_only": 1})
        try:
            req = urllib.request.Request(
                f"{app_url}/api/email/usf-screenshots?{q}", method="GET",
                headers={"X-Inventory-Token": token})
            with urllib.request.urlopen(req, timeout=180) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as exc:  # noqa: BLE001
            print(f"ERROR: usf-screenshots {wh}: pre-check failed: "
                  f"{_redact(str(exc), [token])}", file=sys.stderr)
            rc = 1
            continue
        if not data.get("ok"):
            print(f"ERROR: usf-screenshots {wh}: {data.get('error')}",
                  file=sys.stderr)
            rc = 1
            continue
        # The route answers ok:true even when a Graph call inside it failed
        # and lists that in "errors". An empty "messages" then does NOT mean
        # nothing is pending -- it means we could not look. Fail the run.
        endpoint_errors = [str(e) for e in (data.get("errors") or [])]
        if endpoint_errors:
            print(f"ERROR: usf-screenshots {wh}: the mailbox could not be "
                  f"read completely ({len(endpoint_errors)} error(s)):",
                  file=sys.stderr)
            for e in endpoint_errors[:10]:
                print(f"  - {_redact(e, [token])}", file=sys.stderr)
            rc = 1
        pending = data.get("messages") or []
        if not pending:
            print(f"usf-screenshots: {wh} nothing pending "
                  f"(last count {data.get('last_count_at')})"
                  + (" -- UNVERIFIED, see errors above" if endpoint_errors else ""))
            continue
        env = _ocr_env(app_url, token)
        if any(m.get("images") for m in pending):
            why = _ensure_ocr_deps(env)
            if why:
                print(f"ERROR: usf-screenshots {wh}: {_redact(why, [token])}",
                      file=sys.stderr)
                rc = 1
                continue
        cmd = [sys.executable, str(HERE / "usf_screenshot_ocr.py"),
               "--warehouse", wh, "--lookback-days", "10"]
        if selftest:
            cmd.append("--all")
        if not dry_run:
            cmd.append("--commit")
        try:
            proc = subprocess.run(cmd, env=env, capture_output=True, text=True,
                                  timeout=900)
        except Exception as exc:  # noqa: BLE001
            print(f"ERROR: usf-screenshots {wh}: reader did not finish: {exc}",
                  file=sys.stderr)
            rc = 1
            continue
        for line in (proc.stdout or "").splitlines():
            print(_redact(line, [token]))
        for line in (proc.stderr or "").splitlines()[-20:]:
            print(_redact(line, [token]), file=sys.stderr)
        if proc.returncode != 0:
            what = "BLOCKED" if proc.returncode == 3 else f"exit {proc.returncode}"
            print(f"ERROR: usf-screenshots {wh}: {what} -- the reply stays "
                  "pending and is retried next run", file=sys.stderr)
            rc = 1
    return rc


def run(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dry-run", action="store_true",
                   help="Run end-to-end but POST with dry_run=true.")
    p.add_argument("--lookback-hours", type=int, default=24,
                   help="How far back to look for new messages (default 24).")
    p.add_argument("--lineage-lookback-hours", type=int, default=0,
                   help="Override --lookback-hours just for Lineage Freight "
                        "messages (their invoices land weeks after ship date, "
                        "and they are rarer than POs so we can afford a "
                        "deeper sweep). 0 = use --lookback-hours.")
    # Env-var override path. When LOOKBACK_HOURS_OVERRIDE is set, it WINS
    # over both the default and the --lookback-hours CLI flag. Useful for
    # one-off backfills (e.g. 90-day catch-up after adding a new mailbox)
    # without having to edit the cron's startCommand. Unset = use --flag.
    p.add_argument("--mailboxes", default=os.environ.get("MAILBOXES", DEFAULT_MAILBOXES),
                   help="Comma-separated list. Default: env MAILBOXES or "
                        "JD@ms.hhbagels.com,info@ms.hhbagels.com")
    p.add_argument("--state", default=os.environ.get(
        "SEEN_STATE_FILE",
        str(REPO / ".cowork_seen_ids.txt"),
    ), help="Seen-IDs state file path. Default ~repo/.cowork_seen_ids.txt or "
            "$SEEN_STATE_FILE.")
    p.add_argument("--app-url", default=os.environ.get("APP_URL", "").rstrip("/"),
                   help="Base URL of the Inventory Tracker web service.")
    p.add_argument("--api-token", default=os.environ.get("INVENTORY_API_TOKEN", ""),
                   help="X-Inventory-Token value. Default $INVENTORY_API_TOKEN.")
    p.add_argument("--graph-creds-file", default="",
                   help="Optional path to a Markdown/text file containing "
                        "MS365_TENANT_ID=, MS365_CLIENT_ID=, MS365_CLIENT_SECRET= "
                        "lines; values override unset env vars.")
    p.add_argument("--verbose", action="store_true")
    p.add_argument("--mode", choices=("server", "local"),
                   default=(os.environ.get("SCAN_MODE", "").strip().lower()
                            or "server"),
                   help="server (default): ask the web service to scan "
                        "(POST /api/email/scan + /api/freight/scan) -- the one "
                        "live ingest path. local: parse mail here via Graph "
                        "and POST /api/email/ingest-events (fallback only). "
                        "Env SCAN_MODE overrides the default.")
    p.add_argument("--server-lookback-days", type=int, default=14,
                   help="server mode: /api/email/scan lookback (default 14, "
                        "same as scripts/trigger_email_scan.py; body-pasted "
                        "weekly reports need the wide window).")
    p.add_argument("--server-max-messages", type=int, default=200,
                   help="server mode: per-mailbox message budget (default 200).")
    p.add_argument("--freight-lookback-days", type=int, default=14,
                   help="server mode: /api/freight/scan lookback by RECEIVED "
                        "date (default 14). A Lineage invoice arrives once; a "
                        "14-day window re-read 4x a day catches it with two "
                        "weeks of retries. A deep backfill is a manual call.")
    p.add_argument("--no-screenshot-ocr", dest="screenshot_ocr",
                   action="store_false",
                   default=(os.environ.get("USF_SCREENSHOT_OCR", "on")
                            .strip().lower() != "off"),
                   help="server mode: skip the Houston buyer-screen OCR step "
                        "(env USF_SCREENSHOT_OCR=off does the same).")
    p.add_argument("--production-ocr-only", action="store_true",
                   help="only the scanned-production-sheet OCR step (the "
                        "10-minute production-ocr cron); exits 0 at once when "
                        "nothing is waiting.")
    args = p.parse_args(argv)

    if args.production_ocr_only:
        app_url = (args.app_url or "").rstrip("/")
        if not app_url or not args.api_token:
            print("ERROR: needs APP_URL and INVENTORY_API_TOKEN", file=sys.stderr)
            return 2
        return _run_production_ocr(app_url, args.api_token, dry_run=bool(args.dry_run))

    if args.mode == "server":
        return _run_server_mode(args)

    secrets_to_redact: list[str] = []

    # ---- creds
    tenant = os.environ.get("MS365_TENANT_ID", "").strip()
    client_id = os.environ.get("MS365_CLIENT_ID", "").strip()
    client_secret = os.environ.get("MS365_CLIENT_SECRET", "").strip()
    if args.graph_creds_file:
        try:
            txt = Path(args.graph_creds_file).read_text(encoding="utf-8")
        except OSError as exc:
            print(f"ERROR: cannot read {args.graph_creds_file}: {exc}", file=sys.stderr)
            return 2
        for line in txt.splitlines():
            line = line.strip()
            if "=" not in line or line.startswith("#"):
                continue
            k, _, v = line.partition("=")
            k = k.strip().lstrip("`")
            v = v.strip().rstrip("`").strip()
            if k == "MS365_TENANT_ID" and not tenant:
                tenant = v
            elif k == "MS365_CLIENT_ID" and not client_id:
                client_id = v
            elif k == "MS365_CLIENT_SECRET" and not client_secret:
                client_secret = v
    _present = {
        "MS365_TENANT_ID": bool(tenant),
        "MS365_CLIENT_ID": bool(client_id),
        "MS365_CLIENT_SECRET": bool(client_secret),
        "APP_URL": bool(args.app_url),
        "INVENTORY_API_TOKEN": bool(args.api_token),
    }
    missing = [name for name, ok in _present.items() if not ok]
    if missing:
        print(f"ERROR: missing creds: {', '.join(missing)}", file=sys.stderr)
        return 2
    secrets_to_redact.extend([client_secret, args.api_token])

    mailboxes = [m.strip() for m in args.mailboxes.split(",") if m.strip()]
    state_path = Path(args.state).expanduser()
    seen_ids = _read_seen_state(state_path)

    # Resolve effective lookback: LOOKBACK_HOURS_OVERRIDE env var beats the
    # CLI flag (the cron's startCommand hardcodes --lookback-hours 24, which
    # we want to be able to override at runtime for one-off backfills).
    lookback_override_raw = os.environ.get("LOOKBACK_HOURS_OVERRIDE", "").strip()
    lookback_hours = args.lookback_hours
    if lookback_override_raw:
        try:
            lookback_hours = int(lookback_override_raw)
            _vlog(args.verbose,
                  f"LOOKBACK_HOURS_OVERRIDE={lookback_override_raw} overrides "
                  f"--lookback-hours {args.lookback_hours}")
        except ValueError:
            _vlog(args.verbose,
                  f"LOOKBACK_HOURS_OVERRIDE={lookback_override_raw!r} is not "
                  f"an integer; keeping --lookback-hours {args.lookback_hours}")

    _vlog(args.verbose, f"seen-set size at start: {len(seen_ids)}")
    _vlog(args.verbose, f"mailboxes: {mailboxes}")
    _vlog(args.verbose, f"lookback: {lookback_hours}h")

    # ---- Graph token
    try:
        token = _graph_token(tenant, client_id, client_secret, verbose=args.verbose)
    except Exception as exc:
        msg = _redact(str(exc), secrets_to_redact)
        print(f"ERROR: Graph token failed: {msg}", file=sys.stderr)
        return 1

    since = datetime.now(timezone.utc) - timedelta(hours=lookback_hours)

    # ---- discover qualifying messages
    qualifying: list[dict] = []   # [{mailbox, id, subject, sender, distributor}]
    mailbox_diag: list[str] = []  # one line per mailbox, always logged
    # Mailboxes that could not be listed at all. The run used to print the
    # error, carry on, and exit 0 ("nothing new") -- a dead mailbox read as a
    # quiet day.
    mailbox_failures: list[str] = []
    # Mailboxes whose listing hit MAX_LIST_PAGES with mail left in the window.
    truncated_mailboxes: list[str] = []
    # --lineage-lookback-hours was parsed and never used: render.yaml passes
    # 2160 believing a 90-day Lineage sweep runs, but every invoice older
    # than --lookback-hours was skipped (and never back-filled). List the
    # deeper window separately and keep only Lineage senders from it.
    lineage_hours = int(getattr(args, "lineage_lookback_hours", 0) or 0)
    lineage_since = (datetime.now(timezone.utc) - timedelta(hours=lineage_hours)
                     if lineage_hours > lookback_hours else None)
    for mb in mailboxes:
        try:
            msgs = _list_recent_messages(token, mb, since, verbose=args.verbose)
            if getattr(msgs, "truncated", False):
                truncated_mailboxes.append(mb)
            msgs = list(msgs)
            if lineage_since is not None:
                seen_mids = {m.get("id") for m in msgs}
                extra = _list_recent_messages(token, mb, lineage_since,
                                              verbose=args.verbose)
                if getattr(extra, "truncated", False):
                    # Best-effort backfill over a long window: say so, but
                    # the primary window above is what must be complete.
                    print(f"WARNING: {mb}: Lineage back-sweep stopped at "
                          f"{MAX_LIST_PAGES} pages; older invoices not read",
                          file=sys.stderr)
                for m in extra:
                    if m.get("id") in seen_mids:
                        continue
                    s_addr = ((m.get("from") or {}).get("emailAddress") or {}).get("address") or ""
                    if _classify(s_addr, m.get("subject") or "") == "Lineage Freight":
                        msgs.append(m)
        except Exception as exc:
            msg = _redact(str(exc), secrets_to_redact)
            # ALWAYS surface mailbox-list failures (not just under --verbose).
            # Silent failures here are why a misconfigured mailbox can sit
            # broken for weeks without anyone noticing.
            err_line = f"list_recent_messages({mb}) failed: {msg}"
            print(f"ERROR: {err_line}", file=sys.stderr)
            mailbox_diag.append(f"{mb}: ERROR ({msg[:120]})")
            mailbox_failures.append(mb)
            continue
        # Count senders we recognise so we can tell "scanner found CW emails
        # but skipped them" from "scanner saw no relevant senders at all".
        by_dist: dict[str, int] = {}
        for m in msgs:
            sender = ((m.get("from") or {}).get("emailAddress") or {}).get("address") or ""
            dist = _classify(sender, m.get("subject") or "")
            if dist:
                by_dist[dist] = by_dist.get(dist, 0) + 1
            elif _lineage_subject_from_unknown_sender(sender, m.get("subject") or ""):
                print(f"WARNING: {mb}: Lineage-looking invoice from unknown "
                      f"sender {sender!r} NOT ingested -- add the domain to "
                      "LINEAGE_DOMAINS if Lineage moved relays",
                      file=sys.stderr)
        diag = (f"{mb}: {len(msgs)} candidate msgs"
                + (f"; matched: " + ", ".join(f"{d}={n}" for d, n in by_dist.items())
                   if by_dist else "; matched: 0 (no tracked senders)"))
        print(diag, file=sys.stderr)
        mailbox_diag.append(diag)
        for m in msgs:
            mid = m.get("id") or ""
            if mid in seen_ids:
                continue
            sender = ((m.get("from") or {}).get("emailAddress") or {}).get("address") or ""
            subject = m.get("subject") or ""
            dist = _classify(sender, subject)
            if not dist:
                continue
            qualifying.append({
                "mailbox": mb,
                "id": mid,
                "subject": subject,
                "sender": sender,
                "distributor": dist,
                # Document identity = when it was SENT (the MIME Date header,
                # which is what /api/email/scan stamps). receivedDateTime is
                # per-mailbox (JD@ and info@ differ) and lags by seconds to
                # minutes, so the two paths disagreed about which copy of a
                # PO was newer.
                # ...but the send time is written by the sender: believe it
                # only while it is plausible against the mailbox's own receive
                # time (email_scanner._trusted_sent_time).
                "received": _plausible_sent(m.get("sentDateTime") or "",
                                            m.get("receivedDateTime") or ""),
                "has_attachments": bool(m.get("hasAttachments", True)),
            })

    if truncated_mailboxes:
        print(f"ERROR: scan truncated: {', '.join(truncated_mailboxes)} stopped "
              f"at the {MAX_LIST_PAGES}-page listing cap with older mail in the "
              "window unread -- shorten --lookback-hours", file=sys.stderr)
    if not qualifying:
        if truncated_mailboxes:
            return 1
        if mailbox_failures:
            print(f"ERROR: could not list {len(mailbox_failures)} mailbox(es): "
                  f"{', '.join(mailbox_failures)} -- nothing was read from them",
                  file=sys.stderr)
            return 1
        print(f"nothing new; seen-set size = {len(seen_ids)}")
        return 0

    # ---- fetch attachments + parse
    events_out: list[dict] = []     # USF + Cheney -> /api/email/ingest-events
    cw_pos_out: list[dict] = []     # Chefs Warehouse -> /api/chefs-warehouse/ingest-pos
    freight_out: list[dict] = []    # Lineage Freight  -> /api/freight/ingest
    error_strs: list[str] = []
    # POs whose PDF parsed cleanly but yielded ZERO events -- i.e. every line
    # was dropped because the ship-to DC or an item code isn't wired up yet.
    # This is the failure mode that hid Houston (305202B2) for two days across
    # five cron runs, and both Chicago DCs for months: the run still exited 0
    # and read "OK" because the only trace was a line in `errors`.
    blocked_pos: list[str] = []
    # Graph message ids that did NOT process cleanly (an attachment list /
    # download / body fetch failed, a parse raised, or a PO was dropped
    # whole). They stay out of the seen-state so the next run retries them;
    # only the rest is marked seen.
    failed_ids: set[str] = set()
    msgs_parsed = 0

    XLSX_CTYPE = ("application/vnd.openxmlformats-officedocument"
                  ".spreadsheetml.sheet")
    for q in qualifying:
        mb, mid, subject, dist, sender = (
            q["mailbox"], q["id"], q["subject"], q["distributor"], q["sender"],
        )
        received_iso = q.get("received", "")
        events_before = len(events_out)
        has_atts = q.get("has_attachments", True)
        try:
            atts = (_list_message_attachments(token, mb, mid, verbose=args.verbose)
                    if has_atts else [])
        except Exception as exc:
            msg = _redact(str(exc), secrets_to_redact)
            error_strs.append(f"{mid[:12]}.. [list-att]: {msg}")
            failed_ids.add(mid)
            continue

        # Lineage Freight attachments are .zip files containing one or
        # more PDFs. Everything else (USF/Cheney/CW) is a direct PDF.
        wanted_zip = (dist == "Lineage Freight")
        any_pdf = False
        for a in atts:
            name = (a.get("name") or "").lower()
            ctype = (a.get("contentType") or "").lower()
            is_pdf = name.endswith(".pdf") or ctype == "application/pdf"
            is_zip = (wanted_zip and
                      (name.endswith(".zip") or ctype in ("application/zip",
                                                          "application/x-zip-compressed")))
            is_xlsx = name.endswith(".xlsx") or ctype == XLSX_CTYPE
            if not (is_pdf or is_zip or is_xlsx):
                continue
            any_pdf = True
            try:
                pdf_bytes = _fetch_attachment_bytes(
                    token, mb, mid, a.get("id") or "", verbose=args.verbose,
                )
            except Exception as exc:
                msg = _redact(str(exc), secrets_to_redact)
                error_strs.append(f"{mid[:12]}.. [fetch-att]: {msg}")
                failed_ids.add(mid)
                continue
            try:
                if is_xlsx:
                    if dist == "Cheney Brothers":
                        # Cheney per-facility inventory & usage .xlsx — warehouse
                        # comes from the filename (RVB/Ocala/PuntaGorda). Emits
                        # on_hand event dicts directly (not dataclasses).
                        c_events, c_errors = _cheney_inventory_report_to_events(
                            pdf_bytes, a.get("name") or "", mid, subject)
                        for e in c_events:
                            events_out.append(e)
                        for er in c_errors:
                            error_strs.append(f"{mid[:12]}.. [Cheney inv]: {er}")
                    else:
                        # US Foods inventory & usage report (.xlsx). Try the report
                        # parser first; fall back to the older worksheet parser.
                        events, errors = _usfoods_inventory_report_to_events(
                            "", "", sender, mid, subject, xlsx=pdf_bytes)
                        if not events and not errors:
                            events, errors = _inventory_worksheet_to_events(
                                pdf_bytes, sender, mid, subject)
                        for e in events:
                            events_out.append(asdict(e))
                        for er in errors:
                            error_strs.append(f"{mid[:12]}.. [{dist}]: {er}")
                elif dist == "US Foods":
                    events, errors = _usfoods_po_to_events(
                        pdf_bytes, dist, mid, subject,
                        received_at=received_iso, sender=sender)
                    for e in events:
                        events_out.append(asdict(e))
                    for er in errors:
                        error_strs.append(f"{mid[:12]}.. [{dist}]: {er}")
                    if errors and not events:
                        blocked_pos.append(f"{dist} | {subject} | {errors[0]}")
                        failed_ids.add(mid)
                elif dist == "Cheney Brothers":
                    events, errors = _cheney_po_to_events(
                        pdf_bytes, dist, mid, subject,
                        received_at=received_iso, sender=sender)
                    for e in events:
                        events_out.append(asdict(e))
                    for er in errors:
                        error_strs.append(f"{mid[:12]}.. [{dist}]: {er}")
                    if errors and not events:
                        blocked_pos.append(f"{dist} | {subject} | {errors[0]}")
                        failed_ids.add(mid)
                elif dist == "Chefs Warehouse":
                    record, errors = _chefs_warehouse_po_to_record(
                        pdf_bytes, mid, subject)
                    if record is not None:
                        cw_pos_out.append(record)
                    for er in errors:
                        error_strs.append(f"{mid[:12]}.. [{dist}]: {er}")
                elif dist == "Lineage Freight":
                    # Unzip and parse each PDF inside.
                    import io as _io
                    import zipfile as _zipfile
                    from dataclasses import asdict as _asdict
                    pdfs: list[tuple[str, bytes]] = []
                    if is_zip:
                        try:
                            zf = _zipfile.ZipFile(_io.BytesIO(pdf_bytes))
                            for info in zf.infolist():
                                if info.filename.lower().endswith(".pdf"):
                                    pdfs.append((info.filename, zf.read(info.filename)))
                        except _zipfile.BadZipFile as exc:
                            error_strs.append(
                                f"{mid[:12]}.. [Lineage]: bad zip: {exc}")
                            pdfs = []
                    else:
                        # Some Lineage messages arrive with a single PDF
                        # directly attached. Accept that too.
                        pdfs = [(a.get("name") or "invoice.pdf", pdf_bytes)]
                    for fname, pb in pdfs:
                        try:
                            inv = parse_freight_pdf(
                                pb, pdf_filename=fname,
                                source_message_id=mid, source_subject=subject)
                        except Exception as exc:
                            error_strs.append(
                                f"{mid[:12]}.. [Lineage/{fname}]: parse failed: {exc}")
                            failed_ids.add(mid)
                            continue
                        if inv is None:
                            error_strs.append(
                                f"{mid[:12]}.. [Lineage/{fname}]: not a freight invoice")
                            continue
                        freight_out.append(_asdict(inv))
                else:
                    error_strs.append(
                        f"{mid[:12]}.. [{dist}]: no parser for distributor")
            except Exception as exc:
                msg = _redact(str(exc), secrets_to_redact)
                error_strs.append(f"{mid[:12]}.. [parse]: {msg}")
                failed_ids.add(mid)
                continue
        # US Foods inventory & usage report pasted into the message body
        # (Zebulon): no PDF/xlsx attachment carries it. When the attachments
        # produced no events for a US Foods message, fetch the body and parse
        # the inline table.
        if dist == "US Foods" and len(events_out) == events_before:
            try:
                html_body, text_body = _fetch_message_body(
                    token, mb, mid, verbose=args.verbose)
            except Exception as exc:
                html_body, text_body = "", ""
                error_strs.append(
                    f"{mid[:12]}.. [body-fetch]: "
                    f"{_redact(str(exc), secrets_to_redact)}")
                failed_ids.add(mid)
            if html_body or text_body:
                b_events, b_errs = _usfoods_inventory_report_to_events(
                    html_body, text_body, sender, mid, subject)
                for e in b_events:
                    events_out.append(asdict(e))
                for er in b_errs:
                    error_strs.append(f"{mid[:12]}.. [{dist}]: {er}")

        # Stamp the count "as of" date (this report email's received date)
        # onto on_hand / usage_rate events produced for THIS message, so the
        # apply path records last_count_at as the true count date rather than
        # the ingest time -- matching the server-side scan's behavior.
        # source_received_at too: the apply path dates a count by it when
        # count_date is empty, and refuses a count that has neither.
        if received_iso:
            for _d in events_out[events_before:]:
                if _d.get("event_type") in ("on_hand", "usage_rate"):
                    if not _d.get("count_date"):
                        _d["count_date"] = received_iso
                    if not _d.get("source_received_at"):
                        _d["source_received_at"] = received_iso

        if any_pdf or len(events_out) > events_before:
            msgs_parsed += 1
        elif has_atts:
            error_strs.append(
                f"{mid[:12]}.. [{dist}]: no PDF/xlsx/zip attachment found")
        # (No attachments and no pasted report: rep chatter on the thread --
        # nothing to read, nothing to report.)

    # ---- POST events (USF + Cheney) to /api/email/ingest-events
    rep0: dict = {}
    rep_status = "ok"
    rep_updated = 0
    rep_errors = 0

    if events_out or not cw_pos_out:
        # Always POST events when we have any; also POST an empty batch
        # when there were no events AND no CW POs so the upstream "no
        # new mail" path stays unchanged.
        payload = {
            "dry_run": bool(args.dry_run),
            "source": "cowork-routine/graph-direct",
            "messages_seen": len(qualifying),
            "messages_parsed": msgs_parsed,
            "errors": error_strs,
            "events": events_out,
        }
        try:
            status, body = _post_ingest(args.app_url, args.api_token, payload,
                                        verbose=args.verbose)
        except Exception as exc:
            msg = _redact(str(exc), secrets_to_redact)
            print(f"ERROR: POST failed: {msg}", file=sys.stderr)
            return 1
        if status != 200 or not isinstance(body, dict):
            body_text = body if isinstance(body, str) else json.dumps(body)[:400]
            body_text = _redact(body_text, secrets_to_redact)
            print(f"ERROR: ingest-events HTTP {status}: {body_text}", file=sys.stderr)
            return 1
        reports = body.get("reports") or []
        rep0 = reports[0] if reports else {}
        rep_status = rep0.get("status") or "unknown"
        rep_updated = rep0.get("updated") or 0
        rep_errors  = len(rep0.get("error") and [rep0["error"]] or []) + len(error_strs)

    # ---- POST CW POs to /api/chefs-warehouse/ingest-pos
    cw_report: dict = {}
    if cw_pos_out:
        cw_payload = {
            "dry_run": bool(args.dry_run),
            "source": "cowork-routine/graph-direct",
            "cw_pos": cw_pos_out,
        }
        try:
            cw_status, cw_body = _post_ingest(
                args.app_url, args.api_token, cw_payload,
                path="/api/chefs-warehouse/ingest-pos",
                verbose=args.verbose,
            )
        except Exception as exc:
            msg = _redact(str(exc), secrets_to_redact)
            print(f"ERROR: CW POST failed: {msg}", file=sys.stderr)
            return 1
        if cw_status != 200 or not isinstance(cw_body, dict):
            body_text = (cw_body if isinstance(cw_body, str)
                         else json.dumps(cw_body)[:400])
            body_text = _redact(body_text, secrets_to_redact)
            print(f"ERROR: chefs-warehouse/ingest-pos HTTP {cw_status}: {body_text}",
                  file=sys.stderr)
            return 1
        cw_report = (cw_body or {}).get("report") or {}

    # ---- POST freight invoices (Lineage) to /api/freight/ingest
    freight_report: dict = {}
    if freight_out:
        fr_payload = {
            "dry_run": bool(args.dry_run),
            "source": "cowork-routine/graph-direct",
            "invoices": freight_out,
        }
        try:
            fr_status, fr_body = _post_ingest(
                args.app_url, args.api_token, fr_payload,
                path="/api/freight/ingest",
                verbose=args.verbose,
            )
        except Exception as exc:
            msg = _redact(str(exc), secrets_to_redact)
            print(f"ERROR: Freight POST failed: {msg}", file=sys.stderr)
            return 1
        if fr_status != 200 or not isinstance(fr_body, dict):
            body_text = (fr_body if isinstance(fr_body, str)
                         else json.dumps(fr_body)[:400])
            body_text = _redact(body_text, secrets_to_redact)
            print(f"ERROR: freight/ingest HTTP {fr_status}: {body_text}",
                  file=sys.stderr)
            return 1
        freight_report = (fr_body or {}).get("report") or {}

    # ---- update seen-IDs only on real success (skip on dry-run)
    if not args.dry_run and rep_status in ("ok", "not_configured"):
        try:
            _write_seen_state(state_path, [q["id"] for q in qualifying
                                           if q["id"] not in failed_ids])
        except OSError as exc:
            _vlog(args.verbose, f"failed to update seen-state: {exc}")

    new_seen_size = len(_read_seen_state(state_path))
    # Show the full ingest breakdown so the summary is self-explanatory.
    # The previous (fetched / added / updated) line was misleading: when
    # every PO matched an existing record, the line read "8 fetched / 0
    # added / 0 updated" and looked like the apply path was dropping
    # everything on the floor — when it was actually counting them as
    # "unchanged" (right behaviour, just invisible).
    cw_summary = ""
    if cw_pos_out:
        unchanged = cw_report.get("unchanged", 0)
        skipped_cancel = cw_report.get("skipped_canceled", 0)
        skipped_inval = cw_report.get("skipped_invalid", 0)
        parts = [
            f"{cw_report.get('fetched', 0)} fetched",
            f"{cw_report.get('added', 0)} added",
            f"{cw_report.get('updated', 0)} updated",
            f"{unchanged} unchanged",
        ]
        if skipped_cancel:
            parts.append(f"{skipped_cancel} canceled-skipped")
        if skipped_inval:
            parts.append(f"{skipped_inval} invalid-skipped")
        cw_summary = "; CW: " + " / ".join(parts)
    freight_summary = ""
    if freight_out:
        fparts = [
            f"{freight_report.get('added', 0)} added",
            f"{freight_report.get('updated', 0)} updated",
            f"{freight_report.get('skipped', 0)} skipped",
            f"total now {freight_report.get('total_after', 0)}",
        ]
        freight_summary = "; FREIGHT: " + " / ".join(fparts)
    print(
        f"ingest-events {'DRY ' if args.dry_run else ''}OK: "
        f"{msgs_parsed} parsed, {len(events_out)} events, "
        f"{len(cw_pos_out)} cw_pos, {len(freight_out)} freight, "
        f"{rep_errors} errors; status={rep_status}; updated={rep_updated}; "
        f"seen-set now {new_seen_size}{cw_summary}{freight_summary}"
    )
    if args.verbose:
        _vlog(True, "report (full):")
        _vlog(True, json.dumps(rep0, indent=2))
        if cw_report:
            _vlog(True, "CW report:")
            _vlog(True, json.dumps(cw_report, indent=2))

    # A PO PDF that parses but emits no events is a wiring gap, not a blip:
    # the order is real, it is sitting in the inbox, and on_order will stay
    # wrong until someone adds the DC or item code. Fail the run so it is
    # visible outside the log tail. Everything successfully parsed has already
    # been applied by this point; the dropped PO's message was kept OUT of the
    # seen-state (failed_ids), so the next run re-reads it, and the apply path
    # is idempotent for the rest.
    if blocked_pos:
        print(
            f"PO DROPPED: {len(blocked_pos)} purchase order(s) parsed but "
            f"produced no events -- on_order is understated until wired up:",
            file=sys.stderr,
        )
        for b in blocked_pos:
            print(f"  - {b}", file=sys.stderr)
        return 2
    # Anything that means "this run did not read or apply everything" fails
    # it: a mailbox that would not list, an attachment/body that would not
    # download, or an apply report that is not ok.
    fetch_failures = [e for e in error_strs
                      if "[list-att]" in e or "[fetch-att]" in e
                      or "[body-fetch]" in e]
    if (mailbox_failures or fetch_failures or truncated_mailboxes
            or rep_status not in ("ok", "partial")):
        if mailbox_failures:
            print(f"ERROR: could not list mailbox(es): "
                  f"{', '.join(mailbox_failures)}", file=sys.stderr)
        for e in fetch_failures[:10]:
            print(f"ERROR: {_redact(e, secrets_to_redact)}", file=sys.stderr)
        if rep_status not in ("ok", "partial"):
            print(f"ERROR: ingest-events status={rep_status}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(run())
