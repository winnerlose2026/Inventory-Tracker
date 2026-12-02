"""Authentication helpers shared across the app and blueprints.

Session-based login for the browser, INVENTORY_API_TOKEN header for cron jobs
and scripts. Kept free of any app/blueprint import so anything can depend on it.
"""
import functools
import hashlib
import os
import secrets

from flask import request, session

# Endpoints reachable WITHOUT authentication: the login flow, static assets, the
# /api/auth/check probe the login page calls, and the Graph webhook + lifecycle
# route (which authenticate via their own clientState, not our token). Blueprint routes use
# blueprint-qualified endpoint names (e.g. "health.healthz").
_OPEN_ENDPOINTS = {
    "login", "logout", "static", "api_auth_check",
    "webhooks.graph_webhook_notifications",
    "webhooks.graph_lifecycle_notifications", "health.healthz",
    "health.readyz",
}


def _allowed_users() -> set:
    """Lower-cased login allowlist: INVENTORY_USERNAMES (comma-separated),
    falling back to the legacy single INVENTORY_USERNAME."""
    raw = (os.environ.get("INVENTORY_USERNAMES")
           or os.environ.get("INVENTORY_USERNAME", ""))
    return {u.strip().lower() for u in raw.split(",") if u.strip()}


def password_version() -> str:
    """Short fingerprint of the current shared password. Stored in the session
    at login (session["pwv"]) so changing INVENTORY_PASSWORD signs every
    browser out instead of leaving 30-day cookies alive.

    Flask session cookies are signed, not encrypted, so anyone holding a
    cookie can read this value. It is a slow PBKDF2 hash (CodeQL
    py/weak-sensitive-data-hashing) so it can't be used to guess the password
    offline the way a plain SHA-256 could; computed once per process."""
    return _pwv_for(os.environ.get("INVENTORY_PASSWORD", ""))


@functools.lru_cache(maxsize=4)
def _pwv_for(pw: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"),
                               b"inventory-tracker-pwv", 200_000).hex()[:12]


def _require_pwv() -> bool:
    """Must a session carry the password fingerprint? ON by default: a session
    without one (issued before pwv existed) never ends on a password change.
    SESSION_REQUIRE_PWV=off keeps such sessions working (still subject to the
    allowlist)."""
    return (os.environ.get("SESSION_REQUIRE_PWV", "on").strip().lower()
            not in {"off", "0", "false", "no"})


def _user_logged_in() -> bool:
    user = session.get("user")
    if not user:
        return False
    # The user must still be on the allowlist -- with or without a pwv. A
    # legacy session used to skip this check, so removing someone from
    # INVENTORY_USERNAMES did not sign them out.
    if str(user).strip().lower() not in _allowed_users():
        return False
    pwv = session.get("pwv")
    if pwv is None:
        # A session from before pwv existed: refused unless the operator
        # explicitly set SESSION_REQUIRE_PWV=off.
        return not _require_pwv()
    # A session issued since: the password must not have changed.
    return secrets.compare_digest(str(pwv).encode("utf-8"),
                                  password_version().encode("utf-8"))


SESSION_KEY_FILENAME = ".session_key"
_MIN_KEY_LEN = 32


def env_secret_key():
    """(value, name) from FLASK_SECRET_KEY / SECRET_KEY, else None."""
    for name in ("FLASK_SECRET_KEY", "SECRET_KEY"):
        val = os.environ.get(name)
        if val:
            return val, name
    return None


def session_key_path():
    """<DATA_DIR>/.session_key -- on the persistent disk, shared by every
    gunicorn worker. Resolved at call time (tests repoint DATA_DIR)."""
    from pathlib import Path

    import inventory_tracker as _it
    return Path(_it.DATA_DIR) / SESSION_KEY_FILENAME


def _read_key_file(path) -> str:
    try:
        val = path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError):
        return ""
    return val if len(val) >= _MIN_KEY_LEN else ""


def load_or_create_session_key(path) -> str:
    """The random session key stored at `path`, created on first use.

    Created atomically: the key is written to a private temp file (mode
    0600, O_EXCL) and then hard-linked into place, which fails if another
    worker got there first -- in which case that worker's key is used. So
    every worker ends up with the same key, and it survives restarts and
    deploys (the data dir is the persistent disk). Raises OSError when the
    key can neither be read nor created."""
    key = _read_key_file(path)
    if key:
        return key
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("%s.%d.%s.tmp" % (path.name, os.getpid(),
                                          secrets.token_hex(4)))
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(secrets.token_hex(32))
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.link(str(tmp), str(path))
        except FileExistsError:
            if not _read_key_file(path):
                # A file is there but is not a usable key (empty/truncated):
                # replace it -- nothing can have been signed with it.
                os.replace(str(tmp), str(path))
    finally:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass
    key = _read_key_file(path)
    if not key:
        raise OSError("session key file %s is unreadable" % path)
    return key


def derive_secret_key() -> tuple:
    """(key, source) for Flask's session signing.

    FLASK_SECRET_KEY / SECRET_KEY when set. Otherwise a random key generated
    once and kept in <DATA_DIR>/.session_key (source "file"): the same in
    every gunicorn worker and across deploys. It used to be derived from
    INVENTORY_API_TOKEN / INVENTORY_PASSWORD, so anyone holding either could
    forge a session cookie for any user. If the file cannot be used, a random
    per-process key (source "random"). Never raises -- a missing variable
    must not stop the app from booting."""
    env = env_secret_key()
    if env:
        return env
    try:
        return load_or_create_session_key(session_key_path()), "file"
    except Exception as exc:  # noqa: BLE001
        import sys
        print("[auth] session key file unusable (%s); using a random "
              "per-process key" % type(exc).__name__, file=sys.stderr)
        return secrets.token_hex(32), "random"


def clear_secret_key_issue() -> None:
    """FLASK_SECRET_KEY is set: close the session-key-not-set issue an
    earlier process (before the variable was set) raised. Never raises."""
    try:
        from core import feed_health
        feed_health.clear_issue("session-key-not-set")
    except Exception:  # noqa: BLE001
        pass


def note_secret_key_fallback(source: str) -> None:
    """Warn (stderr + a feed_health issue) that FLASK_SECRET_KEY is unset.
    Never raises."""
    import sys
    print("[auth] WARNING: FLASK_SECRET_KEY is not set; the session key is %s. "
          "Set FLASK_SECRET_KEY in the Render dashboard (changing it signs "
          "everyone out once)." % ("random per process" if source == "random"
                                   else "a generated key in data/.session_key"),
          file=sys.stderr)
    try:
        from core import feed_health
        feed_health.raise_issue(
            "session-key-not-set",
            "FLASK_SECRET_KEY is not set: login cookies are signed with %s. "
            "Set FLASK_SECRET_KEY on the web service (everyone is signed out "
            "once when it changes)." % (
                "a random per-process key, so logins bounce between workers"
                if source == "random" else
                "a key generated on the data disk (data/.session_key)"),
            severity="warn")
    except Exception:  # noqa: BLE001
        pass


def _presented_token() -> str:
    return (request.headers.get("X-Inventory-Token") or "").strip()


def _eq(a: str, b: str) -> bool:
    # bytes: compare_digest raises TypeError on non-ASCII str (a 500 from the
    # auth gate instead of a 401).
    return bool(a) and bool(b) and secrets.compare_digest(
        a.encode("utf-8"), b.encode("utf-8"))


# ---------------------------------------------------------------------------
# Named, scoped tokens (additive). INVENTORY_API_TOKEN stays the master key.
#   INVENTORY_API_TOKENS="name:token:scope,name2:token2:scope+scope"
# so each scheduled task can carry its own key, limited to what it does, and
# the activity log says which one acted. Same idea as DELIVERY_TOKEN_ENDPOINTS
# below, expressed as (method, path prefix) rules.
# ---------------------------------------------------------------------------
TOKEN_SCOPES = ("full", "read", "ingest", "send", "backup")

SCOPE_RULES = {
    "read": [("GET", "/api/")],
    "ingest": [
        ("POST", "/api/email/scan"),
        ("POST", "/api/email/ingest-events"),
        ("POST", "/api/ingest/"),
        ("POST", "/api/freight/ingest"),
        ("POST", "/api/freight/scan"),
        ("POST", "/api/production/ingest"),
        ("POST", "/api/production/scan"),
        ("GET", "/api/production/unreadable"),
        ("POST", "/api/sales/ingest"),
        ("POST", "/api/chefs-warehouse/ingest-pos"),
        ("POST", "/api/admin/labor/ingest"),
        ("POST", "/api/admin/bakery-sales/ingest"),
        ("POST", "/api/toast/nightly-pull"),
        ("GET", "/api/scan/health"),
        ("GET", "/api/feeds/health"),
    ],
    "send": [
        ("POST", "/api/email/send"),
        ("GET", "/api/report-status"),
        ("GET", "/api/scan/health"),
        ("GET", "/api/feeds/health"),
    ],
    "backup": [
        ("POST", "/api/admin/backup/run"),
        ("POST", "/api/admin/backup/offsite-ack"),
        ("GET", "/api/admin/backups"),
        ("GET", "/api/feeds/health"),
    ],
}
# A read-only key reads the app's views, not whole-disk backup archives.
_READ_SCOPE_DENY = ("/api/admin/backups",)


def _named_tokens() -> list:
    """[(name, token, {scopes})] from INVENTORY_API_TOKENS. Malformed entries
    and unknown scopes are skipped (never an error at request time)."""
    out = []
    for part in (os.environ.get("INVENTORY_API_TOKENS") or "").split(","):
        bits = [b.strip() for b in part.strip().split(":")]
        if len(bits) != 3 or not bits[0] or not bits[1]:
            continue
        scopes = {x for x in bits[2].lower().replace("|", "+").split("+")
                  if x in TOKEN_SCOPES}
        if scopes:
            out.append((bits[0], bits[1], scopes))
    return out


def token_identity():
    """(name, scopes) for the X-Inventory-Token on this request, else None.
    The master INVENTORY_API_TOKEN is ("", {"full"})."""
    got = _presented_token()
    if not got:
        return None
    if _eq(got, os.environ.get("INVENTORY_API_TOKEN", "").strip()):
        return "", {"full"}
    found = None
    for name, tok, scopes in _named_tokens():
        if _eq(got, tok) and found is None:
            found = (name, scopes)
    return found


def _path_matches(path: str, prefix: str) -> bool:
    if prefix.endswith("/"):
        return path.startswith(prefix)
    return path == prefix or path.startswith(prefix + "/")


def scope_allows(scopes, method: str, path: str) -> bool:
    """May a token holding `scopes` make this request?"""
    if "full" in scopes:
        return True
    method = "GET" if method == "HEAD" else method
    for scope in scopes:
        for m, prefix in SCOPE_RULES.get(scope, ()):
            if m != method or not _path_matches(path, prefix):
                continue
            if scope == "read" and any(_path_matches(path, d)
                                       for d in _READ_SCOPE_DENY):
                continue
            return True
    return False


def _has_valid_api_token() -> bool:
    """A FULL-access token: the master INVENTORY_API_TOKEN, or a named token
    whose scope is `full`."""
    ident = token_identity()
    return bool(ident) and "full" in ident[1]


def _is_authenticated() -> bool:
    return _user_logged_in() or _has_valid_api_token()


def _admins() -> set:
    return {u.strip().lower()
            for u in (os.environ.get("INVENTORY_ADMINS") or "").split(",")
            if u.strip()}


def is_admin() -> bool:
    """May this request run the destructive maintenance actions (seed reset,
    restore, backup restore)? A full-access token always may. A logged-in
    user may when INVENTORY_ADMINS is unset (everyone, as before) or names
    them."""
    if _has_valid_api_token():
        return True
    if not _user_logged_in():
        return False
    admins = _admins()
    return not admins or str(session.get("user") or "").strip().lower() in admins


def admin_required(fn):
    """View decorator: 403 unless is_admin()."""
    import functools

    from flask import jsonify

    @functools.wraps(fn)
    def _inner(*args, **kwargs):
        if not is_admin():
            return jsonify({"ok": False, "error": "admin only"}), 403
        return fn(*args, **kwargs)
    return _inner


# A second, LIMITED token for the Lineage PO delivery check, which runs as a
# cloud scheduled task (no laptop, so no access to the full token's file).
# It opens only these routes -- read the Quote and Schedule threads, post
# delivery events (each verified against the mailbox), and trigger the
# server-written follow-ups to the fixed Lineage list. Nothing else: no
# /api/email/send, no inventory writes, no other reads.
DELIVERY_TOKEN_ENDPOINTS = {
    "delivery.api_delivery_list",
    "delivery.api_delivery_sync_threads",
    "delivery.api_delivery_events",
    "delivery.api_delivery_send_followups",
}


def _has_valid_delivery_token() -> bool:
    return _eq(_presented_token(), os.environ.get("DELIVERY_API_TOKEN", "").strip())


# ---------------------------------------------------------------------------
# Daily Production senders. The Graph webhook ingests a Daily Production PDF
# from any message whose From is on hhbagels.com -- a header anyone can type.
# PRODUCTION_SENDERS (comma-separated addresses) names who actually sends the
# sheets; the default is the bakery's known senders.
# ---------------------------------------------------------------------------
_DEFAULT_PRODUCTION_SENDERS = ("gabo@hhbagels.com", "isaiah@hhbagels.com",
                               "jd@hhbagels.com")


def production_senders() -> set:
    raw = os.environ.get("PRODUCTION_SENDERS")
    if raw is None or not raw.strip():
        return set(_DEFAULT_PRODUCTION_SENDERS)
    return {a.strip().lower() for a in raw.split(",") if a.strip()}


# The M365 tenant's own domain: Graph can report a sender as
# gabo@ms.hhbagels.com instead of gabo@hhbagels.com for the same mailbox.
_TENANT_ALIAS_DOMAINS = {"ms.hhbagels.com": "hhbagels.com"}


def production_sender_allowed(address: str) -> bool:
    """May a Daily Production sheet from `address` be ingested?

    Case-insensitive; an allowed ``name@hhbagels.com`` also allows the same
    local part at the tenant domain (``name@ms.hhbagels.com``)."""
    addr = (address or "").strip().lower()
    allowed = production_senders()
    if addr in allowed:
        return True
    local, at, domain = addr.rpartition("@")
    base = _TENANT_ALIAS_DOMAINS.get(domain) if at else None
    return bool(base and local and f"{local}@{base}" in allowed)


def raise_production_sender_refused(sender: str, subject: str,
                                    where: str) -> None:
    """A "Daily Production" email whose sender is not on PRODUCTION_SENDERS
    was not ingested: say so on the health page rather than skip it silently
    (a new bakery address, or a tenant alias, would otherwise drop every
    sheet without a trace)."""
    try:
        from core import feed_health
        who = (sender or "").strip().lower() or "?"
        feed_health.raise_issue(
            f"production-sender-refused:{who}"[:200],
            f"{where}: Daily Production email from {who!r} "
            f"({str(subject or '')[:80]!r}) was NOT ingested -- the sender is "
            "not on PRODUCTION_SENDERS. Add the address there if it is the "
            "bakery's.", "warn")
    except Exception:  # noqa: BLE001 -- never break the scan over a health note
        pass
