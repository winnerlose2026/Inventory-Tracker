"""Fixes for CodeQL alerts 106-108 (2026-12-11)."""
import pytest

import app as app_mod

MASTER = "master-token"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("INVENTORY_API_TOKEN", MASTER)
    monkeypatch.setenv("INVENTORY_USERNAMES", "JD,Jay")
    monkeypatch.setenv("INVENTORY_PASSWORD", "pw1")
    monkeypatch.delenv("INVENTORY_API_TOKENS", raising=False)
    app_mod.app.config["TESTING"] = True
    return app_mod.app.test_client()


# --- 107: login redirects only to the app's own pages ----------------------

@pytest.mark.parametrize("nxt,want", [
    ("/", "/"),
    ("/report-status", "/report-status"),
    ("/healthz/deep", "/healthz/deep"),
    ("/report-status?refresh=1", "/report-status"),
    ("/?tab=pending", "/"),
    ("https://evil.example/", "/"),
    ("//evil.example/x", "/"),
    ("/api/inventory", "/"),
])
def test_login_redirect_targets(client, nxt, want):
    r = client.post("/login?next=" + nxt, data={"username": "jd", "password": "pw1"})
    assert r.status_code == 302
    assert r.headers["Location"].endswith(want)
    assert "evil" not in r.headers["Location"]


# --- 106: activity actor comes from the configured user list ---------------

def test_activity_actor_uses_configured_spelling(monkeypatch):
    monkeypatch.setenv("INVENTORY_USERNAMES", "JD, Jay")
    assert app_mod._activity_actor_name("jd") == "JD"
    assert app_mod._activity_actor_name("JAY") == "Jay"
    assert app_mod._activity_actor_name("someone") == "user"
    assert app_mod._activity_actor_name(None) == "user"


# --- 108: freight scan only reads configured mailboxes ---------------------

def test_freight_scan_rejects_unconfigured_mailbox(client, monkeypatch):
    for k in ("MS365_TENANT_ID", "MS365_CLIENT_ID", "MS365_CLIENT_SECRET"):
        monkeypatch.setenv(k, "x")
    monkeypatch.setenv("MS365_USER", "jd@hhbagels.com")
    r = client.post("/api/freight/scan", headers={"X-Inventory-Token": MASTER},
                    json={"mailboxes": "jd@hhbagels.com/../../users/other"})
    assert r.status_code == 400
    assert "MS365_USER" in r.get_json()["error"]


def test_freight_scan_rejects_partly_unknown_mailboxes(client, monkeypatch):
    for k in ("MS365_TENANT_ID", "MS365_CLIENT_ID", "MS365_CLIENT_SECRET"):
        monkeypatch.setenv(k, "x")
    monkeypatch.setenv("MS365_USER", "jd@hhbagels.com")
    r = client.post("/api/freight/scan", headers={"X-Inventory-Token": MASTER},
                    json={"mailboxes": "jd@hhbagels.com,shared@hhbagels.com"})
    assert r.status_code == 400
    assert "MS365_USER" in r.get_json()["error"]
