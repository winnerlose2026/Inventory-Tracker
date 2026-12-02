"""Microsoft Graph change-notification subscriptions for Daily Production.

The 6-hour Render cron pulls the mailbox on a schedule. That's fine for
backfill but means a Daily Production email can sit unprocessed for hours.
This module lets the app subscribe to Graph "new message" notifications so
each Daily Production sheet is parsed seconds after it lands in the inbox.

Flow
----
1. ``create_subscriptions()`` POSTs to ``/subscriptions`` for every mailbox
   in ``MS365_USER``. Graph immediately calls our webhook with a
   ``validationToken`` to confirm the endpoint is live; the webhook returns
   the token verbatim. Each subscription's ID + expiration is recorded in
   ``data/graph_subscriptions.json``.
2. When a new message arrives, Graph POSTs a notification to our webhook.
   The webhook fetches the message via Graph, qualifies it (sender on
   ``hhbagels.com`` + subject contains "Daily Production"), pulls the first
   PDF attachment, and ingests it through the existing
   ``/api/production/ingest`` parse path. A message from a distributor or a
   covering rep instead triggers a debounced mailbox scan (see
   blueprints/webhooks.py, ``SCAN_ON_NOTIFY``).
3. Mail subscriptions cap at ~70 hours, so ``renew_subscriptions()`` PATCHes
   each one with a fresh ``expirationDateTime``. A Render cron calls the
   renew endpoint daily; if the subscription is gone, we recreate it.

Env vars
--------
``MS365_TENANT_ID`` / ``MS365_CLIENT_ID`` / ``MS365_CLIENT_SECRET`` —
    same Entra app already used by the email scanner. The app registration
    needs ``Mail.Read`` (application) **already granted**, which it has.
``MS365_USER`` —
    comma-separated UPN list (mailboxes to watch).
``MS365_FOLDER`` / ``MS365_SCAN_ALL_FOLDERS`` —
    same meaning as for the scan: by default the subscription watches every
    folder (``users/{u}/messages``; Sent/Drafts/Deleted/Junk/Outbox are
    dropped per notification). A folder override (display name or id) is
    resolved to its id.
``GRAPH_SUB_LIFECYCLE`` —
    ``on`` (default): subscriptions carry a ``lifecycleNotificationUrl`` at
    ``/webhooks/graph/lifecycle`` (handled by handle_lifecycle_notification).
    The route MUST answer the validationToken handshake or Graph refuses the
    create; ``off`` drops the URL.
``GRAPH_WEBHOOK_BASE`` —
    public HTTPS base URL of the Render service, e.g.
    ``https://bagel-inventory.onrender.com``. Used to compose the
    notification URL Graph will POST to.
``GRAPH_SUB_CLIENT_STATE`` —
    arbitrary secret string. Graph echoes this back on every notification
    so we can confirm the call is genuinely from our subscription. Treat
    it like a token — set it via Render env, don't commit it.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from .email_scanner import EmailInboxClient, GRAPH_BASE


# Mail change-notification subscriptions max out at 4230 minutes (~70.5h).
# We renew well before that — 68h asked, daily cron PATCHes back up to 68h.
SUBSCRIPTION_LIFETIME_HOURS = 68


def _log_exc_gs(exc, ctx=""):
    """Log the full exception to the server log so its text never flows into
    an HTTP response (CodeQL py/stack-trace-exposure). Returns None on purpose."""
    import sys as _sys
    import traceback as _tb
    label = "[graph_subscriptions " + ctx + "]" if ctx else "[graph_subscriptions]"
    print(f"{label} {type(exc).__name__}: {exc}\n{_tb.format_exc()}", file=_sys.stderr)

# Where we persist subscription metadata. Lives alongside inventory.json
# on the Render persistent disk so it survives cold starts.
_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
_STATE_FILE = _DATA_DIR / "graph_subscriptions.json"


# --------------------------------------------------------------------------- #
# State persistence
# --------------------------------------------------------------------------- #

def _load_state() -> dict:
    """The subscription state, read through inventory_tracker._read_json (so a
    torn file is recovered from its .bak).

    A state file that EXISTS but will not parse used to be swallowed here and
    read as "no subscriptions"; the next _save_state then wrote that empty
    state over it with a non-atomic write_text -- the same pattern that
    blanked inventory.json on 2026-09-17. Now an unreadable file is reported:
    the returned state is empty but carries ``state_error``, which renew
    records (and which makes it recreate every subscription).
    """
    import inventory_tracker as _it
    empty = {"subscriptions": []}
    try:
        st = _it._read_json(_STATE_FILE, empty)
    except Exception as exc:  # noqa: BLE001 -- DataFileCorrupt and friends
        _log_exc_gs(exc, "load_state")
        return {"subscriptions": [],
                "state_error": "subscription state file was unreadable "
                               f"({type(exc).__name__}); subscriptions unknown"}
    if not isinstance(st, dict):
        return {"subscriptions": [],
                "state_error": "subscription state file did not hold an object"}
    if not isinstance(st.get("subscriptions"), list):
        st["subscriptions"] = []
    return st


def _save_state(state: dict) -> None:
    """Atomic write (temp file + os.replace, previous copy kept as .bak) via
    inventory_tracker._write_json."""
    import inventory_tracker as _it
    _STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    state = {k: v for k, v in (state or {}).items() if k != "state_error"}
    _it._write_json(_STATE_FILE, state)


def _update_state(fn) -> dict:
    """Load -> fn(state) -> save under data_lock. Network work happens BEFORE
    this is called; the background notification worker and the daily renew
    both write this file, and a plain load/save let one erase the other."""
    from inventory_tracker import data_lock
    with data_lock():
        state = _load_state()
        # An unreadable file is about to be replaced by what we know now:
        # keep the fact that it was lost on the record.
        err = state.pop("state_error", "")
        if err:
            state["last_state_error"] = err
            state["last_state_error_at"] = datetime.now(timezone.utc).isoformat()
        fn(state)
        _save_state(state)
    return state


def record_notification_event(*, error: str = "") -> None:
    """Stamp the last notification time (and the last error, if any) so
    /api/scan/health can show whether real-time ingest is alive. It had been
    silently dead since 2026-06-10 with nothing reporting it."""
    now = datetime.now(timezone.utc).isoformat()

    def _apply(st):
        st["last_notification_at"] = now
        if error:
            st["last_error"] = error[:300]
            st["last_error_at"] = now
    try:
        _update_state(_apply)
    except Exception as exc:  # noqa: BLE001 -- observability must never break ingest
        _log_exc_gs(exc, "record_notification_event")


def subscription_health(now: Optional[datetime] = None) -> dict:
    """Production subscription status for /api/scan/health."""
    now = now or datetime.now(timezone.utc)
    st = _load_state()
    subs = []
    for s in st.get("subscriptions") or []:
        exp = s.get("expiration_date_time") or ""
        expired = True
        try:
            expired = datetime.fromisoformat(exp.replace("Z", "+00:00")) <= now
        except ValueError:
            pass
        subs.append({"id": s.get("id"), "user": s.get("user"),
                     "expiration_date_time": exp, "expired": expired,
                     "renewed_at": s.get("renewed_at") or s.get("created_at") or ""})
    return {
        "subscriptions": subs,
        "active": any(not x["expired"] for x in subs),
        "last_notification_at": st.get("last_notification_at") or "",
        "last_error": st.get("last_error") or "",
        "last_error_at": st.get("last_error_at") or "",
        "last_renew_error": st.get("last_renew_error") or "",
        # The state file could not be read (now, or at the last renew).
        "state_error": st.get("state_error") or st.get("last_state_error") or "",
    }


def list_subscriptions() -> list[dict]:
    """Return the locally-tracked subscription records (id, user, expiry)."""
    return list(_load_state().get("subscriptions") or [])


# --------------------------------------------------------------------------- #
# Graph helpers
# --------------------------------------------------------------------------- #

def _graph_request(
    method: str,
    url: str,
    token: str,
    body: Optional[dict] = None,
) -> dict:
    """Issue an authenticated Graph request and return parsed JSON.

    Surfaces the Graph error code + message on failure so 401/403/404 are
    distinguishable from token failures.
    """
    data = None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    _host = (urllib.parse.urlparse(url).hostname or "").lower()
    if _host not in ("graph.microsoft.com", "login.microsoftonline.com"):
        raise ValueError("refusing outbound request to untrusted host")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            if not raw:
                return {}
            return json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body_text = ""
        try:
            body_text = exc.read().decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(
            f"Graph {method} {url} failed: {exc.code} {exc.reason}: "
            f"{body_text[:500]}"
        ) from exc


def _users() -> list[str]:
    raw = os.environ.get("MS365_USER", "")
    return [u.strip() for u in raw.split(",") if u.strip()]


def _folder() -> str:
    return os.environ.get("MS365_FOLDER", "Inbox")


def _webhook_base() -> str:
    base = (os.environ.get("GRAPH_WEBHOOK_BASE") or "").strip().rstrip("/")
    if not base:
        raise RuntimeError(
            "GRAPH_WEBHOOK_BASE is not set. Set it to the public HTTPS URL "
            "of this Render service, e.g. https://bagel-inventory.onrender.com"
        )
    if not base.startswith("https://"):
        raise RuntimeError(
            f"GRAPH_WEBHOOK_BASE must start with https:// (got {base!r}). "
            "Graph rejects http and self-signed certs."
        )
    return base


def _webhook_url() -> str:
    return f"{_webhook_base()}/webhooks/graph/notifications"


# Graph POSTs subscription lifecycle events here (reauthorizationRequired,
# subscriptionRemoved, missed). Without it a subscription Graph drops or
# throttles simply goes quiet until the next daily renew notices.
LIFECYCLE_PATH = "/webhooks/graph/lifecycle"


def _lifecycle_enabled() -> bool:
    return (os.environ.get("GRAPH_SUB_LIFECYCLE", "on").strip().lower()
            not in ("off", "0", "false", "no"))


def _lifecycle_url() -> Optional[str]:
    return f"{_webhook_base()}{LIFECYCLE_PATH}" if _lifecycle_enabled() else None


def _client_state() -> str:
    cs = (os.environ.get("GRAPH_SUB_CLIENT_STATE") or "").strip()
    if not cs:
        raise RuntimeError(
            "GRAPH_SUB_CLIENT_STATE is not set. Pick a secret string "
            "(treated like a token) and set it via Render env vars."
        )
    return cs


def _expiration_iso(hours: int = SUBSCRIPTION_LIFETIME_HOURS) -> str:
    when = datetime.now(timezone.utc) + timedelta(hours=hours)
    # Graph wants 8601 with Z, no microseconds.
    return when.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _resource_for(user: str, token: Optional[str] = None) -> str:
    """The Graph resource to watch for one mailbox -- the same scope the
    mailbox scan reads.

    All-folder scanning (the default): ``users/{u}/messages``, so mail an
    Outlook rule files into a subfolder still notifies (an Inbox-only
    subscription never saw it). Notifications from Sent / Drafts / Junk /
    Deleted are dropped in handle_notification. Single-folder mode
    (MS365_FOLDER set, or MS365_SCAN_ALL_FOLDERS=off): that folder, with a
    display name resolved to its id (needs ``token``).
    """
    from .email_scanner import _scan_all_folders_enabled, resolve_mail_folder
    if _scan_all_folders_enabled():
        return f"users/{user}/messages"
    name = _folder()
    if token is not None:
        name = resolve_mail_folder(
            name, user,
            lambda url: _graph_request("GET", url, token))
    folder = name.replace("'", "''")
    return f"users/{user}/mailFolders('{folder}')/messages"


def _subscription_body(resource: str, expiration: str) -> dict:
    body = {
        "changeType": "created",
        "notificationUrl": _webhook_url(),
        "resource": resource,
        "expirationDateTime": expiration,
        "clientState": _client_state(),
    }
    lc = _lifecycle_url()
    if lc:
        body["lifecycleNotificationUrl"] = lc
    return body


def _create_one(user: str, token: str, expiration: str,
                resource: Optional[str] = None, **extra) -> dict:
    """POST one subscription; returns the local record. Raises on failure."""
    body = _subscription_body(resource or _resource_for(user, token), expiration)
    created = _graph_request("POST", f"{GRAPH_BASE}/subscriptions", token,
                             body=body)
    rec = {
        "id": created.get("id"),
        "user": user,
        "resource": created.get("resource") or body["resource"],
        "expiration_date_time": created.get("expirationDateTime"),
        "notification_url": body["notificationUrl"],
        "lifecycle_notification_url": body.get("lifecycleNotificationUrl") or "",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    rec.update(extra)
    return rec


def _delete_quiet(sub_id: str, token: str, ctx: str) -> None:
    """DELETE a subscription we are replacing; 404 / any failure is logged
    only (it expires on its own within ~70 h at worst)."""
    if not sub_id:
        return
    try:
        _graph_request("DELETE",
                       f"{GRAPH_BASE}/subscriptions/{urllib.parse.quote(sub_id)}",
                       token)
    except Exception as exc:  # noqa: BLE001
        _log_exc_gs(exc, ctx)


def _merge_subscriptions(st: dict, updates: dict) -> None:
    """Apply per-mailbox results to the FRESHLY loaded state (inside
    _update_state's lock): ``updates`` maps user -> record (None = drop).
    Mailboxes this call did not touch keep whatever is on file now -- a
    concurrent create / delete / lifecycle recreate is not overwritten by a
    snapshot taken before our Graph calls."""
    by_user = {s.get("user"): s for s in st.get("subscriptions") or []}
    for user, rec in updates.items():
        if rec is None:
            by_user.pop(user, None)
        else:
            by_user[user] = rec
    st["subscriptions"] = list(by_user.values())


def _needs_migration(sub: dict, resource: str) -> bool:
    """A tracked subscription created with an older shape (Inbox-only
    resource, no lifecycle URL). Graph can't PATCH either field, so it is
    replaced. Records without a stored resource are left alone."""
    have = (sub.get("resource") or "").strip()
    if not have:
        return False
    if have.lower() != resource.lower():
        return True
    want_lc = _lifecycle_url() or ""
    return (sub.get("lifecycle_notification_url") or "") != want_lc


# --------------------------------------------------------------------------- #
# Public API: create / renew / delete
# --------------------------------------------------------------------------- #

def create_subscriptions() -> dict:
    """Create a subscription per mailbox in MS365_USER.

    A mailbox that already has a tracked subscription gets the new one
    first, then the old one is DELETEd on Graph -- re-running this used to
    leave the old subscription live and untracked (duplicate notifications
    until it expired). State is merged under the lock, per mailbox.
    """
    client = EmailInboxClient()
    token = client._ms365_token()

    _webhook_url()        # fail fast on missing config, before any POST
    _client_state()
    expiration = _expiration_iso()

    prior = {s.get("user"): s for s in _load_state().get("subscriptions") or []}
    results = []
    updates: dict = {}

    for user in _users():
        try:
            rec = _create_one(user, token, expiration)
        except Exception as exc:  # noqa: BLE001
            _log_exc_gs(exc, "create_subscriptions")
            results.append({"user": user, "ok": False, "error": "subscribe failed (see server log)"})
            continue
        old_id = (prior.get(user) or {}).get("id")
        if old_id and old_id != rec.get("id"):
            _delete_quiet(old_id, token, "create_subscriptions delete-prior")
            rec["replaced"] = old_id
        updates[user] = rec
        results.append({"user": user, "ok": True, "subscription": rec})

    state = _update_state(lambda st: _merge_subscriptions(st, updates))
    return {"ok": True,
            "results": results, "subscriptions": state["subscriptions"]}


_TRANSIENT_RE = re.compile(r"failed: (5\d\d|429)\b")
# Wall-clock budget for in-call retries: the scheduler's POST and gunicorn's
# 180 s worker timeout both bound this request.
_RETRY_BUDGET_S = 75
_RETRY_PAUSE_S = 8


def _is_transient(exc: Exception) -> bool:
    """A Microsoft-side hiccup (5xx / 429 / network timeout) rather than a
    verdict on the subscription. 2026-11-13 09:00 UTC: Graph answered 503
    "A task was canceled" to the PATCH, the DELETE and the recreate for
    info@ alike -- deleting a still-valid subscription on such an answer
    could only make things worse."""
    if isinstance(exc, RuntimeError):
        return bool(_TRANSIENT_RE.search(str(exc)))
    return isinstance(exc, (urllib.error.URLError, TimeoutError, OSError))


def _hours_left(sub: dict) -> Optional[float]:
    raw = (sub.get("expiration_date_time") or "").strip()
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (dt - datetime.now(timezone.utc)).total_seconds() / 3600


def _fmt_et(sub: dict) -> str:
    raw = (sub.get("expiration_date_time") or "").strip()
    try:
        from zoneinfo import ZoneInfo
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.astimezone(ZoneInfo("America/New_York")).strftime("%a %b %-d %-I:%M %p ET")
    except Exception:  # noqa: BLE001
        return raw or "unknown"


def renew_failure_pending() -> bool:
    """Is a renew failure open? (scheduler: hourly retry only then)."""
    try:
        from core import feed_health
        issues = feed_health.snapshot().get("issues") or {}
        return any(k.startswith("graph-subscriptions:renew") for k in issues)
    except Exception:  # noqa: BLE001
        return False


def renew_subscriptions() -> dict:
    """PATCH each tracked subscription with a fresh expirationDateTime.

    If the PATCH fails for ANY reason -- not only a 404 -- the subscription
    is recreated for that mailbox. Only recreating on 404 is how a
    subscription could sit dead for months (no webhook ingest after
    2026-06-10) while this endpoint kept answering ok.

    A subscription of an older shape (Inbox-only resource, no lifecycle URL)
    is replaced rather than PATCHed (see _needs_migration). All Graph I/O
    runs before the state write, and results are merged per mailbox into the
    freshly loaded state under the lock.
    """
    client = EmailInboxClient()
    token = client._ms365_token()

    state = _load_state()
    subs = list(state.get("subscriptions") or [])

    # Cover any new mailboxes added to MS365_USER since the last create.
    tracked_users = {s.get("user") for s in subs}
    missing_users = [u for u in _users() if u not in tracked_users]

    # No tracked subscription at all although mailboxes are configured: the
    # state was lost (unreadable file, wiped disk) or never created. Either
    # way every mailbox is recreated below -- and it is SAID, because the old
    # subscriptions (if any) are now untracked and real-time ingest may have
    # been dead since the state went.
    state_error = state.get("state_error") or ""
    if not subs and _users() and not state_error:
        state_error = ("no subscription was on file for the configured "
                       "mailboxes; recreated")

    new_expiration = _expiration_iso()
    results = []
    updates: dict = {}
    import time as _time
    started = _time.monotonic()

    def _patch(sub_id):
        return _graph_request(
            "PATCH",
            f"{GRAPH_BASE}/subscriptions/{urllib.parse.quote(sub_id)}",
            token,
            body={"expirationDateTime": new_expiration},
        )

    for sub in subs:
        sub_id = sub.get("id")
        user = sub.get("user")
        if not sub_id:
            results.append({"user": user, "ok": False, "error": "missing id"})
            continue
        sub = dict(sub)
        # Older-shape subscription: replace it (new first, then delete the
        # old). If the create fails the old one is still valid -- renew it.
        try:
            resource = _resource_for(user, token)
        except Exception as exc:  # noqa: BLE001
            _log_exc_gs(exc, "renew_subscriptions resource")
            resource = None
        if resource and _needs_migration(sub, resource):
            try:
                rec = _create_one(user, token, new_expiration, resource,
                                  recreated_from=sub_id)
            except Exception as exc:  # noqa: BLE001
                _log_exc_gs(exc, "renew_subscriptions migrate")
            else:
                _delete_quiet(sub_id, token, "renew_subscriptions migrate delete")
                updates[user] = rec
                results.append({"user": user, "ok": True, "subscription": rec,
                                "note": "replaced to watch " + resource})
                continue
        try:
            try:
                resp = _patch(sub_id)
            except Exception as exc_first:  # noqa: BLE001
                # One more try after a short pause when Microsoft is having a
                # moment and there is time left in this request.
                if not _is_transient(exc_first) or \
                        _time.monotonic() - started > _RETRY_BUDGET_S:
                    raise
                _log_exc_gs(exc_first, "renew_subscriptions patch (will retry)")
                _time.sleep(_RETRY_PAUSE_S)
                resp = _patch(sub_id)
            sub["expiration_date_time"] = resp.get(
                "expirationDateTime", new_expiration,
            )
            sub["renewed_at"] = datetime.now(timezone.utc).isoformat()
            updates[user] = sub
            results.append({"user": user, "ok": True, "subscription": sub})
        except Exception as exc:  # noqa: BLE001
            _log_exc_gs(exc, "renew_subscriptions patch")
            msg = str(exc)
            left = _hours_left(sub)
            if _is_transient(exc) and (left is None or left > 0):
                # Microsoft is failing, not refusing: keep the (still valid)
                # subscription and try again within the hour (scheduler
                # graph-renew-retry). No delete, no recreate.
                code = (_TRANSIENT_RE.search(msg) or [None, "a timeout"])[1]
                results.append({
                    "user": user, "ok": False, "transient": True,
                    "hours_left": round(left, 1) if left is not None else None,
                    "error": (f"renew deferred, Microsoft answered {code} "
                              f"(temporary); the current subscription is still "
                              f"valid until {_fmt_et(sub)}; retrying hourly"),
                })
                continue
            if not ("404" in msg or "ResourceNotFound" in msg):
                # Still exists but won't renew (403/400/5xx): drop it so the
                # recreate below doesn't leave two live subscriptions.
                _delete_quiet(sub_id, token,
                              "renew_subscriptions delete-before-recreate")
            # Expired, deleted server-side, or refusing renewal. Recreate.
            try:
                rec = _create_one(user, token, new_expiration, resource,
                                  recreated_from=sub_id)
                updates[user] = rec
                results.append({
                    "user": user, "ok": True, "subscription": rec,
                    "note": "recreated after failed renew",
                })
            except Exception as exc2:  # noqa: BLE001
                _log_exc_gs(exc2, "renew_subscriptions recreate")
                results.append({
                    "user": user, "ok": False,
                    "error": "renew failed, recreate failed (see server log)",
                })

    # Create subscriptions for mailboxes we don't yet cover.
    for user in missing_users:
        try:
            rec = _create_one(user, token, new_expiration)
            updates[user] = rec
            results.append({
                "user": user, "ok": True, "subscription": rec,
                "note": "newly covered mailbox",
            })
        except Exception as exc:  # noqa: BLE001
            _log_exc_gs(exc, "renew_subscriptions add mailbox")
            results.append({"user": user, "ok": False, "error": "subscribe failed (see server log)"})

    failed = [r for r in results if not r.get("ok")]
    renew_err = ("; ".join(f"{r.get('user')}: {r.get('error')}" for r in failed)
                 if failed else "")

    now_iso = datetime.now(timezone.utc).isoformat()

    def _apply(st):
        _merge_subscriptions(st, updates)
        st["last_renew_at"] = now_iso
        st["last_renew_error"] = renew_err
        if state_error:
            st["last_state_error"] = state_error
            st["last_state_error_at"] = now_iso
    state = _update_state(_apply)
    # A deferred renew with more than a day of validity left is a warning;
    # anything else (refused, recreate failed, < 24 h left) is an error.
    soft = bool(failed) and all(
        r.get("transient") and (r.get("hours_left") or 0) > 24 for r in failed)
    _report_renew_health(not failed, renew_err, state_error,
                         len(state["subscriptions"]),
                         severity="warn" if soft else "error")
    out = {"ok": not failed, "results": results,
           "subscriptions": state["subscriptions"]}
    if state_error:
        out["state_error"] = state_error
    return out
def _report_renew_health(ok: bool, renew_err: str, state_error: str, n: int,
                         severity: str = "error") -> None:
    """Shared feed record + issues for the daily renew. Never raises."""
    try:
        from core import feed_health
        feed_health.record(
            "graph-subscriptions", ok,
            renew_err or state_error or f"{n} subscription(s) renewed")
        if state_error:
            feed_health.raise_issue(
                "graph-subscriptions:state-lost",
                "Graph mail subscriptions: " + state_error, "warn")
        if renew_err:
            # Escalation gets its own key: issues alert once per key, so a
            # warning that turned urgent (< 24 h of validity left) must not
            # hide behind the first email.
            key = ("graph-subscriptions:renew" if severity == "warn"
                   else "graph-subscriptions:renew-urgent")
            feed_health.raise_issue(
                key, "Mail subscription renew failed: " + renew_err, severity)
        else:
            feed_health.clear_issue("graph-subscriptions:renew")
            feed_health.clear_issue("graph-subscriptions:renew-urgent")
    except Exception as exc:  # noqa: BLE001
        _log_exc_gs(exc, "renew health")


def delete_subscription(sub_id: str) -> dict:
    """Delete a specific Graph subscription and drop it from local state."""
    client = EmailInboxClient()
    token = client._ms365_token()
    err = None
    try:
        _graph_request(
            "DELETE",
            f"{GRAPH_BASE}/subscriptions/{urllib.parse.quote(sub_id)}",
            token,
        )
    except Exception as exc:  # noqa: BLE001
        err = str(exc)
    _update_state(lambda st: st.update(subscriptions=[
        s for s in st.get("subscriptions") or [] if s.get("id") != sub_id
    ]))
    return {"ok": err is None, "error": err}


# --------------------------------------------------------------------------- #
# Notification processing
# --------------------------------------------------------------------------- #

def _fetch_message(user: str, message_graph_id: str, token: str) -> dict:
    """Fetch a single message by its Graph id (NOT internetMessageId)."""
    url = (
        f"{GRAPH_BASE}/users/{urllib.parse.quote(user)}/messages/"
        f"{urllib.parse.quote(message_graph_id)}"
        "?$select=id,subject,from,receivedDateTime,hasAttachments,internetMessageId,"
        "parentFolderId"
    )
    return _graph_request("GET", url, token)


# user (lower) -> folder ids a notification is ignored from (Sent Items,
# Drafts, Deleted Items, Junk, Outbox and their subfolders). The
# subscription watches every folder; these are the ones the scan skips too.
_EXCLUDED_FOLDER_CACHE: dict = {}


def _in_excluded_folder(user: str, parent_folder_id: str, token: str) -> bool:
    """Is this message in a folder the mailbox scan leaves out? Unknown
    (lookup failed) counts as not excluded: production ingest dedups by
    message id, and dropping a real sheet would be worse."""
    if not parent_folder_id:
        return False
    key = user.lower()
    ids = _EXCLUDED_FOLDER_CACHE.get(key)
    if ids is None:
        try:
            excluded, _junk = EmailInboxClient()._excluded_folder_ids(
                urllib.parse.quote(user), token)
        except Exception as exc:  # noqa: BLE001
            _log_exc_gs(exc, "excluded folder ids")
            return False
        ids = _EXCLUDED_FOLDER_CACHE[key] = set(excluded)
    return parent_folder_id in ids


def _fetch_first_pdf(user: str, message_graph_id: str, token: str) -> Optional[bytes]:
    """Return the bytes of the first PDF attachment on the message, if any."""
    import base64
    list_url = (
        f"{GRAPH_BASE}/users/{urllib.parse.quote(user)}/messages/"
        f"{urllib.parse.quote(message_graph_id)}/attachments"
    )
    page = _graph_request("GET", list_url, token)
    for a in page.get("value", []):
        name = (a.get("name") or "").lower()
        ctype = (a.get("contentType") or "").lower()
        if name.endswith(".pdf") or ctype == "application/pdf":
            acid = a.get("id")
            fetch_url = (
                f"{GRAPH_BASE}/users/{urllib.parse.quote(user)}/messages/"
                f"{urllib.parse.quote(message_graph_id)}/attachments/"
                f"{urllib.parse.quote(acid)}"
            )
            payload = _graph_request("GET", fetch_url, token)
            content_b64 = payload.get("contentBytes") or ""
            try:
                return base64.b64decode(content_b64)
            except Exception:  # noqa: BLE001
                return None
    return None


def _user_from_resource(resource: str) -> Optional[str]:
    """Pull the UPN out of "Users/<upn>/MailFolders('Inbox')/Messages/<id>"."""
    if not resource:
        return None
    # Graph's resource path is mixed-case; normalize for parsing.
    parts = resource.replace("\\", "/").split("/")
    for i, p in enumerate(parts):
        if p.lower() == "users" and i + 1 < len(parts):
            return parts[i + 1]
    return None


def _message_id_from_resource(resource: str) -> Optional[str]:
    """Pull the message Graph id out of the resource path."""
    if not resource:
        return None
    parts = resource.split("/")
    for i, p in enumerate(parts):
        if p.lower() == "messages" and i + 1 < len(parts):
            return parts[i + 1]
    return None


def valid_notification_batch(payload: dict) -> bool:
    """Cheap, network-free check that a POST is a genuine notification batch
    (a list carrying our clientState). The webhook answers 202 right after
    this and does the slow work in the background."""
    import hmac as _hmac
    try:
        expected = _client_state()
    except Exception:  # noqa: BLE001 -- not configured: nothing is valid
        return False
    notes = (payload or {}).get("value")
    if not isinstance(notes, list):
        return False
    return any(isinstance(n, dict) and _hmac.compare_digest(
        str(n.get("clientState") or ""), str(expected or "")) for n in notes)


def handle_notification(payload: dict) -> dict:
    """Process a Graph change-notification batch.

    Validates ``clientState`` on each entry, then for every notification
    that names a message resource:
      - fetch the message header from Graph
      - qualify it (sender in PRODUCTION_SENDERS + subject contains
        "daily production")
      - download the first PDF attachment
      - store it through production_store (the same ingest_production_record
        the scan and /api/production/ingest use: message-id + same-sheet
        dedup, derived_from kept, tombstones honoured)

    Runs in a background thread off the webhook (see blueprints/webhooks.py):
    Graph wants a fast 2xx, and fetching + parsing inside the response is
    the likely reason real-time ingest went silent after 2026-06-10.
    All Graph I/O happens BEFORE the single locked write.
    """
    from inventory_tracker import load_production
    from .production_pdf_parser import parse_production_pdf
    from .production_store import (
        load_tombstones, record_from_sheet, seen_message_ids, store_parsed,
    )

    expected_client_state = _client_state()

    notifications = payload.get("value") or []
    if not isinstance(notifications, list):
        return {"ok": False, "error": "value field is not a list"}

    # Reject the batch before doing any outbound work: the webhook is an open
    # endpoint, and an unauthenticated POST used to cost a token round trip
    # to login.microsoftonline.com plus a stack trace in the logs.
    if not valid_notification_batch(payload):
        return {"ok": False, "error": "no notification carried a valid clientState"}

    client = EmailInboxClient()
    try:
        token = client._ms365_token()
    except Exception as exc:  # noqa: BLE001
        _log_exc_gs(exc, "handle_notification token")
        record_notification_event(error="token failed")
        return {"ok": False, "error": "token failed (see server log)"}

    ingested = 0
    skipped = 0
    errors: list[str] = []
    summary: list[dict] = []
    seen_ids = seen_message_ids(load_production(), load_tombstones())
    to_store = []   # [(record, po_body, po_subject, subject)]
    scan_senders: list[str] = []   # distributor / rep senders in this batch

    for note in notifications:
        cs = note.get("clientState") or ""
        if cs != expected_client_state:
            errors.append("clientState mismatch — notification rejected")
            continue
        resource = note.get("resource") or note.get("resourceData", {}).get("@odata.id") or ""
        user = _user_from_resource(resource) or ""
        msg_id = _message_id_from_resource(resource)
        if not (user and msg_id):
            # Some notifications (e.g. validation echo) won't have a message
            # id — those are fine to ignore.
            skipped += 1
            continue
        try:
            msg = _fetch_message(user, msg_id, token)
        except Exception as exc:  # noqa: BLE001
            _log_exc_gs(exc, "handle_notification fetch")
            errors.append(f"fetch {msg_id}: failed (see server log)")
            continue

        # The subscription covers every folder: JD's own sent copy / draft
        # of a sheet, or junk, is not new inbound mail.
        if _in_excluded_folder(user, msg.get("parentFolderId") or "", token):
            skipped += 1
            continue

        subject = msg.get("subject") or ""
        sender = (((msg.get("from") or {}).get("emailAddress") or {})
                  .get("address") or "")
        received_at = msg.get("receivedDateTime") or ""
        internet_id = msg.get("internetMessageId") or msg.get("id") or msg_id

        # Mail from a distributor or a covering rep (the one rep registry):
        # not ours to parse here, but worth a mailbox scan NOW rather than at
        # the next 6-hour cron. Only noted here; blueprints/webhooks.py runs
        # the debounced scan.
        try:
            from .rep_registry import is_known_sender
            if is_known_sender(sender):
                scan_senders.append(sender.lower())
        except Exception as exc:  # noqa: BLE001 -- never break production ingest
            _log_exc_gs(exc, "handle_notification scan-sender check")

        if "daily production" not in subject.lower():
            skipped += 1
            continue
        # Only the bakery's named senders (core.auth PRODUCTION_SENDERS). Any
        # hhbagels.com From used to qualify -- a header anyone can type.
        from core.auth import (production_sender_allowed,
                               raise_production_sender_refused)
        if not production_sender_allowed(sender):
            raise_production_sender_refused(sender, subject, "Graph webhook")
            summary.append({"subject": subject, "status": "sender-not-allowed",
                            "sender": sender})
            skipped += 1
            continue

        if internet_id in seen_ids:
            summary.append({"subject": subject, "status": "duplicate"})
            skipped += 1
            continue

        if not msg.get("hasAttachments"):
            errors.append(f"{subject[:60]!r}: no attachments")
            continue

        try:
            pdf_bytes = _fetch_first_pdf(user, msg_id, token)
        except Exception as exc:  # noqa: BLE001
            _log_exc_gs(exc, "handle_notification fetch-att")
            errors.append(f"{subject[:60]!r}: fetch-att failed (see server log)")
            continue
        if not pdf_bytes:
            errors.append(f"{subject[:60]!r}: no PDF attachment")
            continue

        try:
            sheet = parse_production_pdf(pdf_bytes, subject=subject,
                                         received_at=received_at)
        except Exception as exc:  # noqa: BLE001
            _log_exc_gs(exc, "handle_notification parse")
            errors.append(f"{subject[:60]!r}: parse failed (see server log)")
            continue

        record = record_from_sheet(sheet, message_id=internet_id, subject=subject,
                                   sender=sender, received_at=received_at,
                                   now_iso=datetime.now(timezone.utc).isoformat())
        seen_ids.add(internet_id)
        if sheet.error and not sheet.lines:
            errors.append(f"{subject[:60]!r}: {sheet.error}")
            to_store.append((record, "", "", subject))
            continue
        to_store.append((record, sheet.po_body, sheet.po_subject, subject))

    if to_store:
        results = store_parsed([(r, b, s) for r, b, s, _subj in to_store])
        for (status, stored), (_r, _b, _s, subject) in zip(results, to_store):
            if status in ("ingested", "replaced"):
                ingested += 1
            entry = {"subject": subject, "status": status}
            if stored:
                entry.update({"production_date": stored.get("production_date"),
                              "warehouse": stored.get("warehouse"),
                              "total_cases": stored.get("total_cases")})
            if status == "parse_error":
                entry["error"] = (stored or {}).get("parse_error") or ""
            summary.append(entry)

    record_notification_event(error="; ".join(errors)[:300] if errors else "")
    return {
        "ok": True,
        "received": len(notifications),
        "ingested": ingested,
        "skipped": skipped,
        "errors": errors,
        "summary": summary,
        # Distributor / rep senders seen in this batch -> the caller triggers
        # a debounced mailbox scan (SCAN_ON_NOTIFY).
        "scan_senders": sorted(set(scan_senders)),
    }


# --------------------------------------------------------------------------- #
# Lifecycle notifications
# --------------------------------------------------------------------------- #

def handle_lifecycle_notification(payload: dict, trigger_scan=None) -> dict:
    """Process a Graph lifecycle-notification batch (POSTed to
    LIFECYCLE_PATH; the route answers the validationToken handshake exactly
    like /webhooks/graph/notifications and runs this in the background).

    Per entry, after checking ``clientState``:
      - ``reauthorizationRequired`` -> PATCH the subscription's expiry (that
        is Graph's reauthorization); if that fails, recreate it.
      - ``subscriptionRemoved`` -> recreate the subscription for its mailbox.
      - ``missed`` -> notifications were dropped: run a mailbox scan
        (``trigger_scan(senders)``; default the debounced scan-on-notify).

    Graph I/O first; the state change is one merged write under the lock.
    """
    import hmac as _hmac
    notes = (payload or {}).get("value")
    if not isinstance(notes, list):
        return {"ok": False, "error": "value field is not a list"}
    try:
        expected = _client_state()
    except Exception:  # noqa: BLE001 -- not configured: nothing is valid
        return {"ok": False, "error": "GRAPH_SUB_CLIENT_STATE is not set"}
    valid = [n for n in notes if isinstance(n, dict) and _hmac.compare_digest(
        str(n.get("clientState") or ""), str(expected))]
    if not valid:
        return {"ok": False, "error": "no notification carried a valid clientState"}

    tracked = {s.get("id"): s for s in _load_state().get("subscriptions") or []}
    token = None
    actions: list[dict] = []
    updates: dict = {}
    want_scan = False

    def _token():
        nonlocal token
        if token is None:
            token = EmailInboxClient()._ms365_token()
        return token

    for n in valid:
        event = str(n.get("lifecycleEvent") or "")
        sub_id = str(n.get("subscriptionId") or "")
        sub = tracked.get(sub_id) or {}
        user = sub.get("user") or _user_from_resource(n.get("resource") or "") or ""
        if event == "missed":
            want_scan = True
            actions.append({"event": event, "subscription": sub_id,
                            "action": "scan"})
            continue
        if event not in ("reauthorizationRequired", "subscriptionRemoved"):
            actions.append({"event": event, "subscription": sub_id,
                            "action": "ignored"})
            continue
        if not user or user not in _users():
            actions.append({"event": event, "subscription": sub_id,
                            "action": "ignored", "error": "unknown mailbox"})
            continue
        expiration = _expiration_iso()
        try:
            if event == "reauthorizationRequired" and sub_id:
                try:
                    resp = _graph_request(
                        "PATCH",
                        f"{GRAPH_BASE}/subscriptions/{urllib.parse.quote(sub_id)}",
                        _token(), body={"expirationDateTime": expiration})
                    rec = dict(sub or {"id": sub_id, "user": user})
                    rec["expiration_date_time"] = resp.get(
                        "expirationDateTime", expiration)
                    rec["renewed_at"] = datetime.now(timezone.utc).isoformat()
                    updates[user] = rec
                    actions.append({"event": event, "subscription": sub_id,
                                    "action": "reauthorized"})
                    continue
                except Exception as exc:  # noqa: BLE001
                    _log_exc_gs(exc, "lifecycle reauthorize")
                    if _is_transient(exc):
                        # Microsoft is failing, not refusing: keep the still
                        # valid subscription and let the hourly renew retry
                        # (graph-renew-retry runs while a renew issue is open)
                        # handle it, as renew_subscriptions does. Deleting
                        # here during an outage left a mailbox with none.
                        actions.append({"event": event, "subscription": sub_id,
                                        "action": "deferred",
                                        "error": "temporary Graph failure"})
                        continue
                    _delete_quiet(sub_id, _token(), "lifecycle delete-before-recreate")
            rec = _create_one(user, _token(), expiration,
                              recreated_from=sub_id or None)
            updates[user] = rec
            actions.append({"event": event, "subscription": sub_id,
                            "action": "recreated", "new_id": rec.get("id")})
        except Exception as exc:  # noqa: BLE001
            _log_exc_gs(exc, "lifecycle " + event)
            actions.append({"event": event, "subscription": sub_id,
                            "action": "failed", "error": "see server log"})

    failed = [a for a in actions if a["action"] == "failed"]
    deferred = [a for a in actions if a["action"] == "deferred"]
    now = datetime.now(timezone.utc).isoformat()
    if failed or deferred:
        # Open a renew issue so renew_failure_pending() turns on the hourly
        # graph-renew-retry job; the next successful renew clears it.
        try:
            from core import feed_health
            feed_health.raise_issue(
                "graph-subscriptions:renew",
                "Mail subscription lifecycle " +
                ("reauthorize deferred (temporary Graph failure)" if deferred and not failed
                 else "recreate failed") +
                " for " + ", ".join(a["subscription"] or "?" for a in failed + deferred) +
                "; retrying hourly.", "warn")
        except Exception as exc:  # noqa: BLE001
            _log_exc_gs(exc, "lifecycle renew issue")

    def _apply(st):
        if updates:
            _merge_subscriptions(st, updates)
        st["last_lifecycle_at"] = now
        st["last_lifecycle_events"] = [a["event"] for a in actions][:10]
        if failed:
            st["last_error"] = ("lifecycle: " + ", ".join(
                f"{a['event']} {a['subscription']}" for a in failed))[:300]
            st["last_error_at"] = now
    try:
        _update_state(_apply)
    except Exception as exc:  # noqa: BLE001
        _log_exc_gs(exc, "lifecycle state")

    scan = ""
    if want_scan:
        try:
            if trigger_scan is None:
                from blueprints.webhooks import request_scan_on_notify as trigger_scan
            scan = str(trigger_scan(["graph-lifecycle:missed"]) or "requested")
        except Exception as exc:  # noqa: BLE001
            _log_exc_gs(exc, "lifecycle missed scan")
            scan = "failed"
    return {"ok": not failed, "actions": actions, "scan": scan}

