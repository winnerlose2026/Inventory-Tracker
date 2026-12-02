#!/usr/bin/env python3
"""Inventory Tracker - Flask Web GUI"""

import io
import os
import secrets
from datetime import datetime, timedelta
from flask import (
    Flask, jsonify, request, render_template, send_file, make_response,
    session, redirect, url_for, g,
)
from inventory_tracker import (
    load_inventory, save_inventory, load_usage, save_usage,
    add_item, update_item, record_usage, restock, remove_item,
    reverse_usage,
)

app = Flask(__name__)

# Blueprints (incremental refactor of this monolith — see docs/REFACTOR_PLAN.md).
# Imported after `app` exists; blueprint modules must not import this module.
from blueprints.health import health_bp  # noqa: E402
from blueprints.webhooks import webhooks_bp  # noqa: E402
from blueprints.freight import freight_bp  # noqa: E402
from blueprints.production import production_bp  # noqa: E402
from blueprints.pos import pos_bp  # noqa: E402
from blueprints.delivery import delivery_bp  # noqa: E402
from blueprints.inventory import inventory_bp  # noqa: E402
from blueprints.admin import admin_bp  # noqa: E402
from blueprints.email import email_bp  # noqa: E402
from blueprints.reporting import reporting_bp  # noqa: E402
from blueprints.planning import planning_bp  # noqa: E402
from blueprints.activity import activity_bp  # noqa: E402
from blueprints.insights import insights_bp  # noqa: E402
from blueprints.ops import ops_bp  # noqa: E402
app.register_blueprint(health_bp)
app.register_blueprint(webhooks_bp)
app.register_blueprint(freight_bp)
app.register_blueprint(production_bp)
app.register_blueprint(pos_bp)
app.register_blueprint(delivery_bp)
app.register_blueprint(inventory_bp)
app.register_blueprint(admin_bp)
app.register_blueprint(email_bp)
app.register_blueprint(reporting_bp)
app.register_blueprint(planning_bp)
app.register_blueprint(activity_bp)
app.register_blueprint(insights_bp)
app.register_blueprint(ops_bp)

# Session config — 30-day signed cookies. SECRET_KEY should come from Render's
# environment (FLASK_SECRET_KEY). Without it the key is a random one generated
# once in <DATA_DIR>/.session_key (core/auth.py) -- resolved lazily, on the
# first session use, because DATA_DIR is only final once the app is running
# (and tests repoint it per test). It is NEVER derived from a shared
# credential: a key derived from INVENTORY_API_TOKEN / INVENTORY_PASSWORD let
# anyone holding either forge a session cookie for any user.
from flask.sessions import SecureCookieSessionInterface  # noqa: E402
from core.auth import (  # noqa: E402
    env_secret_key, load_or_create_session_key, note_secret_key_fallback,
    session_key_path,
)

_ENV_SECRET = env_secret_key()
_SECRET_KEY_SOURCE = _ENV_SECRET[1] if _ENV_SECRET else "file"
_FILE_KEYS: dict = {}          # str(key path) -> key (one read per path)
_KEY_WARNED = {"done": False}


def _file_session_key() -> str:
    """The data-dir session key for the current DATA_DIR (cached); a random
    per-process key if the file is unusable."""
    global _SECRET_KEY_SOURCE
    path = session_key_path()
    k = str(path)
    key = _FILE_KEYS.get(k)
    if key is None:
        try:
            key = load_or_create_session_key(path)
        except Exception:  # noqa: BLE001
            key = secrets.token_hex(32)
            _SECRET_KEY_SOURCE = "random"
        _FILE_KEYS[k] = key
    if not _KEY_WARNED["done"]:
        _KEY_WARNED["done"] = True
        if not app.testing:
            note_secret_key_fallback(_SECRET_KEY_SOURCE)
    return key


class _DataDirKeySessionInterface(SecureCookieSessionInterface):
    """Signs sessions with the data-dir key when no SECRET_KEY is configured."""

    def open_session(self, app_, request_):
        # No cookie: an empty session, without creating or reading the key
        # (so /healthz and other cookieless requests touch no data).
        if not request_.cookies.get(self.get_cookie_name(app_)):
            return self.session_class()
        return super().open_session(app_, request_)

    def get_signing_serializer(self, app_):
        if not app_.config.get("SECRET_KEY") or app_.config.get("_SESSION_KEY_FROM_FILE"):
            app_.config["SECRET_KEY"] = _file_session_key()
            app_.config["_SESSION_KEY_FROM_FILE"] = True
        return super().get_signing_serializer(app_)


if _ENV_SECRET:
    app.config["SECRET_KEY"] = _ENV_SECRET[0]
else:
    app.session_interface = _DataDirKeySessionInterface()
# Largest request body accepted (ingest payloads with attachments run a few
# MB). Without a cap one oversized POST could exhaust the worker's memory.
app.config["MAX_CONTENT_LENGTH"] = int(
    float(os.environ.get("MAX_UPLOAD_MB") or 25) * 1024 * 1024)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
# HTTPS-only cookie in production; on localhost dev we'd lock ourselves out.
app.config["SESSION_COOKIE_SECURE"] = (
    os.environ.get("FLASK_ENV", "").lower() != "development"
)
app.permanent_session_lifetime = timedelta(days=30)


# ---------------------------------------------------------------------------
# CORS — lets a Shopify-hosted page (or any allowed origin) call /api/*.
# Set ALLOWED_ORIGINS to a comma-separated list, e.g.
#   ALLOWED_ORIGINS=https://your-store.myshopify.com,https://your-store.com
# Leave unset during local development.
# ---------------------------------------------------------------------------

def _allowed_origins() -> list[str]:
    raw = os.environ.get("ALLOWED_ORIGINS", "").strip()
    return [o.strip() for o in raw.split(",") if o.strip()]


def _origin_allowed(origin: str) -> bool:
    if not origin:
        return False
    allowed = _allowed_origins()
    if not allowed:
        return False
    if "*" in allowed:
        return True
    return origin in allowed


@app.after_request
def _apply_cors(response):
    origin = request.headers.get("Origin", "")
    if _origin_allowed(origin):
        if origin in _allowed_origins():
            # An origin the operator listed by name: reflect it, cookies OK.
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Vary"] = "Origin"
            response.headers["Access-Control-Allow-Credentials"] = "true"
        else:
            # Allowed only through "*": any site may read with a key it
            # holds, but never with the visitor's login cookie. Reflecting
            # the Origin with Allow-Credentials let any web page make
            # signed-in requests on a logged-in user's behalf.
            response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Inventory-Token"
        response.headers["Access-Control-Max-Age"] = "600"
    return response


# Content-Security-Policy for HTML pages (index, login). JSON API responses
# don't get it: a CSP does nothing for JSON and the Shopify widget's CORS
# reads must not be affected. Fonts come from Google Fonts. cdn.jsdelivr.net
# is listed only while templates/index.html still loads Chart.js from it;
# drop it once Chart.js is served from /static/vendor/.
CONTENT_SECURITY_POLICY = "; ".join([
    "default-src 'self'",
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net",
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src 'self' https://fonts.gstatic.com data:",
    "img-src 'self' data: blob:",
    "connect-src 'self'",
    "frame-ancestors 'self' https://*.myshopify.com https://admin.shopify.com",
    "base-uri 'self'",
    "form-action 'self'",
])


@app.after_request
def _apply_csp(response):
    if (response.mimetype == "text/html"
            and "Content-Security-Policy" not in response.headers):
        response.headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
    return response


@app.route("/api/<path:_any>", methods=["OPTIONS"])
def _cors_preflight(_any):
    # Short-circuit the preflight; _apply_cors adds the headers.
    return make_response("", 204)


# ---------------------------------------------------------------------------
# Auth — session-based login for the browser, INVENTORY_API_TOKEN header for
# cron jobs and scripts. A write request is authorised if EITHER:
#   1. The browser session has session["user"] set (humans), OR
#   2. The request carries the right X-Inventory-Token header (cron/scripts).
# Both reads and writes require auth: a browser session (humans) or the
# X-Inventory-Token header (cron/scripts). The only open endpoints are the
# login flow, static files, the /api/auth/check probe, and the Graph webhook
# (which authenticates via its own clientState, not our token).
# ---------------------------------------------------------------------------

# Shared helpers live in core/ now (incremental refactor — see docs/REFACTOR_PLAN.md)
# so blueprints can import them without importing this module.
from core.auth import (  # noqa: E402
    _user_logged_in, _has_valid_api_token, _is_authenticated, _OPEN_ENDPOINTS,
    DELIVERY_TOKEN_ENDPOINTS, _has_valid_delivery_token,
    _allowed_users, password_version, scope_allows, token_identity,
)
from core.errors import _log_exc, _safe_err  # noqa: E402


# Shared cache + outbound-host helpers live in core/ now (refactor — see
# REFACTOR_PLAN.md). _AGG_CACHE is mutated by item assignment, never rebound.
from core.cache import _AGG_CACHE, _data_sig  # noqa: E402
from core.http import _TRUSTED_OUTBOUND_HOSTS  # noqa: E402
from core.util import _norm_po_key  # noqa: E402


# _VALIDATION_TOKEN_CHARS moved to blueprints/webhooks.py


# Endpoints reachable without authentication: the login flow, static assets,
# the auth-status probe the login page calls, and the Graph webhook (which
# authenticates via its own clientState, since Graph won't send our token).
# (_OPEN_ENDPOINTS is imported from core.auth above.)


@app.before_request
def _gate_requests():
    # CORS preflight is always allowed.
    if request.method == "OPTIONS":
        return
    if request.endpoint in _OPEN_ENDPOINTS:
        return
    # Everything else -- pages plus /api/* reads and writes -- requires a
    # logged-in session or a valid API token.
    if _user_logged_in():
        return
    ident = token_identity()
    if ident and "full" in ident[1]:
        g.auth_token_name = ident[0]
        return
    # The Lineage check's limited token: its few delivery routes only.
    if request.endpoint in DELIVERY_TOKEN_ENDPOINTS and _has_valid_delivery_token():
        g.auth_scope = "delivery"
        return
    # A named, scoped token (INVENTORY_API_TOKENS): only its own routes.
    if ident:
        if scope_allows(ident[1], request.method, request.path):
            g.auth_token_name = ident[0]
            g.auth_scope = "+".join(sorted(ident[1]))
            return
        return jsonify({"ok": False, "error": "forbidden",
                        "detail": "this key is not allowed to do that"}), 403
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    # Unauthenticated browser hitting an HTML page -> the login screen,
    # preserving the intended destination.
    nxt = request.full_path if request.query_string else request.path
    return redirect(url_for("login", next=nxt))


@app.after_request
def _record_activity(response):
    """Action log (core/activity.py): every change request under /api/ --
    who sent it, what it asked for, what came back. Status labels and dates
    on arrived POs used to change with no trace anywhere."""
    try:
        if (request.method not in ("POST", "PUT", "DELETE")
                or not request.path.startswith("/api/")
                or response.status_code == 401):
            return response
        if app.testing and not app.config.get("ACTIVITY_LOG"):
            return response
        from core.activity import record_request
        if _user_logged_in():
            actor = str(session.get("user") or "user")
        elif getattr(g, "auth_scope", "") == "delivery":
            actor = "Lineage task (delivery key)"
        elif getattr(g, "auth_token_name", ""):
            actor = "token:" + str(g.auth_token_name)
        else:
            ua = (request.headers.get("User-Agent") or "").lower()
            actor = ("cron / script" if any(t in ua for t in
                                            ("python", "curl", "httpx", "powershell"))
                     else "API token")
        payload = None
        if response.is_json:
            payload = response.get_json(silent=True)
        record_request(endpoint=request.endpoint or "", method=request.method,
                       path=request.path, status=response.status_code,
                       actor=actor, body=request.get_json(silent=True),
                       payload=payload)
    except Exception as exc:  # noqa: BLE001 -- logging must never fail a request
        from core.util import note_audit_failure
        note_audit_failure("activity-log", exc)
    return response


@app.route("/api/auth/check")
def api_auth_check():
    """Tell the page who's logged in (or whether the API token is valid)."""
    if _user_logged_in():
        return jsonify({
            "required": True,
            "authorized": True,
            "user": session.get("user"),
            "auth_type": "session",
        })
    if _has_valid_api_token():
        return jsonify({
            "required": True,
            "authorized": True,
            "user": None,
            "auth_type": "token",
            "scopes": ["full"],
        })
    ident = token_identity()
    if ident:
        # A named, limited key (INVENTORY_API_TOKENS): valid, but not full
        # access. The Shopify widget uses this to accept a read key.
        return jsonify({"required": True, "authorized": False,
                        "auth_type": "token", "token_valid": True,
                        "scopes": sorted(ident[1])})
    return jsonify({"required": True, "authorized": False})


# ---------------------------------------------------------------------------
# Login throttling. Failed attempts are kept in <DATA_DIR>/login_throttle.json
# under data_lock, so both gunicorn workers (and a restart) see the same
# counts, and old entries are pruned on every write:
#   * per client IP: _LOGIN_MAX_FAILS failures inside _LOGIN_WINDOW_S locks
#     that IP until the oldest failure ages out;
#   * globally: once failures from ALL IPs inside the window reach
#     _LOGIN_GLOBAL_MAX, every login waits an exponential backoff after the
#     latest failure (2 s, 4 s, ... capped at _LOGIN_GLOBAL_MAX_WAIT_S), which
#     blunts a guesser that rotates IPs without locking anyone out for long.
# ---------------------------------------------------------------------------
_LOGIN_THROTTLE_FILE = "login_throttle.json"
_LOGIN_WINDOW_S = 900          # 15-minute sliding window
_LOGIN_MAX_FAILS = 8           # lock an IP after this many failures
_LOGIN_GLOBAL_MAX = 40         # all IPs together, inside the window
_LOGIN_GLOBAL_MAX_WAIT_S = 300
_LOGIN_MAX_IPS = 2000          # most IPs tracked at once (oldest dropped)


def _client_ip() -> str:
    """The client's IP as Render sees it.

    Render sits behind Cloudflare. Cloudflare sets CF-Connecting-IP (and
    True-Client-IP) to the address it accepted the connection from,
    overwriting anything the client sent, so those win. X-Forwarded-For
    arrives as "<client>, <cloudflare edge>" -- or "<spoofed...>, <client>,
    <edge>" when the client sent its own header -- so the client is the
    entry just left of the trusted proxy hops (TRUSTED_PROXY_HOPS, default
    1). The old code keyed on the LAST entry: the Cloudflare edge, shared by
    every user behind that edge, so one guesser could lock them all out."""
    import ipaddress

    def _ip(v):
        v = (v or "").strip()
        try:
            return str(ipaddress.ip_address(v))
        except ValueError:
            return ""
    for hdr in ("CF-Connecting-IP", "True-Client-IP"):
        got = _ip(request.headers.get(hdr))
        if got:
            return got
    fwd = request.headers.get("X-Forwarded-For", "")
    parts = [p.strip() for p in fwd.split(",") if p.strip()]
    if parts:
        try:
            hops = max(0, int(os.environ.get("TRUSTED_PROXY_HOPS") or 1))
        except ValueError:
            hops = 1
        idx = len(parts) - 1 - hops
        got = _ip(parts[idx] if idx >= 0 else parts[0])
        if got:
            return got
    return request.remote_addr or "?"


def _throttle_update(fn):
    """Load -> prune -> fn(state, now) -> save, under data_lock. Returns
    fn's result. A throttle file that cannot be read starts empty; one that
    cannot be written never blocks a login."""
    import time as _t
    import inventory_tracker as _it
    now = _t.time()
    path = _it.DATA_DIR / _LOGIN_THROTTLE_FILE
    try:
        with _it.data_lock():
            try:
                st = _it._read_json(path, {})
            except Exception:  # noqa: BLE001
                st = {}
            if not isinstance(st, dict):
                st = {}
            ips = st.get("ips") if isinstance(st.get("ips"), dict) else {}
            ips = {ip: [t for t in ts if isinstance(t, (int, float))
                        and now - t < _LOGIN_WINDOW_S]
                   for ip, ts in ips.items() if isinstance(ts, list)}
            ips = {ip: ts for ip, ts in ips.items() if ts}
            if len(ips) > _LOGIN_MAX_IPS:
                ips = dict(sorted(ips.items(), key=lambda kv: max(kv[1]))
                           [-_LOGIN_MAX_IPS:])
            st = {"ips": ips}
            out, changed = fn(st, now)
            if changed:
                _it._write_json(path, st)
            return out
    except Exception as exc:  # noqa: BLE001
        _log_exc(exc, "login throttle")
        return None


def _login_wait_s(ip: str) -> float:
    """Seconds this IP must still wait (0 = may try)."""
    def _check(st, now):
        ips = st["ips"]
        mine = ips.get(ip) or []
        wait = 0.0
        if len(mine) >= _LOGIN_MAX_FAILS:
            wait = max(wait, min(mine) + _LOGIN_WINDOW_S - now)
        all_fails = [t for ts in ips.values() for t in ts]
        excess = len(all_fails) - _LOGIN_GLOBAL_MAX
        if excess >= 0:
            backoff = min(2.0 ** min(excess + 1, 20), _LOGIN_GLOBAL_MAX_WAIT_S)
            wait = max(wait, max(all_fails) + backoff - now)
        return max(0.0, wait), False
    return _throttle_update(_check) or 0.0


def _login_locked(ip: str) -> bool:
    return _login_wait_s(ip) > 0


def _login_record_fail(ip: str) -> None:
    def _add(st, now):
        st["ips"].setdefault(ip, []).append(now)
        return None, True
    _throttle_update(_add)


def _login_clear(ip: str) -> None:
    def _clear(st, now):
        return None, st["ips"].pop(ip, None) is not None
    _throttle_update(_clear)


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    next_url = request.args.get("next") or request.form.get("next") or "/"
    # Same-site redirects only. Inline the canonical Flask open-redirect guard
    # (resolve against this host; require the host to match) so the check
    # dominates the redirect sink in this function (CodeQL py/url-redirection).
    from urllib.parse import urlparse as _up_r, urljoin as _uj_r
    if (next_url.startswith("//") or "\\" in next_url
            or "\n" in next_url or "\r" in next_url or "\t" in next_url
            or _up_r(_uj_r(request.host_url, next_url)).netloc
               != _up_r(request.host_url).netloc):
        next_url = "/"

    if request.method == "POST":
        ip = _client_ip()
        if _login_locked(ip):
            return render_template(
                "login.html",
                error="Too many failed attempts. Please wait a few minutes and try again.",
                next_url=next_url,
            ), 429
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        # Allowed users come from INVENTORY_USERNAMES (comma-separated) with
        # backward-compat fallback to the legacy single INVENTORY_USERNAME.
        # All comparisons are case-insensitive so "jd" / "JD" / "Jd" all match.
        allowed = _allowed_users()
        expected_pass = os.environ.get("INVENTORY_PASSWORD", "")

        # Both the user list and password must be set for login to be
        # possible. If either is missing, the operator hasn't finished
        # configuration — fail closed.
        if allowed and expected_pass \
                and username.lower() in allowed \
                and secrets.compare_digest(password.encode("utf-8"),
                                           expected_pass.encode("utf-8")):
            _login_clear(ip)
            session.permanent = True
            # Preserve the casing the user typed so the header chip reads
            # "Jay" / "JD" the way they signed in, not the env-var spelling.
            session["user"] = username
            # Fingerprint of the password this session was issued under, so a
            # password change (or removal from the allowlist) ends it.
            session["pwv"] = password_version()
            return redirect(next_url)
        _login_record_fail(ip)
        error = "Invalid username or password."

    return render_template("login.html", error=error, next_url=next_url)


@app.route("/logout", methods=["GET", "POST"])
def logout():
    # Only the Sign out button (a POST form) ends the session. A GET used to
    # as well, so any page could sign a user out with an <img src="/logout">.
    if request.method == "POST":
        session.clear()
        return redirect(url_for("login"))
    return redirect(url_for("index"))


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

@app.route("/favicon.ico")
def favicon_ico():
    """Direct /favicon.ico requests bypass the template's <link> tag.
    Send the static file straight from /static/favicon.ico so the tab
    icon shows up even when the browser doesn't read the head first."""
    return app.send_static_file("favicon.ico")


@app.route("/")
def index():
    # Humans must be logged in to see the dashboard. The API token is for
    # scripts hitting /api/*, not for serving the HTML page.
    if not _user_logged_in():
        return redirect(url_for("login", next=request.full_path or "/"))
    return render_template("index.html", current_user=session.get("user", ""))


# ---------------------------------------------------------------------------
# API – Inventory
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# API – Chefs Warehouse POs
# ---------------------------------------------------------------------------
# CW POs live in their own JSON file (data/chefs_warehouse_pos.json) so
# they never touch inventory.json. The Pending POs tab merges them in
# for display via /api/chefs-warehouse/pos; the Inventory tab never
# shows them.


# ---------------------------------------------------------------------------
# API – Freight (Lineage outbound shipping invoices)
# ---------------------------------------------------------------------------
# Lineage Freight Management LLC invoices arrive in the same mailbox as
# distributor POs (sender: noreply@tms.blujaysolutions.net, subject:
# "Billable Invoice(s) from LINEAGE FREIGHT MANAGEMENT LLC"). The
# attachment is a .zip containing one or more PDF invoices, one per
# shipment H&H sent to a DC. We parse the PDFs in the cron-side scan
# script (scripts/cowork_graph_scan.py) and POST the dict-form records
# here, so the web service doesn't need outbound network access.
#
# Records live in data/freight_invoices.json and never touch inventory
# state. The Freight Costs tab reads /api/freight/invoices for display.


# Freight invoices/ingest/scan routes moved to blueprints/freight.py.


# ---------------------------------------------------------------------------
# API – Arrived (rolled-over) inventory POs
# ---------------------------------------------------------------------------
# When a USF/Cheney on_order entry's trigger date passes,
# inventory_tracker._rollover_on_order() drops it from item["on_order"]
# and _append_rollover_usage() writes a usage row tagged
# source="on_order_rollover". Those usage rows are the ONLY persistent
# record that an inventory-side PO arrived (the on_order entry is gone),
# so the Pending POs tab can't show arrived USF/Cheney POs from
# /api/inventory alone — that's why "Arrived" historically showed only
# Chefs Warehouse POs (which keep their own record). This endpoint
# reconstructs arrived inventory POs by grouping those usage rows by
# po_number so the frontend can merge them into the Arrived view.

# ---------------------------------------------------------------------------
# Freight -> PO ship-date linkage
# ---------------------------------------------------------------------------
# Lineage freight invoices carry the H&H PO number (plus order_number /
# shipper_ref) and the real ship_date. Arrived POs frequently have no
# ship_date — inventory POs lose it when they roll over, and some POs never
# had one entered — so we link by PO number to backfill the ship date for
# display in the Pending POs "Arrived" view.


# _freight_ship_date_index + ship-date-index + lead-times moved to blueprints/freight.py.


# ---------------------------------------------------------------------------
# API – Daily Production
# ---------------------------------------------------------------------------
# Production sheets are separate from inventory. Each record describes
# what was baked for a particular PO on a particular day, parsed from
# the Daily Production Sheet PDF that the production team emails out.


# ---------------------------------------------------------------------------
# API – $PLH report (production revenue per labor hour at the bakery)
# ---------------------------------------------------------------------------
# Per-case sell prices (revenue side):
#   US Foods           $27.00
#   Cheney Brothers    $26.50
#   anything else      $29.50   (Chefs Warehouse, unassigned, etc.)
# Default labor rate $17/hr used to back-fill `dollars` on a labor entry
# that only carries `hours`. PLH = revenue / labor_hours.


# ---------------------------------------------------------------------------
# API -- Bakery weekly sales (used while Toast is not connected for the
# production bakery). Source is the "Bakery Model - Sales v. Labor"
# spreadsheet JD updates weekly.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# API – Forecast bridge (weekly_usage -> usage ledger, so lots burn down)
# ---------------------------------------------------------------------------
# Background: every SKU carries a `weekly_usage` rate (cs/wk) but nothing in
# the system converted that rate into actual usage events, so production
# lots never showed cs_consumed > 0 at the DCs. The user's request: bridge
# the rate into the usage ledger so FIFO lot consumption works, with a
# weekly true-up that reconciles forecasts against vendor on-hand snapshots.
#
# Design:
#   - /api/forecast/decrement-daily   Idempotent per (sku, UTC date).
#                                     Posts +weekly_usage/7 as a positive
#                                     usage event tagged source="forecast-daily"
#                                     and decrements item quantity by the
#                                     same amount. Triggered by the daily
#                                     Render cron (bagel-inventory-forecast-daily).
#   - /api/forecast/true-up           Operator posts a vendor on-hand
#                                     snapshot. We reverse every uncovered
#                                     "forecast-daily" entry since the prior
#                                     truth, post the actual usage as
#                                     source="vendor-truth", and set
#                                     quantity = reported_qty.
#
# Both write directly through load_usage/save_usage so they can tag entries
# with a custom `source` (the existing record_usage helper hard-codes the
# absence of one). The FIFO lot consumption logic in
# inventory_tracker.compute_lot_fifo_state already honors `reversed: true`
# and skips `source == "reversal"`, so the moving parts are minimal.


# ---------------------------------------------------------------------------
# API – Usage
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# API – Report
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Warehouse catalogue (authoritative list used by UI + seeds)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# API – Distributors (unified view across Cheney Brothers and US Foods)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# API – Sync (pull current on-hand from distributors)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Microsoft Graph webhook/subscription routes — moved to blueprints/webhooks.py.
#
# These three routes turn the Daily Production pipeline into a push model:
#   - /webhooks/graph/notifications   Graph -> us. New-message pings; we
#                                     fetch + parse + ingest within seconds
#                                     of the email landing in the inbox.
#   - /api/graph/subscriptions        POST = create subs for every mailbox
#                                     in MS365_USER. GET = list local state.
#   - /api/graph/subscriptions/renew  POST = PATCH each sub to push its
#                                     expiration out ~68h. Mail subs cap at
#                                     71h; a daily Render cron calls this.
#
# The webhook deliberately lives OUTSIDE /api/ so the _gate_writes middleware
# doesn't reject it — Graph won't send our INVENTORY_API_TOKEN header.
# Instead, every notification carries a clientState (set via
# GRAPH_SUB_CLIENT_STATE) which the handler verifies.
# ---------------------------------------------------------------------------

# Graph webhook + subscription routes now live in blueprints/webhooks.py.


if __name__ == "__main__":
    app.run(debug=False, port=5000)


