#!/usr/bin/env python3
"""Off-box watchdog -- the `external-watchdog` Render cron (every 30 min).

The hourly watchdog, the scheduler heartbeat and the hourly backup all run
on the web service's in-process scheduler (scheduler.py). If that scheduler
-- or the whole service -- stops, nothing inside it can say so. This runs in
its own Render cron service and asks from outside:

    1. GET /readyz              (open)  data dir, inventory, scheduler
                                        heartbeat, data lock, disk
    2. GET /api/feeds/health    (token) is the scheduler heartbeat, the
                                        watchdog or the backup stale?

On a problem it asks the app to email ALERT_EMAIL_TO through
POST /api/email/send (idempotency key per UTC day + problem set, so the same
problems mail once a day, not every 30 minutes) and EXITS 1 -- Render emails
the owner about a failed cron run, which is the alert that still works when
the app cannot send anything at all.

Environment:
    APP_URL               default https://bagel-inventory.onrender.com
    INVENTORY_API_TOKEN   sent as X-Inventory-Token (read + send scope)
    ALERT_EMAIL_TO        comma-separated, default jd@hhbagels.com
    EXTERNAL_WATCHDOG_EMAIL=off   never try the email (exit status only)

Exit status: 0 healthy; 1 a problem (or the app did not answer);
2 not configured. Standard library only.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

DEFAULT_APP_URL = "https://bagel-inventory.onrender.com"
TIMEOUT_S = 30
# Feeds whose staleness means the in-process machinery itself has stopped.
WATCHED_FEEDS = ("scheduler", "watchdog", "backup")
# /readyz reasons that are a moment's contention, not an outage: a scan
# holding the data lock for a few seconds, the first minutes after a deploy.
TRANSIENT_REASONS = ("data_lock_busy",)


def _call(method: str, url: str, token: str = "", body: dict | None = None,
          opener=urllib.request.urlopen):
    """(status, parsed JSON or None). status 0 = no answer at all."""
    headers = {"Accept": "application/json"}
    data = None
    if token:
        headers["X-Inventory-Token"] = token
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with opener(req, timeout=TIMEOUT_S) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            raw = exc.read()
        except Exception:  # noqa: BLE001
            raw = b""
    except Exception as exc:  # noqa: BLE001 -- refused, DNS, timeout, TLS
        print(f"[external-watchdog] {method} {url}: no answer "
              f"({type(exc).__name__}: {exc})", file=sys.stderr)
        return 0, None
    try:
        return status, json.loads(raw.decode("utf-8", "replace")) if raw else None
    except ValueError:
        return status, None


def find_problems(ready_status: int, ready: dict | None,
                  feeds_status: int, feeds: dict | None) -> list:
    """Human-readable problems from the two answers. Pure, for tests."""
    out = []
    if ready_status == 0:
        return ["The web service did not answer /readyz at all (down, "
                "restarting or unreachable)."]
    if not isinstance(ready, dict):
        out.append(f"/readyz answered HTTP {ready_status} without JSON.")
    elif not ready.get("ok"):
        reasons = [r for r in (ready.get("reasons") or [])
                   if r not in TRANSIENT_REASONS]
        if reasons:
            out.append("/readyz is not ready: " + ", ".join(map(str, reasons)))
    if feeds_status == 0:
        out.append("/api/feeds/health did not answer.")
    elif not (200 <= feeds_status < 300) or not isinstance(feeds, dict):
        out.append(f"/api/feeds/health answered HTTP {feeds_status}.")
    else:
        fmap = feeds.get("feeds") or {}
        for name in WATCHED_FEEDS:
            f = fmap.get(name)
            if f is None:
                if name != "watchdog":       # the watchdog only appears once it ran
                    out.append(f"Feed '{name}' has never reported.")
                continue
            if f.get("stale"):
                out.append(f"Feed '{name}' is stale (last success "
                           f"{f.get('last_ok') or 'never'}).")
    return out


def _send_alert(base: str, token: str, problems: list, now: datetime,
                opener=urllib.request.urlopen) -> str:
    to = [a.strip() for a in (os.environ.get("ALERT_EMAIL_TO")
                              or "jd@hhbagels.com").split(",") if a.strip()]
    digest = hashlib.sha1("\n".join(sorted(problems)).encode()).hexdigest()[:12]
    body = {
        "to": to,
        "subject": "Inventory Tracker: the in-app scheduler or watchdog needs a look",
        "body": ("The off-box check (Render cron external-watchdog) found:\n\n"
                 + "\n".join("- " + p for p in problems)
                 + f"\n\nChecked {now:%Y-%m-%d %H:%M} UTC against {base}.\n"
                   "The in-app watchdog cannot report these itself. Check the "
                   "Render dashboard (logs, recent deploys) for bagel-inventory."),
        "idempotency_key": f"external-watchdog-{now:%Y-%m-%d}-{digest}",
    }
    status, res = _call("POST", base + "/api/email/send", token, body, opener)
    if 200 <= status < 300 and isinstance(res, dict) and res.get("ok"):
        return "duplicate (already sent today)" if res.get("duplicate") else "sent"
    return f"not sent (HTTP {status})"


def main(argv=None, opener=urllib.request.urlopen, now=None) -> int:
    base = (os.environ.get("APP_URL") or DEFAULT_APP_URL).rstrip("/")
    token = (os.environ.get("INVENTORY_API_TOKEN") or "").strip()
    if not token:
        print("[external-watchdog] INVENTORY_API_TOKEN is not set", file=sys.stderr)
        return 2
    now = now or datetime.now(timezone.utc)
    rs, ready = _call("GET", base + "/readyz", opener=opener)
    if rs == 0:
        print("[external-watchdog] FAIL: the web service is not answering "
              f"{base}/readyz -- it is down or restarting. No email can be sent "
              "through it; Render's failed-run email is the alert.", file=sys.stderr)
        return 1
    fs, feeds = _call("GET", base + "/api/feeds/health", token, opener=opener)
    problems = find_problems(rs, ready, fs, feeds)
    if not problems:
        print(f"[external-watchdog] ok ({base})")
        return 0
    for p in problems:
        print(f"[external-watchdog] PROBLEM: {p}", file=sys.stderr)
    if (os.environ.get("EXTERNAL_WATCHDOG_EMAIL", "on").strip().lower()
            not in {"off", "0", "false", "no"}):
        print(f"[external-watchdog] alert email: "
              f"{_send_alert(base, token, problems, now, opener)}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
