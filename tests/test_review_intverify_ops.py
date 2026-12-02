"""Operator-facing regressions (int-verify review of the combined fixes).

* Daily Production senders: the M365 tenant alias (name@ms.hhbagels.com) of
  an allowed sender is allowed; a refused "Daily Production" email raises a
  production-sender-refused issue instead of being skipped silently.
* Chefs Warehouse: a ship+transit estimate dated before
  CW_ESTIMATE_ARRIVAL_CUTOFF keeps the old "passed date = arrived" rule.
* /api/email/send dry_run runs the reply-target check.
* SFTP inventory files with no as-of date are dated by their MDTM time.
* cheney_stock_ocr --commit without --sent drops only the undated on-hand
  rows; the usage still posts.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from core import auth
from core import feed_health
from test_po_operator_paths import H, _day, _ledger, env  # noqa: F401 (fixture)
from test_review_intbackend_email_reply import H as HE, _ea, _reply, mail  # noqa: F401

ROOT = Path(__file__).resolve().parent.parent


# --- 7. production senders ------------------------------------------------------

def test_tenant_alias_of_an_allowed_sender_is_allowed(monkeypatch):
    monkeypatch.delenv("PRODUCTION_SENDERS", raising=False)
    assert auth.production_sender_allowed("gabo@ms.hhbagels.com")
    assert auth.production_sender_allowed("Isaiah@MS.hhbagels.com")
    assert not auth.production_sender_allowed("anyone@ms.hhbagels.com")
    assert not auth.production_sender_allowed("gabo@evil.ms.hhbagels.com")
    monkeypatch.setenv("PRODUCTION_SENDERS", "bakery@hhbagels.com")
    assert auth.production_sender_allowed("bakery@ms.hhbagels.com")
    assert not auth.production_sender_allowed("gabo@ms.hhbagels.com")


def test_webhook_refusal_raises_an_issue(monkeypatch):
    from test_review_intbackend_production_senders import _notify
    import integrations.graph_subscriptions as gs
    import integrations.production_store as ps
    import integrations.production_pdf_parser as pp
    from test_review_intbackend_production_senders import CS, TEXT
    monkeypatch.setattr(ps, "ledger_po_index", lambda ledger=None: {})
    monkeypatch.setenv("GRAPH_SUB_CLIENT_STATE", CS)
    monkeypatch.delenv("PRODUCTION_SENDERS", raising=False)
    monkeypatch.setattr(pp, "_extract_text", lambda b: TEXT)
    monkeypatch.setattr(gs.EmailInboxClient, "_ms365_token", lambda self: "tok")
    monkeypatch.setattr(gs, "_fetch_first_pdf", lambda u, m, t: b"%PDF")
    out = _notify(monkeypatch, "Baker@hhbagels.com")
    assert out["ingested"] == 0
    issues = feed_health.snapshot().get("issues") or {}
    assert "production-sender-refused:baker@hhbagels.com" in issues
    # the tenant alias of a listed sender is ingested
    assert _notify(monkeypatch, "gabo@ms.hhbagels.com", mid="<w9>")["ingested"] == 1


def test_mailbox_scan_refusal_raises_an_issue(monkeypatch):
    import blueprints.production as bp
    from app import app
    from integrations.email_scanner import EmailInboxClient
    monkeypatch.setenv("MS365_USER", "jd@hhbagels.com")
    monkeypatch.setenv("INVENTORY_API_TOKEN", "k")
    monkeypatch.delenv("PRODUCTION_SENDERS", raising=False)
    monkeypatch.setattr(EmailInboxClient, "_ms365_token", lambda self: "tok")
    monkeypatch.setattr(bp, "_excluded_folder_ids", lambda c, t, u: set())

    def msg(i, sender, subject="Daily Production"):
        return {"id": f"m{i}", "subject": subject,
                "from": {"emailAddress": {"address": sender}},
                "receivedDateTime": "2026-11-30T12:00:00Z",
                "internetMessageId": f"<p{i}>", "parentFolderId": "inbox"}
    monkeypatch.setattr(bp, "_graph_page", lambda url, token, **kw: {"value": [
        msg(1, "gabo@ms.hhbagels.com"), msg(2, "newbaker@hhbagels.com"),
        msg(3, "someone@hhbagels.com", subject="Lunch")]})
    monkeypatch.setattr(EmailInboxClient, "_graph_get",
                        lambda self, url, token: (json.dumps({"value": []}).encode(), {}))
    with app.test_request_context(json={"dry_run": True},
                                  headers={"X-Inventory-Token": "k"}):
        out = bp.api_production_scan().get_json()
    assert out["messages_qualifying"] == 1            # the tenant alias
    issues = feed_health.snapshot().get("issues") or {}
    assert "production-sender-refused:newbaker@hhbagels.com" in issues
    assert not any("someone@" in k for k in issues)   # not a production email


# --- 8. CW ship+transit grandfathering -----------------------------------------

def test_cw_arrival_source_rule():
    from blueprints.pos import CW_ESTIMATE_ARRIVAL_CUTOFF, cw_arrival_source_ok
    assert CW_ESTIMATE_ARRIVAL_CUTOFF == "2026-12-02"
    assert cw_arrival_source_ok(None, "2026-12-10")
    assert cw_arrival_source_ok("operator", "2026-12-10T00:00:00")
    assert cw_arrival_source_ok("ship+transit", "2026-11-28T00:00:00")
    assert not cw_arrival_source_ok("ship+transit", "2026-12-02T00:00:00")
    assert not cw_arrival_source_ok("ship+transit", "")
    assert not cw_arrival_source_ok("", "2026-11-28")


def test_pre_cutoff_ship_transit_cw_po_stays_arrived(env, monkeypatch):
    import blueprints.pos as P
    it, _sync, c = env
    base = {"warehouse": "Hanover, MD", "ordered_at": f"{_day(-20)}T00:00:00",
            "lines": [{"variety": "Plain", "qty": 56}]}
    it.save_chefs_warehouse_pos([dict(base, po_number="1300009",
                                      ship_date=f"{_day(-10)}T00:00:00",
                                      arrival_date="2026-11-20T00:00:00",
                                      arrival_source="ship+transit")])

    def status():
        pos = c.get("/api/chefs-warehouse/pos?status=all", headers=H).get_json()["pos"]
        return next(p["status"] for p in pos if p["po_number"] == "1300009")
    assert status() == "arrived" and _ledger("1300009")["status"] == "arrived"
    monkeypatch.setattr(P, "CW_ESTIMATE_ARRIVAL_CUTOFF", "2026-11-01")
    assert status() == "pending" and _ledger("1300009")["status"] == "in_transit"


# --- 9. email dry run runs the reply-target check -------------------------------

def test_dry_run_reply_is_refused_like_the_real_send(mail):
    c, st = mail
    st["orig"] = {"from": _ea("jd@hhbagels.com"),
                  "toRecipients": [_ea("gabo@hhbagels.com")]}
    r = c.post("/api/email/send", headers=HE, json=_reply(dry_run=True))
    assert r.status_code == 400 and r.get_json()["ok"] is False
    assert not any(u.endswith("/createReply") for _, u, _ in st["calls"])
    st["orig"] = {"from": _ea("jd@hhbagels.com"),
                  "toRecipients": [_ea("MFiltidor@chefswarehouse.com")]}
    d = c.post("/api/email/send", headers=HE, json=_reply(dry_run=True)).get_json()
    assert d["ok"] is True and d["dry_run"] is True and d["sent"] is False
    assert not any(m == "POST" for m, _, _ in st["calls"])   # nothing sent


# --- 12. SFTP MDTM dates an undated inventory file ------------------------------

def test_sftp_inventory_file_without_a_date_uses_its_mdtm_time():
    from integrations import sftp_inbox as S
    csv = b"variety,warehouse,quantity\nPlain,Ocala,30\n"
    events, errors = S._parse_file("Cheney Brothers", "inventory",
                                   "cheney_inventory.csv", csv, "20261130143000")
    assert len(events) == 1, errors
    assert events[0]["count_date"] == ""
    assert events[0]["source_received_at"] == "2026-11-30T14:30:00Z"
    # no MDTM either: still skipped as undated
    events, errors = S._parse_file("Cheney Brothers", "inventory",
                                   "cheney_inventory.csv", csv, "")
    assert events == [] and any("no as-of date" in e for e in errors)


def test_mdtm_dated_event_gets_its_count_date_from_the_fallback():
    import sync_inventory as sync
    from integrations.base import SyncItem
    from integrations.email_scanner import EmailEvent
    evt = EmailEvent(event_type="on_hand",
                     item=SyncItem(quantity=30.0, distributor="Cheney Brothers"),
                     source_message_id="sftp:x#1", source_subject="s",
                     po_number="", po_revision="", count_date="",
                     source_received_at="2026-11-30T14:30:00Z")
    assert sync._with_count_date_fallback(evt).count_date == "2026-11-30T14:30:00Z"


# --- 14. cheney_stock_ocr without --sent ----------------------------------------

def test_cheney_ocr_commit_without_sent_posts_usage(monkeypatch, tmp_path):
    sys.path.insert(0, str(ROOT / "scripts"))
    import cheney_stock_ocr as O
    f = tmp_path / "Ocala.xlsx"
    f.write_bytes(b"x")
    item = {"variety": "Plain", "quantity": 12, "distributor": "Cheney Brothers",
            "warehouse": "Ocala, FL"}
    events = [
        {"event_type": "on_hand", "item": dict(item), "_min_score": 1.0},
        {"event_type": "usage_rate", "item": dict(item, weekly_usage=8.0),
         "count_date": "2026-11-28", "_min_score": 1.0, "_cases": 8},
    ]
    monkeypatch.setattr(O, "extract_facility",
                        lambda data, name, sent_at="": ("Ocala, FL", "2026-11-28",
                                                        [dict(e) for e in events], [], []))
    posted = []
    monkeypatch.setattr(O, "_post", lambda base, token, evs, dry_run: (
        posted.append(evs) or {"reports": [{"updated": 1}]}))
    rc = O.main([str(f), "--commit", "--api-token", "t", "--app-url", "https://x.example"])
    assert rc == 0
    assert [e["event_type"] for e in posted[0]] == ["usage_rate"]
    # only undated on-hand and nothing else: nothing to commit -> refused
    monkeypatch.setattr(O, "extract_facility",
                        lambda data, name, sent_at="": ("Ocala, FL", "", [dict(events[0])],
                                                        [], []))
    assert O.main([str(f), "--commit", "--api-token", "t"]) == 2


@pytest.fixture(autouse=True)
def _no_real_token(monkeypatch):
    monkeypatch.delenv("INVENTORY_API_TOKENS", raising=False)
