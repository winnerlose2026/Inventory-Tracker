"""2026-12 review fixes to POST /api/pos/delivery/sync-threads:

* a dry run writes nothing (tracking, thread cache, feed health), sends no
  pickup notice and labels nothing -- it reports what it would do;
* a bad body is a 400 and leaves the feed health alone;
* Graph $search paging stops at the lookback instead of reporting a
  "truncated" (partial) read once the mailbox holds >600 hits;
* the bakery's pickup notice is sent with the data lock released;
* a date-only pickup is "still ahead" until its day ends in New York.
"""
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, ".")
sys.path.insert(0, "tests")

import inventory_tracker as it
from integrations import po_delivery as D
from test_po_delivery import BELINDA, NOW, REQUEST_1012, _inv, _routes
from test_delivery_forked_threads import BASE, _msg
from test_delivery_server_confirm import _scheduled

H = {"X-Inventory-Token": "tok"}


def _future_sched():
    rec = _scheduled()
    rec["delivery_appt"] = "2026-10-20T08:00:00-05:00"
    return rec


def _setup(monkeypatch, pages, tracking=None):
    """sync-threads wired to a fake Graph that answers ``pages`` (a function
    url -> page) and records feed-health / mail / label calls."""
    import blueprints.delivery as B
    import blueprints.email as E
    c, store = _routes(monkeypatch, _inv(eta="2026-10-10T00:00:00"),
                       tracking if tracking is not None else {"393072B2": _future_sched()},
                       synced={})
    import copy
    # like the real file: every load is a fresh copy, so only a save changes it
    monkeypatch.setattr(it, "load_po_delivery", lambda: copy.deepcopy(store["tracking"]))
    store["threads_saved"] = 0
    real_save = it.save_po_delivery_threads

    def save_threads(d):
        store["threads_saved"] += 1
        real_save(d)
    monkeypatch.setattr(it, "save_po_delivery_threads", save_threads)
    tracking_saves = []
    real_save_t = it.save_po_delivery
    monkeypatch.setattr(it, "save_po_delivery",
                        lambda d: (tracking_saves.append(1), real_save_t(d))[1])
    store["tracking_saves"] = tracking_saves
    monkeypatch.setenv("MS365_USER", "JD@ms.hhbagels.com")
    monkeypatch.setattr(E, "_graph_token", lambda: "g")
    store["urls"] = []

    def graph(url, token, extra=None, timeout=30):
        store["urls"].append(url)
        return pages(url)
    monkeypatch.setattr(E, "_graph_json", graph)
    feeds, mails, labels = [], [], []
    monkeypatch.setattr(B, "_record_feed", lambda *a, **k: feeds.append((a, k)))
    monkeypatch.setattr(B, "_send_new_mail",
                        lambda *a: mails.append(getattr(it._LOCK_STATE, "depth", 0)))
    monkeypatch.setattr(B, "_start_labeling", lambda *a: labels.append(a))
    store.update(feeds=feeds, mails=mails, labels=labels)
    return c, store


def _msgs():
    return [_msg("req", 70, "Isaiah@hhbagels.com", REQUEST_1012, BASE, "conv1"),
            _msg("bm", 2, BELINDA, "PO#393072B2-Pickup 1100AM/17th and delivery "
                 "1000AM/20th\nBelinda Morris", BASE, "conv1")]


# --- 5. dry run --------------------------------------------------------------

def test_a_dry_run_sync_writes_nothing_and_mails_nobody(monkeypatch):
    msgs = _msgs()
    c, store = _setup(monkeypatch, lambda url: {"value": msgs})
    import copy
    before = copy.deepcopy(store["tracking"])
    out = c.post("/api/pos/delivery/sync-threads", json={"dry_run": True},
                 headers=H).get_json()
    assert out["ok"] and out["dry_run"], out
    assert store["threads_saved"] == 0 and store["tracking_saves"] == []
    assert store["tracking"] == before
    assert store["feeds"] == [] and store["mails"] == [] and store["labels"] == []
    # ... but it says what it would do
    assert [p["po_number"] for p in out["pickups_by_server"]] == ["393072B2"]
    assert out["threads"] and out["threads"][0]["open_pos"][0]["po_number"] == "393072B2"


def test_a_real_sync_still_saves_records_and_tells_the_bakery(monkeypatch):
    msgs = _msgs()
    c, store = _setup(monkeypatch, lambda url: {"value": msgs})
    out = c.post("/api/pos/delivery/sync-threads", json={}, headers=H).get_json()
    assert out["ok"] and not out["dry_run"]
    assert store["threads_saved"] == 1 and store["feeds"]
    assert out["pickup_notice"]["sent"] is True
    # 11. the Graph send ran with the data lock released
    assert store["mails"] == [0]
    assert store["tracking"]["393072B2"]["pickup_notice"]["pickup_at"] == \
        "2026-10-17T11:00:00-04:00"


def test_a_failed_pickup_notice_is_rolled_back_outside_the_lock(monkeypatch):
    import blueprints.delivery as B
    msgs = _msgs()
    c, store = _setup(monkeypatch, lambda url: {"value": msgs})
    depth = []

    def boom(*a):
        depth.append(getattr(it._LOCK_STATE, "depth", 0))
        raise RuntimeError("graph 503")
    monkeypatch.setattr(B, "_send_new_mail", boom)
    out = c.post("/api/pos/delivery/sync-threads", json={}, headers=H).get_json()
    assert depth == [0]
    assert out["pickup_notice"]["sent"] is False and out["pickup_notice"]["error"]
    assert "pickup_notice" not in store["tracking"]["393072B2"]   # retried next sync


# --- 13. bad input ---------------------------------------------------------------

def test_bad_lookback_is_a_400_and_not_a_failed_feed(monkeypatch):
    c, store = _setup(monkeypatch, lambda url: {"value": []})
    for body in ({"lookback_days": "abc"}, {"lookback_days": [1]}, [1, 2]):
        r = c.post("/api/pos/delivery/sync-threads", json=body, headers=H)
        assert r.status_code == 400, body
    assert store["feeds"] == [] and store["urls"] == []


# --- 6. paging ---------------------------------------------------------------------

def _paged(n_pages, step_days):
    """Graph pages of 100 messages, newest first, ``step_days`` per page."""
    def pages(url):
        i = int(url.rsplit("page=", 1)[1]) if "page=" in url else 0
        sent = (NOW - timedelta(days=i * step_days + 1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        page = {"value": [{"id": f"m{i}-{j}", "subject": "Something else",
                           "conversationId": "x", "sentDateTime": sent,
                           "internetMessageId": f"<m{i}-{j}>",
                           "from": {"emailAddress": {"address": "a@b.com"}},
                           "uniqueBody": {"content": ""}} for j in range(100)]}
        if i + 1 < n_pages:
            page["@odata.nextLink"] = f"https://graph.microsoft.com/v1.0/next?page={i + 1}"
        return page
    return pages


def test_paging_stops_at_the_lookback_instead_of_reporting_truncated(monkeypatch):
    import blueprints.delivery as B
    # 20 pages exist, 10 days apart: only the first 5 are inside 45 days
    _setup(monkeypatch, _paged(20, 10))
    store_urls = []
    import blueprints.email as E
    real = E._graph_json
    monkeypatch.setattr(E, "_graph_json", lambda *a, **k: (store_urls.append(a[0]), real(*a, **k))[1])
    monkeypatch.setattr(B, "_now", lambda: NOW)
    _msgs_, errors = B._fetch_thread_messages(45)
    assert errors == [], errors
    assert len(store_urls) <= 6


def test_a_mailbox_with_more_than_the_cap_inside_the_lookback_is_still_partial(monkeypatch):
    import blueprints.delivery as B
    _setup(monkeypatch, _paged(20, 0))          # everything within the lookback
    _msgs_, errors = B._fetch_thread_messages(45)
    assert errors and "truncated" in errors[0]


# --- 15. date-only pickup in New York time -----------------------------------------

def test_date_only_pickup_is_ahead_until_the_day_ends_in_new_york(monkeypatch):
    import blueprints.delivery as B
    rec = _future_sched()
    rec["pickup_at"] = "2026-11-16"
    c, store = _routes(monkeypatch, _inv(), {"393072B2": rec}, synced={})
    mails = []
    monkeypatch.setattr(B, "_send_new_mail", lambda *a: mails.append(a))
    # 9 PM in New York on 11/16 = 02:00 UTC on 11/17
    monkeypatch.setattr(B, "_now", lambda: datetime(2026, 11, 17, 2, 0, tzinfo=timezone.utc))
    out = B._send_pickup_notices()
    assert out["sent"] and out["po_numbers"] == ["393072B2"], out
    # 1 AM 11/17 in New York: the day is over
    store["tracking"]["393072B2"].pop("pickup_notice", None)
    monkeypatch.setattr(B, "_now", lambda: datetime(2026, 11, 17, 6, 0, tzinfo=timezone.utc))
    assert B._send_pickup_notices()["po_numbers"] == []
    assert B._pickup_day_end("2026-11-16") == datetime(2026, 11, 17, 5, 0, tzinfo=timezone.utc)
    assert D.PICKUP_ORIGIN_TZ == "America/New_York"
