#!/usr/bin/env python3
"""Review fixes: Toast client + /api/report/toast-sales.
  * buckets / top_n are clamped and the store read always has a lower bound;
  * a batch past its budget stops in-flight paging;
  * >50 pages raises instead of returning a partial day;
  * fractional quantities are kept (summed as floats).
"""
import sys
import json
import threading
import urllib.error

sys.path.insert(0, ".")

import pytest

import inventory_tracker as it
from integrations import toast_api, sales_store

H = {"X-Inventory-Token": "tok"}


def _client(monkeypatch, pages, on_call=None):
    monkeypatch.setenv("TOAST_CLIENT_ID", "x")
    monkeypatch.setenv("TOAST_CLIENT_SECRET", "y")
    monkeypatch.setenv("TOAST_API_HOSTNAME", "https://toast.example")
    monkeypatch.setattr(toast_api, "_access_token", lambda: "tok")
    n = {"i": 0}

    class _R:
        def __init__(self, b): self.b = b
        def read(self): return self.b
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def urlopen(req, timeout=None):
        item = pages(n["i"]); n["i"] += 1
        if on_call:
            on_call(n["i"])
        if isinstance(item, Exception):
            raise item
        return _R(json.dumps(item).encode())
    monkeypatch.setattr(toast_api.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(toast_api.time, "sleep", lambda s: None)
    return n


def _order(qty=1.0, guid="i1"):
    return {"checks": [{"selections": [
        {"item": {"guid": guid}, "quantity": qty, "price": 1.0,
         "displayName": "Lox by the lb"}]}]}


def test_page_cap_raises_instead_of_returning_a_partial_day(monkeypatch):
    n = _client(monkeypatch, lambda i: [_order() for _ in range(100)])
    with pytest.raises(toast_api.ToastAPIError):
        toast_api.fetch_product_mix("g", "2026-11-10")
    assert n["i"] == toast_api._MAX_PAGES


def test_fractional_quantities_are_kept(monkeypatch):
    _client(monkeypatch, lambda i: [_order(0.5), _order(0.75)] if i == 0 else [])
    [row] = toast_api.fetch_product_mix("g", "2026-11-10")
    assert row["qty"] == pytest.approx(1.25)


def test_stop_event_ends_paging(monkeypatch):
    stop = threading.Event()
    n = _client(monkeypatch, lambda i: [_order() for _ in range(100)],
                on_call=lambda k: stop.set())
    with pytest.raises(toast_api.ToastFetchCancelled):
        toast_api.fetch_product_mix("g", "2026-11-10", stop=stop)
    assert n["i"] == 1                         # stopped before page 2


def test_stop_event_cuts_a_429_backoff(monkeypatch):
    stop = threading.Event()
    stop_after = threading.Timer(0.1, stop.set)
    err = urllib.error.HTTPError("u", 429, "err", {"Retry-After": "10"}, None)
    _client(monkeypatch, lambda i: err)
    stop_after.start()
    import time as _t
    t0 = _t.time()
    with pytest.raises(toast_api.ToastFetchCancelled):
        toast_api.fetch_product_mix("g", "2026-11-10", stop=stop)
    assert _t.time() - t0 < 2.0


def test_batch_sets_stop_for_stragglers(monkeypatch):
    seen = {}

    def fake(guid, date, name="", stop=None):
        seen[guid] = stop
        if guid == "slow":
            stop.wait(5)
        return []
    monkeypatch.setattr(toast_api, "fetch_product_mix", fake)
    res = toast_api.fetch_product_mix_batch_detailed(
        [("ok", "d", ""), ("slow", "d", "")], max_workers=2, timeout_s=0.2)
    assert res["timed_out"]
    assert seen["slow"] is not None and seen["slow"].is_set()


# --- /api/report/toast-sales ------------------------------------------------

@pytest.fixture
def report(monkeypatch):
    monkeypatch.setenv("INVENTORY_API_TOKEN", "tok")
    calls = []
    rows = []

    def load(since="", until="", restaurant_guid=""):
        calls.append((since, until))
        return list(rows)
    monkeypatch.setattr(it, "load_sales", load)
    from app import app
    return app.test_client(), calls, rows, monkeypatch


def test_buckets_are_clamped_and_reads_are_bounded(report):
    c, calls, rows, mp = report
    import datetime as d
    days = [(d.date(2026, 11, 30) - d.timedelta(days=7 * i)).isoformat()
            for i in range(60)]
    mp.setattr(sales_store, "dates", lambda: days)
    r = c.get("/api/report/toast-sales?period=week&buckets=100000&top_n=999999",
              headers=H)
    assert r.status_code == 200
    since, _ = calls[-1]
    assert since == days[25]          # the 26th newest week, not the whole store


def test_no_dates_still_reads_with_a_lower_bound(report):
    c, calls, rows, mp = report
    mp.setattr(sales_store, "dates", lambda: [])
    c.get("/api/report/toast-sales?period=month", headers=H)
    assert calls[-1][0]                # never since=""


def test_bad_end_date_is_a_400_not_a_full_read(report):
    c, calls, rows, mp = report
    r = c.get("/api/report/toast-sales?end_date=2026-13-45", headers=H)
    assert r.status_code == 400 and calls == []


def test_fractional_qty_survives_aggregation(report):
    c, calls, rows, mp = report
    mp.setattr(sales_store, "dates", lambda: ["2026-11-10"])
    rows.extend({"restaurant_guid": "g", "location": "X", "business_date": "2026-11-10",
                 "item_guid": "i", "item": "Lox", "menu_group": "Fish",
                 "qty": q, "gross": 1, "net": 1} for q in (0.5, 0.5, 0.25))
    j = c.get("/api/report/toast-sales?period=week&top_n=0", headers=H).get_json()
    [item] = j["buckets"][0]["items"]            # top_n=0 clamps to 1
    assert item["qty"] == 1.25


def test_hyphenated_location_name_is_not_treated_as_a_guid(report):
    c, calls, rows, mp = report
    mp.setattr(sales_store, "dates", lambda: ["2026-11-10"])
    for loc in ("Palm Beach Gardens - Avenir Center", "Pinecrest"):
        rows.append({"restaurant_guid": loc[:4], "location": loc,
                     "business_date": "2026-11-10", "item_guid": "i",
                     "item": loc, "menu_group": "", "qty": 1, "gross": 1, "net": 1})
    j = c.get("/api/report/toast-sales?period=week&location=Gardens - Avenir",
              headers=H).get_json()
    assert [i["item"] for i in j["buckets"][0]["items"]] == [
        "Palm Beach Gardens - Avenir Center"]


def test_is_guid():
    from blueprints.reporting import _is_guid
    assert _is_guid("e3a1b2c4-1234-4abc-9def-0123456789ab")
    assert not _is_guid("Palm Beach Gardens - Avenir Center")
    assert not _is_guid("x" * 36)
