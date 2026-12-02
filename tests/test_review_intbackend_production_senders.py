"""Daily Production ingest takes only PRODUCTION_SENDERS (core.auth), not any
hhbagels.com From; the production admin repair routes need an admin."""
import json

import pytest

import inventory_tracker as it
import integrations.graph_subscriptions as gs
import integrations.production_store as ps
from core import auth

CS = "secret-state"
TEXT = ("CS Count SKU\n24 CS ASSORTED\n56 CS PARB-PLAIN\n80 Total CasesOCALA.PO.054511000001\n"
        "Lot#\n115010012026\n")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(ps, "ledger_po_index", lambda ledger=None: {})
    monkeypatch.setenv("GRAPH_SUB_CLIENT_STATE", CS)
    monkeypatch.delenv("PRODUCTION_SENDERS", raising=False)
    import integrations.production_pdf_parser as pp
    monkeypatch.setattr(pp, "_extract_text", lambda b: TEXT)
    monkeypatch.setattr(gs.EmailInboxClient, "_ms365_token", lambda self: "tok")
    monkeypatch.setattr(gs, "_fetch_first_pdf", lambda u, m, t: b"%PDF")
    return monkeypatch


def _notify(monkeypatch, sender, mid="<w1>"):
    monkeypatch.setattr(gs, "_fetch_message", lambda u, m, t: {
        "subject": "Daily Production OCALA.PO.054511000001",
        "from": {"emailAddress": {"address": sender}},
        "receivedDateTime": "2026-10-02T15:00:00Z", "hasAttachments": True,
        "internetMessageId": mid})
    return gs.handle_notification({"value": [{"clientState": CS,
                                              "resource": "Users/u-1/Messages/g-1"}]})


def test_webhook_refuses_an_unlisted_hhbagels_sender(env):
    out = _notify(env, "anyone@hhbagels.com")
    assert out["ingested"] == 0 and it.load_production() == []
    assert any(s.get("status") == "sender-not-allowed" for s in out.get("summary") or [])


def test_webhook_takes_a_listed_sender_and_honours_the_env(env):
    assert _notify(env, "Gabo@hhbagels.com")["ingested"] == 1
    env.setenv("PRODUCTION_SENDERS", "bakery@hhbagels.com")
    assert _notify(env, "gabo@hhbagels.com", mid="<w2>")["ingested"] == 0
    assert _notify(env, "bakery@hhbagels.com", mid="<w3>")["ingested"] == 1


def test_mailbox_scan_counts_only_listed_senders(monkeypatch):
    import blueprints.production as bp
    from app import app
    from integrations.email_scanner import EmailInboxClient
    monkeypatch.setenv("MS365_USER", "jd@hhbagels.com")
    monkeypatch.setenv("INVENTORY_API_TOKEN", "k")
    monkeypatch.delenv("PRODUCTION_SENDERS", raising=False)
    monkeypatch.setattr(EmailInboxClient, "_ms365_token", lambda self: "tok")
    monkeypatch.setattr(bp, "_excluded_folder_ids", lambda c, t, u: set())

    def msg(i, sender):
        return {"id": f"m{i}", "subject": "Daily Production",
                "from": {"emailAddress": {"address": sender}},
                "receivedDateTime": "2026-11-30T12:00:00Z",
                "internetMessageId": f"<p{i}>", "parentFolderId": "inbox"}
    monkeypatch.setattr(bp, "_graph_page", lambda url, token, **kw: {"value": [
        msg(1, "gabo@hhbagels.com"), msg(2, "someone@hhbagels.com"),
        msg(3, "x@ms.hhbagels.com")]})
    monkeypatch.setattr(EmailInboxClient, "_graph_get",
                        lambda self, url, token: (json.dumps({"value": []}).encode(), {}))
    with app.test_request_context(json={"dry_run": True},
                                  headers={"X-Inventory-Token": "k"}):
        out = bp.api_production_scan().get_json()
    assert out["messages_qualifying"] == 1


@pytest.mark.parametrize("route", ["/api/admin/production/renormalize-varieties",
                                   "/api/admin/production/reclassify",
                                   "/api/admin/production/repair"])
def test_production_admin_routes_need_an_admin(route, monkeypatch):
    from app import app
    monkeypatch.setenv("INVENTORY_API_TOKEN", "master")
    monkeypatch.setenv("INVENTORY_USERNAMES", "jd,jay")
    monkeypatch.setenv("INVENTORY_PASSWORD", "pw1")
    monkeypatch.setenv("INVENTORY_ADMINS", "jd")
    for n in ("INVENTORY_API_TOKENS", "SESSION_REQUIRE_PWV"):
        monkeypatch.delenv(n, raising=False)
    app.config["TESTING"] = True
    c = app.test_client()
    with c.session_transaction() as s:
        s["user"] = "jay"
        s["pwv"] = auth.password_version()
    r = c.post(route, json={"dry_run": True})
    assert r.status_code == 403 and r.get_json()["error"] == "admin only"
    # a full-scope key counts as admin
    r = app.test_client().post(route, json={"dry_run": True},
                               headers={"X-Inventory-Token": "master"})
    assert r.status_code != 403
