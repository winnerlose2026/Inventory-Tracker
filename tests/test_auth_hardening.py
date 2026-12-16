"""Session key fallback, password-version sessions, named tokens, admin gate."""
import importlib

import pytest

import app as app_mod
from core import auth

MASTER = "master-token"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("INVENTORY_API_TOKEN", MASTER)
    monkeypatch.setenv("INVENTORY_USERNAMES", "jd,jay")
    monkeypatch.setenv("INVENTORY_PASSWORD", "pw1")
    monkeypatch.delenv("INVENTORY_API_TOKENS", raising=False)
    monkeypatch.delenv("INVENTORY_ADMINS", raising=False)
    monkeypatch.delenv("SESSION_REQUIRE_PWV", raising=False)
    app_mod.app.config["TESTING"] = True
    return app_mod.app.test_client()


def _login(c, user="jd", pw="pw1"):
    return c.post("/login", data={"username": user, "password": pw})


# --- secret key -----------------------------------------------------------

def test_secret_key_prefers_the_env_var(monkeypatch):
    monkeypatch.setenv("FLASK_SECRET_KEY", "abc")
    assert auth.derive_secret_key() == ("abc", "FLASK_SECRET_KEY")


def test_secret_key_falls_back_to_a_generated_key_on_the_data_disk(monkeypatch, tmp_path):
    # Never derived from INVENTORY_API_TOKEN / INVENTORY_PASSWORD (anyone
    # holding either could forge a session): a random key kept in DATA_DIR.
    import inventory_tracker as it
    monkeypatch.setattr(it, "DATA_DIR", tmp_path)
    monkeypatch.delenv("FLASK_SECRET_KEY", raising=False)
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setenv("INVENTORY_API_TOKEN", "tok")
    k1, src = auth.derive_secret_key()
    k2, _ = auth.derive_secret_key()
    assert k1 == k2 and len(k1) == 64 and src == "file"
    assert (tmp_path / ".session_key").read_text().strip() == k1
    import hashlib
    assert k1 != hashlib.sha256(b"inventory-tracker-session-key:tok").hexdigest()
    monkeypatch.setenv("INVENTORY_API_TOKEN", "other")
    assert auth.derive_secret_key()[0] == k1        # independent of the token


def test_secret_key_never_raises_with_nothing_set(monkeypatch, tmp_path):
    import inventory_tracker as it
    for n in ("FLASK_SECRET_KEY", "SECRET_KEY", "INVENTORY_API_TOKEN",
              "INVENTORY_PASSWORD"):
        monkeypatch.delenv(n, raising=False)
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    monkeypatch.setattr(it, "DATA_DIR", blocker)      # unusable data dir
    key, src = auth.derive_secret_key()
    assert key and src == "random"


def test_request_body_cap_is_set():
    assert app_mod.app.config["MAX_CONTENT_LENGTH"] == 25 * 1024 * 1024


# --- sessions -------------------------------------------------------------

def test_login_stamps_pwv_and_password_change_ends_the_session(client, monkeypatch):
    assert _login(client).status_code == 302
    with client.session_transaction() as s:
        assert s["pwv"] == auth.password_version()
    assert client.get("/api/warehouses").status_code == 200
    monkeypatch.setenv("INVENTORY_PASSWORD", "pw2")
    assert client.get("/api/warehouses").status_code == 401


def test_user_removed_from_allowlist_is_signed_out(client, monkeypatch):
    _login(client, "jay")
    assert client.get("/api/warehouses").status_code == 200
    monkeypatch.setenv("INVENTORY_USERNAMES", "jd")
    assert client.get("/api/warehouses").status_code == 401


def test_legacy_session_without_pwv_is_refused_unless_flag_is_off(client, monkeypatch):
    with client.session_transaction() as s:
        s["user"] = "JD"                       # issued before pwv existed
    assert client.get("/api/warehouses").status_code == 401   # default: on
    monkeypatch.setenv("SESSION_REQUIRE_PWV", "off")
    assert client.get("/api/warehouses").status_code == 200
    # ...but even then the allowlist applies.
    monkeypatch.setenv("INVENTORY_USERNAMES", "jay")
    assert client.get("/api/warehouses").status_code == 401


def test_get_logout_does_not_end_the_session_but_post_does(client):
    _login(client)
    client.get("/logout")
    assert client.get("/api/warehouses").status_code == 200
    client.post("/logout")
    assert client.get("/api/warehouses").status_code == 401


# --- named tokens ---------------------------------------------------------

def _h(tok):
    return {"X-Inventory-Token": tok}


def test_master_token_still_has_full_access(client):
    assert client.get("/api/warehouses", headers=_h(MASTER)).status_code == 200
    r = client.get("/api/auth/check", headers=_h(MASTER)).get_json()
    assert r["authorized"] and r["auth_type"] == "token"


def test_named_tokens_are_limited_to_their_scope(client, monkeypatch):
    monkeypatch.setenv("INVENTORY_API_TOKENS",
                       "viewer:rrr:read, scanner:iii:ingest,chaser:sss:send,"
                       "ops:fff:full,broken,bad:x:nonsense")
    assert client.get("/api/warehouses", headers=_h("rrr")).status_code == 200
    r = client.post("/api/use", json={"name": "x", "amount": 1}, headers=_h("rrr"))
    assert r.status_code == 403 and r.get_json()["error"] == "forbidden"
    assert client.get("/api/admin/backups", headers=_h("rrr")).status_code == 403
    assert client.get("/api/warehouses", headers=_h("iii")).status_code == 403
    assert client.get("/api/scan/health", headers=_h("iii")).status_code == 200
    assert client.get("/api/warehouses", headers=_h("sss")).status_code == 403
    assert client.get("/api/warehouses", headers=_h("fff")).status_code == 200
    assert client.get("/api/warehouses", headers=_h("x")).status_code == 401
    assert client.get("/api/warehouses", headers=_h("nope")).status_code == 401


def test_scope_rules():
    assert auth.scope_allows({"ingest"}, "POST", "/api/email/ingest-events")
    assert auth.scope_allows({"ingest"}, "POST", "/api/ingest/cheney-inventory-csv")
    assert not auth.scope_allows({"ingest"}, "POST", "/api/email/send")
    assert auth.scope_allows({"send"}, "POST", "/api/email/send")
    assert not auth.scope_allows({"send"}, "POST", "/api/email/sendx")
    assert auth.scope_allows({"backup"}, "GET", "/api/admin/backups/latest")
    assert not auth.scope_allows({"backup"}, "POST", "/api/admin/backups/x/restore")
    assert not auth.scope_allows({"read"}, "GET", "/api/admin/backups/latest")
    assert auth.scope_allows({"read", "send"}, "HEAD", "/api/inventory")
    assert auth.scope_allows({"full"}, "DELETE", "/anything")


def test_activity_log_names_the_token(client, monkeypatch):
    monkeypatch.setenv("INVENTORY_API_TOKENS", "nightly-scan:iii:ingest")
    app_mod.app.config["ACTIVITY_LOG"] = True
    try:
        client.post("/api/email/ingest-events", json={"events": []}, headers=_h("iii"))
    finally:
        app_mod.app.config["ACTIVITY_LOG"] = False
    from core import activity
    actor = activity.load()[0]["actor"]
    assert actor == activity._safe_actor("token:nightly-scan")
    assert actor.startswith("token#")
    assert "nightly-scan" not in actor


def test_safe_actor_hashes_tokens_and_keeps_users(monkeypatch):
    monkeypatch.setenv("INVENTORY_USERNAMES", "alice,JD")
    from core import activity
    a = activity._safe_actor("token:abc")
    assert a == activity._safe_actor("token:abc")
    assert a != activity._safe_actor("token:abd")
    assert "abc" not in a
    assert activity._safe_actor("alice") == "alice"
    assert activity._safe_actor("JD") == "JD"
    assert activity._safe_actor("API token") == "API token"
    assert activity._safe_actor("") == ""
    # anything that is neither a known label nor a configured user is hashed
    other = activity._safe_actor("mallory")
    assert other.startswith("actor#") and "mallory" not in other


# --- admin gate -----------------------------------------------------------

def test_everyone_is_admin_until_INVENTORY_ADMINS_is_set(client, monkeypatch):
    _login(client, "jay")
    r = client.post("/api/seed", json={"reset": True})
    assert r.status_code == 400                    # reached the confirm check
    monkeypatch.setenv("INVENTORY_ADMINS", "jd")
    r = client.post("/api/seed", json={"reset": True})
    assert r.status_code == 403 and r.get_json()["error"] == "admin only"
    r = client.post("/api/admin/restore-inventory", json={"items": []})
    assert r.status_code == 403
    # the master token is always admin
    r = client.post("/api/admin/restore-inventory", json={"items": []},
                    headers=_h(MASTER))
    assert r.status_code == 400


def test_safe_actor_key_never_comes_from_the_master_token(monkeypatch):
    import hashlib
    from core import activity
    monkeypatch.delenv("FLASK_SECRET_KEY", raising=False)
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setenv("INVENTORY_API_TOKEN", "master-token-value")
    activity._actor_key.cache_clear()
    try:
        got = activity._safe_actor("token:nightly-scan")
        guess = hashlib.pbkdf2_hmac(
            "sha256", b"nightly-scan", b"activity-actor:master-token-value",
            100_000
        ).hex()[:12]
        assert got != "token#" + guess
        monkeypatch.setenv("FLASK_SECRET_KEY", "one")
        activity._actor_key.cache_clear()
        a = activity._safe_actor("token:nightly-scan")
        monkeypatch.setenv("FLASK_SECRET_KEY", "two")
        activity._actor_key.cache_clear()
        assert a != activity._safe_actor("token:nightly-scan")
    finally:
        activity._actor_key.cache_clear()


def test_safe_actor_label_is_stable_without_a_stable_session_key(monkeypatch):
    from core import activity, auth
    seen = []

    def fake():
        import secrets
        seen.append(1)
        return secrets.token_hex(8), "random"
    monkeypatch.setattr(auth, "derive_secret_key", fake)
    activity._actor_key.cache_clear()
    try:
        a = activity._safe_actor("token:nightly-scan")
        activity._actor_key.cache_clear()
        assert a == activity._safe_actor("token:nightly-scan")
        assert len(seen) == 2
    finally:
        activity._actor_key.cache_clear()
