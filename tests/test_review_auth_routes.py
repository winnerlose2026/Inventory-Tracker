"""Review fixes (auth slice): CORS + Shopify widget key, admin gate on the
data-changing admin routes, mailbox-image routes, Graph subscription create,
the Graph lifecycle route and the Daily Production sender allowlist."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import app as app_mod
import inventory_tracker as it
from core import auth

MASTER = "master-token"
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("INVENTORY_API_TOKEN", MASTER)
    monkeypatch.setenv("INVENTORY_USERNAMES", "jd,jay")
    monkeypatch.setenv("INVENTORY_PASSWORD", "pw1")
    for n in ("INVENTORY_API_TOKENS", "INVENTORY_ADMINS", "SESSION_REQUIRE_PWV",
              "ALLOWED_ORIGINS"):
        monkeypatch.delenv(n, raising=False)
    app_mod.app.config["TESTING"] = True
    return app_mod.app.test_client()


def _login(c, user):
    with c.session_transaction() as s:
        s["user"] = user
        s["pwv"] = auth.password_version()


# --- 3. CORS + widget -------------------------------------------------------

def test_wildcard_origin_never_allows_credentials(client, monkeypatch):
    monkeypatch.setenv("ALLOWED_ORIGINS", "*")
    r = client.get("/api/warehouses", headers={"Origin": "https://evil.example",
                                               "X-Inventory-Token": MASTER})
    assert r.headers["Access-Control-Allow-Origin"] == "*"
    assert "Access-Control-Allow-Credentials" not in r.headers


def test_listed_origin_is_reflected(client, monkeypatch):
    monkeypatch.setenv("ALLOWED_ORIGINS", "https://shop.example,*")
    r = client.get("/api/warehouses", headers={"Origin": "https://shop.example",
                                               "X-Inventory-Token": MASTER})
    assert r.headers["Access-Control-Allow-Origin"] == "https://shop.example"
    assert r.headers["Access-Control-Allow-Credentials"] == "true"
    r = client.get("/api/warehouses", headers={"Origin": "https://other.example"})
    assert r.headers["Access-Control-Allow-Origin"] == "*"
    assert "Access-Control-Allow-Credentials" not in r.headers


def test_auth_check_reports_a_read_key_as_valid_but_limited(client, monkeypatch):
    monkeypatch.setenv("INVENTORY_API_TOKENS", "shopify-view:rrr:read")
    j = client.get("/api/auth/check", headers={"X-Inventory-Token": "rrr"}).get_json()
    assert j["authorized"] is False and j["token_valid"] is True
    assert j["scopes"] == ["read"]
    j = client.get("/api/auth/check", headers={"X-Inventory-Token": MASTER}).get_json()
    assert j["authorized"] is True and j["scopes"] == ["full"]


def _widget_js():
    s = (ROOT / "shopify/inventory_widget.liquid").read_text(encoding="utf-8")
    return s, s[s.rindex("<script>") + 8:s.rindex("</script>")]


def test_widget_asks_for_a_read_key_and_sends_it_on_reads():
    text, js = _widget_js()
    assert "Paste the INVENTORY_API_TOKEN" not in text
    assert "READ-ONLY key" in js and "INVENTORY_API_TOKENS" in js
    # reads carry the key (they used to go out bare and 401)
    assert re.search(r"fetch\(BAGEL_API_BASE \+ path, \{ headers: authHeaders\(\) \}\)", js)
    # a full-access key is refused and forgotten
    assert "scopes.indexOf('full') >= 0" in js and "setToken('')" in js
    # no write calls left in a storefront widget
    for route in ("/api/use", "/api/restock", "/api/sync"):
        assert route not in js


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_widget_script_parses(tmp_path):
    _, js = _widget_js()
    f = tmp_path / "w.js"
    f.write_text(js, encoding="utf-8")
    assert subprocess.run(["node", "--check", str(f)]).returncode == 0


# --- 4. admin gate ----------------------------------------------------------

ADMIN_ROUTES = ("/api/admin/po-order-date", "/api/admin/remove-po",
                "/api/admin/restore-absorbed-po", "/api/admin/absorb-po-into-count",
                "/api/admin/uncancel-po", "/api/sync", "/api/migrate-units")


def test_data_changing_admin_routes_need_an_admin(client, monkeypatch):
    it.save_inventory({"a": {"name": "A", "quantity": 1.5, "unit": "cs"}})
    monkeypatch.setenv("INVENTORY_ADMINS", "jd")
    _login(client, "jay")
    for route in ADMIN_ROUTES:
        r = client.post(route, json={})
        assert r.status_code == 403 and r.get_json()["error"] == "admin only", route
    _login(client, "jd")
    for route in ADMIN_ROUTES:
        if route == "/api/sync":
            continue                       # would call the distributors
        assert client.post(route, json={}).status_code != 403, route


def test_master_token_is_still_admin(client, monkeypatch):
    it.save_inventory({"a": {"name": "A", "quantity": 1.5, "unit": "cs"}})
    monkeypatch.setenv("INVENTORY_ADMINS", "jd")
    r = client.post("/api/admin/remove-po", json={},
                    headers={"X-Inventory-Token": MASTER})
    assert r.status_code == 400                         # reached the handler


def test_migrate_units_is_a_noop_once_migrated(client):
    it.save_inventory({"a": {"name": "A", "quantity": 1.5, "unit": "cs",
                             "low_stock_threshold": 0.4, "units_migrated": True}})
    r = client.post("/api/migrate-units", json={},
                    headers={"X-Inventory-Token": MASTER}).get_json()
    assert r["ok"] and r["skipped"] == "already migrated"
    assert it.load_inventory()["a"]["quantity"] == 1.5        # not rounded


def test_migrate_units_snapshots_and_audits(client):
    it.save_inventory({"a": {"name": "A", "quantity": 120.0, "unit": "each",
                             "case_size": 60, "warehouse": "W"},
                       "b": {"name": "B", "quantity": 1.5, "unit": "cs"}})
    r = client.post("/api/migrate-units", json={},
                    headers={"X-Inventory-Token": MASTER}).get_json()
    assert r["ok"] and r["converted"] == 1 and r["snapshot"]
    assert list((it.DATA_DIR / "backups").glob("inventory-*-pre-migrate-units.json"))
    audit = it._read_json(it.INVENTORY_AUDIT_FILE, [])
    rows = [a for a in audit if a.get("source") == "admin-migrate-units"]
    # B is already in cases: left alone (no re-rounding 1.5 -> 2, no audit row)
    assert {a["name"] for a in rows} == {"A"}
    assert it.load_inventory()["a"]["quantity"] == 2
    assert it.load_inventory()["b"]["quantity"] == 1.5


# --- 10. mailbox-image routes need full access -------------------------------

def test_mailbox_image_routes_refuse_a_read_key_even_without_master(client, monkeypatch):
    monkeypatch.delenv("INVENTORY_API_TOKEN", raising=False)
    monkeypatch.setenv("INVENTORY_API_TOKENS", "viewer:rrr:read,ops:fff:full")
    monkeypatch.setenv("MS365_USER", "")
    for url in ("/api/email/cheney-stock-images", "/api/email/usf-screenshots"):
        assert client.get(url, headers={"X-Inventory-Token": "rrr"}).status_code == 401
        assert client.get(url, headers={"X-Inventory-Token": "fff"}).status_code == 200


# --- 12. creating Graph subscriptions is admin-only --------------------------

def test_graph_subscription_create_needs_an_admin(client, monkeypatch):
    import integrations.graph_subscriptions as gs
    monkeypatch.setattr(gs, "create_subscriptions", lambda: {"ok": True, "created": 1})
    monkeypatch.setenv("INVENTORY_ADMINS", "jd")
    _login(client, "jay")
    assert client.get("/api/graph/subscriptions").status_code == 200
    r = client.post("/api/graph/subscriptions", json={})
    assert r.status_code == 403
    _login(client, "jd")
    assert client.post("/api/graph/subscriptions", json={}).get_json()["created"] == 1


# --- 13. lifecycle route ------------------------------------------------------

def test_lifecycle_route_echoes_checks_and_hands_off(monkeypatch):
    import blueprints.webhooks as wh
    import integrations.graph_subscriptions as gs
    monkeypatch.setenv("GRAPH_SUB_CLIENT_STATE", "cs-secret")
    monkeypatch.setenv("INVENTORY_API_TOKEN", MASTER)
    c = app_mod.app.test_client()                      # no session, no key
    r = c.post("/webhooks/graph/lifecycle?validationToken=Validation:%20abc")
    assert r.status_code == 200 and r.get_data(as_text=True) == "Validation: abc"
    got = []
    monkeypatch.setattr(gs, "handle_lifecycle_notification", got.append, raising=False)
    monkeypatch.setattr(wh, "_process_lifecycle", lambda h, p: h(p))
    bad = {"value": [{"clientState": "wrong", "lifecycleEvent": "missed"}]}
    r = c.post("/webhooks/graph/lifecycle", json=bad)
    assert r.status_code == 202 and r.get_json()["ok"] is False and not got
    good = {"value": [{"clientState": "cs-secret",
                       "lifecycleEvent": "reauthorizationRequired"}]}
    r = c.post("/webhooks/graph/lifecycle", json=good)
    assert r.status_code == 202 and r.get_json()["ok"] is True
    import time
    for _ in range(50):
        if got:
            break
        time.sleep(0.02)
    assert got == [good]


def test_lifecycle_route_without_a_handler_still_202(monkeypatch):
    import integrations.graph_subscriptions as gs
    monkeypatch.setenv("GRAPH_SUB_CLIENT_STATE", "cs-secret")
    monkeypatch.delattr(gs, "handle_lifecycle_notification", raising=False)
    r = app_mod.app.test_client().post(
        "/webhooks/graph/lifecycle", json={"value": [{"clientState": "cs-secret"}]})
    assert r.status_code == 202


# --- 11. production sender allowlist ------------------------------------------

def test_production_sender_allowlist(monkeypatch):
    monkeypatch.delenv("PRODUCTION_SENDERS", raising=False)
    assert auth.production_sender_allowed("Gabo@hhbagels.com")
    assert not auth.production_sender_allowed("anyone@hhbagels.com")
    monkeypatch.setenv("PRODUCTION_SENDERS", "bakery@hhbagels.com")
    assert auth.production_sender_allowed("bakery@hhbagels.com")
    assert not auth.production_sender_allowed("gabo@hhbagels.com")


# --- CSP on HTML pages only ------------------------------------------------------

def test_html_pages_carry_a_csp_and_json_does_not(client):
    r = client.get("/login")
    csp = r.headers["Content-Security-Policy"]
    assert "default-src 'self'" in csp and "frame-ancestors 'self' https://*.myshopify.com" in csp
    sources = {d.split()[0]: d.split()[1:] for d in csp.split("; ")}
    assert sources["style-src"].count("https://fonts.googleapis.com") == 1
    assert sources["font-src"].count("https://fonts.gstatic.com") == 1
    r = client.get("/api/warehouses", headers={"X-Inventory-Token": MASTER})
    assert r.status_code == 200 and "Content-Security-Policy" not in r.headers


def test_csp_allows_every_external_host_the_pages_load():
    hosts = set()
    for f in list((ROOT / "templates").glob("*.html")) + list((ROOT / "static").rglob("*.js")):
        for m in re.finditer(r'(?:src|href)=["\'](https://[^/"\']+)', f.read_text(encoding="utf-8")):
            hosts.add(m.group(1))
    for h in hosts:
        assert h in app_mod.CONTENT_SECURITY_POLICY, h
