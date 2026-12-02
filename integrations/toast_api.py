"""Toast Standard API client for live product-mix fetching.

This is a thin wrapper used by /api/report/toast-sales when the user
picks a date whose week isn't yet cached in sales.json. It pages through
the Orders Bulk API for a single (restaurant_guid, business_date) and
aggregates selections into the same row shape the cached store uses.

Env vars expected on Render:
  TOAST_CLIENT_ID
  TOAST_CLIENT_SECRET
  TOAST_API_HOSTNAME       e.g. https://ws-api.toasttab.com
  TOAST_USER_ACCESS_TYPE   defaults to TOAST_MACHINE_CLIENT

If any of those are missing the module's public functions raise
ToastClientNotConfigured so callers can degrade gracefully instead of
crashing the request.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed


class ToastClientNotConfigured(RuntimeError):
    """Raised when TOAST_CLIENT_ID/SECRET/HOSTNAME aren't set."""


class ToastAPIError(RuntimeError):
    """Raised when Toast returns a non-2xx response we can't recover from."""


#: 429 handling: how many times one request is retried, and the longest a
#: single Retry-After is honoured (a longer one fails the pair; the next
#: pull retries it).
_RETRY_429_ATTEMPTS = 3
_RETRY_AFTER_CAP_S = 20.0

#: Most ordersBulk pages read for one (restaurant, day). Hitting it means the
#: day was NOT read completely, so it raises instead of returning a partial
#: day that would then replace the stored one.
_MAX_PAGES = 50


class ToastFetchCancelled(ToastAPIError):
    """The batch this fetch belonged to ran out of time; stop paging."""


def _check_stop(stop) -> None:
    if stop is not None and stop.is_set():
        raise ToastFetchCancelled("Toast fetch cancelled: batch time budget spent")


def _config() -> dict:
    cid    = os.environ.get("TOAST_CLIENT_ID", "").strip()
    secret = os.environ.get("TOAST_CLIENT_SECRET", "").strip()
    host   = os.environ.get("TOAST_API_HOSTNAME", "").strip().rstrip("/")
    if not (cid and secret and host):
        raise ToastClientNotConfigured(
            "Toast not configured: set TOAST_CLIENT_ID, "
            "TOAST_CLIENT_SECRET, and TOAST_API_HOSTNAME on the service.")
    return {
        "client_id":     cid,
        "client_secret": secret,
        "host":          host,
        "user_access":   os.environ.get("TOAST_USER_ACCESS_TYPE",
                                        "TOAST_MACHINE_CLIENT").strip(),
    }


_token_lock = threading.Lock()
_token_cache: dict = {"access_token": None, "expires_at": 0.0}


def _access_token() -> str:
    """Fetch + cache a Toast OAuth token. Refresh ~5 minutes before
    expiry to avoid mid-request 401s."""
    cfg = _config()
    with _token_lock:
        now = time.time()
        if _token_cache["access_token"] and now < _token_cache["expires_at"]:
            return _token_cache["access_token"]
        payload = json.dumps({
            "clientId":       cfg["client_id"],
            "clientSecret":   cfg["client_secret"],
            "userAccessType": cfg["user_access"],
        }).encode()
        req = urllib.request.Request(
            f"{cfg['host']}/authentication/v1/authentication/login",
            data=payload, method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                body = json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode()[:300]
            except Exception:
                pass
            raise ToastAPIError(
                f"Toast auth failed: HTTP {e.code} {e.reason} - "
                f"{detail}") from e
        token_obj = (body or {}).get("token") or {}
        access    = token_obj.get("accessToken")
        ttl_s     = int(token_obj.get("expiresIn") or 0)
        if not access:
            raise ToastAPIError(f"Toast auth returned no accessToken: {body}")
        _token_cache["access_token"] = access
        _token_cache["expires_at"]   = now + max(60, (ttl_s or 3600) - 300)
        return access


def _get(path: str, params: dict, restaurant_guid: str, stop=None) -> dict:
    """GET a Toast Standard API path with auth + Toast-Restaurant-External-ID
    header. Returns parsed JSON. Retries once on 401 (stale token).

    ``stop`` (a threading.Event) cancels the call between attempts and
    during a 429 back-off: the batch sets it when its time budget is spent.
    """
    cfg = _config()
    qs = "&".join(f"{k}={urllib.request.quote(str(v))}"
                  for k, v in (params or {}).items() if v is not None)
    url = f"{cfg['host']}{path}"
    if qs:
        url = f"{url}?{qs}"

    def _do(token: str):
        req = urllib.request.Request(
            url, headers={
                "Authorization":                f"Bearer {token}",
                "Toast-Restaurant-External-ID": restaurant_guid,
            },
        )
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode() or "null")

    def _fail(e):
        body = ""
        try:
            body = e.read().decode()[:300]
        except Exception:
            pass
        raise ToastAPIError(
            f"Toast {path} failed: HTTP {e.code} {e.reason} - {body}") from e

    refreshed = False
    for attempt in range(1, _RETRY_429_ATTEMPTS + 1):
        _check_stop(stop)
        try:
            return _do(_access_token())
        except urllib.error.HTTPError as e:
            if e.code == 401 and not refreshed:
                # Stale token: drop it and try once more.
                refreshed = True
                with _token_lock:
                    _token_cache["access_token"] = None
                    _token_cache["expires_at"]   = 0.0
                try:
                    return _do(_access_token())
                except urllib.error.HTTPError as e2:
                    _fail(e2)
            if e.code == 429 and attempt < _RETRY_429_ATTEMPTS:
                # Rate limited: wait as long as Toast asks (bounded), retry.
                try:
                    wait = float((e.headers or {}).get("Retry-After") or 0)
                except (TypeError, ValueError):
                    wait = 0.0
                wait = wait or float(2 ** attempt)
                if wait > _RETRY_AFTER_CAP_S:
                    _fail(e)
                if stop is not None:
                    if stop.wait(wait):
                        _check_stop(stop)
                else:
                    time.sleep(wait)
                continue
            # A 404 is NOT "no orders that day". It used to return [] here,
            # and the caller then remembered the day as empty forever; a
            # wrong/unpublished restaurant GUID or a Toast outage looked
            # like a store with no sales. Fail the pair so it is retried.
            _fail(e)
    raise ToastAPIError(f"Toast {path} failed: still rate limited after retries")


def _yyyymmdd(date_iso: str) -> str:
    return date_iso.replace("-", "")


def fetch_product_mix(restaurant_guid: str, business_date: str,
                      location_name: str = "", stop=None) -> list:
    """Return aggregated product-mix rows for one (restaurant, business_date).

    Row shape matches /api/sales/ingest:
      {restaurant_guid, location, business_date, item_guid, item,
       menu_group, qty, gross, net}

    Walks /orders/v2/ordersBulk pages and sums selections by item_guid.
    Voided + deleted selections are ignored. Returns [] when Toast has
    no orders for that date. Quantities are summed as floats (by-weight
    items sell fractions); callers round for display.

    Raises ToastAPIError when the day has more than _MAX_PAGES pages (a
    partial day must not replace the stored one) and ToastFetchCancelled
    once ``stop`` is set.
    """
    if not restaurant_guid or not business_date:
        return []

    yyyymmdd = _yyyymmdd(business_date)
    page = 1
    page_size = 100
    by_item: dict = {}

    while True:
        _check_stop(stop)
        body = _get(
            "/orders/v2/ordersBulk",
            {"businessDate": yyyymmdd,
             "pageSize":     page_size,
             "page":         page},
            restaurant_guid,
            stop=stop,
        )
        orders = body if isinstance(body, list) else (body or {}).get("orders") or []
        if not orders:
            break

        for order in orders:
            if order.get("voided") or order.get("deleted"):
                continue
            for check in (order.get("checks") or []):
                if check.get("voided") or check.get("deleted"):
                    continue
                for sel in (check.get("selections") or []):
                    if sel.get("voided") or sel.get("deleted"):
                        continue
                    item_guid  = ((sel.get("item")      or {}).get("guid")
                                  or sel.get("itemGuid"))
                    menu_group = ((sel.get("itemGroup") or {}).get("name")
                                  or (sel.get("salesCategory") or {}).get("name")
                                  or "")
                    if not item_guid:
                        continue
                    qty   = float(sel.get("quantity")          or 0)
                    price = float(sel.get("price")             or 0)
                    pre_d = float(sel.get("preDiscountPrice")  or price)
                    name  = sel.get("displayName") or sel.get("name") or ""

                    slot = by_item.setdefault(item_guid, {
                        "restaurant_guid": restaurant_guid,
                        "location":        location_name,
                        "business_date":   business_date,
                        "item_guid":       item_guid,
                        "item":            name,
                        "menu_group":      menu_group,
                        "qty":             0.0,
                        "gross":           0.0,
                        "net":             0.0,
                    })
                    slot["qty"]   += qty
                    slot["gross"] += pre_d
                    slot["net"]   += price
                    if not slot["item"] and name:
                        slot["item"] = name
                    if not slot["menu_group"] and menu_group:
                        slot["menu_group"] = menu_group

        if len(orders) < page_size:
            break
        if page >= _MAX_PAGES:
            raise ToastAPIError(
                f"Toast ordersBulk for {restaurant_guid} {business_date} has "
                f"more than {_MAX_PAGES} pages; not storing a partial day")
        page += 1

    return list(by_item.values())


def fetch_product_mix_batch_with_status(pairs, max_workers: int = 6,
                                        timeout_s: float = 28.0) -> tuple:
    """Fetch product mix for many (restaurant_guid, business_date,
    location_name) tuples concurrently. Returns (rows, the set of
    (restaurant_guid, business_date) pairs whose fetch COMPLETED (rows or
    genuinely no orders)).

    The Report tab needs this to tell "Toast says no sales that day" (safe to
    remember as empty) from "that request failed / timed out" (retry next
    view): both used to come back as simply no rows."""
    res = fetch_product_mix_batch_detailed(pairs, max_workers=max_workers,
                                           timeout_s=timeout_s)
    return res["rows"], res["ok_pairs"]


def fetch_product_mix_batch_detailed(pairs, max_workers: int = 6,
                                     timeout_s: float = 28.0) -> dict:
    """Fetch many (restaurant_guid, business_date, location_name) tuples and
    say exactly what happened to each:

        {"rows": [...], "ok_pairs": {(guid, date)}, "failed_pairs": [(guid,
         date, name, why)], "requested": N, "error": "" | "N of M
         location-days failed", "timed_out": bool}

    ``timeout_s`` BOUNDS the call. The old ``with ThreadPoolExecutor`` block
    waited for every in-flight request on exit, so a 28 s budget could run
    for minutes; and when everything failed the caller got [] with no error
    and reported "no new orders". Completed results are always kept.
    """
    pairs = list(pairs)
    out: list = []
    ok_pairs: set = set()
    failed: list = []
    if not pairs:
        return {"rows": out, "ok_pairs": ok_pairs, "failed_pairs": failed,
                "requested": 0, "error": "", "timed_out": False}
    timed_out = False
    # Set when the budget is spent: in-flight fetches stop before their next
    # page / 429 back-off instead of paging on in the background.
    stop = threading.Event()
    ex = ThreadPoolExecutor(max_workers=max_workers)
    futures = {
        ex.submit(fetch_product_mix, guid, date, name, stop=stop): (guid, date, name)
        for (guid, date, name) in pairs
    }
    done: set = set()
    try:
        for fut in as_completed(futures, timeout=timeout_s):
            guid, date, name = futures[fut]
            done.add(fut)
            try:
                out.extend(fut.result() or [])
                ok_pairs.add((guid, date))
            except Exception as e:
                failed.append((guid, date, name, type(e).__name__))
                print(f"[toast_api] fetch failed "
                      f"{name or guid} {date}: {e}", file=sys.stderr)
    except Exception as e:      # concurrent.futures.TimeoutError
        timed_out = True
        print(f"[toast_api] batch fetch stopped at its {timeout_s:.0f}s budget: "
              f"{type(e).__name__}", file=sys.stderr)
    finally:
        # Do NOT wait for stragglers: cancel what hasn't started, tell the
        # in-flight ones to stop at their next page, and let a request that
        # is mid-socket die on its own 20 s timeout.
        stop.set()
        ex.shutdown(wait=False, cancel_futures=True)
    for fut, (guid, date, name) in futures.items():
        if fut not in done:
            failed.append((guid, date, name, "timed out"))
    error = (f"{len(failed)} of {len(pairs)} location-days failed" if failed else "")
    return {"rows": out, "ok_pairs": ok_pairs, "failed_pairs": failed,
            "requested": len(pairs), "error": error, "timed_out": timed_out}


def is_configured() -> bool:
    """True when all required env vars are present. Lets the caller
    fall through to cache-only behavior without raising."""
    try:
        _config()
        return True
    except ToastClientNotConfigured:
        return False
