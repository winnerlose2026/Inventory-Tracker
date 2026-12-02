"""Review fixes (auth slice): session signing key, pwv-by-default sessions,
login throttle keyed on the real client IP and shared through the data dir."""
import hashlib
import json
import os
import stat

import pytest
from flask import Flask
from flask.sessions import SecureCookieSessionInterface

import app as app_mod
import inventory_tracker as it
from core import auth

MASTER = "master-token"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("INVENTORY_API_TOKEN", MASTER)
    monkeypatch.setenv("INVENTORY_USERNAMES", "jd,jay")
    monkeypatch.setenv("INVENTORY_PASSWORD", "pw1")
    for n in ("INVENTORY_API_TOKENS", "INVENTORY_ADMINS", "SESSION_REQUIRE_PWV",
              "TRUSTED_PROXY_HOPS"):
        monkeypatch.delenv(n, raising=False)
    app_mod.app.config["TESTING"] = True
    return app_mod.app.test_client()


def _cookie_signed_with(key, data):
    fake = Flask("forger")
    fake.config["SECRET_KEY"] = key
    return SecureCookieSessionInterface().get_signing_serializer(fake).dumps(data)


# --- 1. session key is never derived from a shared credential ---------------

@pytest.mark.skipif(bool(app_mod._ENV_SECRET), reason="FLASK_SECRET_KEY set in env")
def test_cookie_forged_from_the_api_token_or_password_is_refused(client):
    data = {"user": "jd", "pwv": auth.password_version()}
    for val in (MASTER, "pw1"):
        old_key = hashlib.sha256(
            ("inventory-tracker-session-key:" + val).encode()).hexdigest()
        client.set_cookie("session", _cookie_signed_with(old_key, data))
        assert client.get("/api/warehouses").status_code == 401, val


@pytest.mark.skipif(bool(app_mod._ENV_SECRET), reason="FLASK_SECRET_KEY set in env")
def test_login_uses_the_data_dir_key_and_survives_a_restart(client):
    assert client.post("/login", data={"username": "jd", "password": "pw1"}).status_code == 302
    keyfile = it.DATA_DIR / ".session_key"
    key = keyfile.read_text().strip()
    assert len(key) == 64
    if os.name == "posix":
        assert stat.S_IMODE(keyfile.stat().st_mode) == 0o600
    # a fresh worker / restart re-reads the same file
    app_mod._FILE_KEYS.clear()
    assert client.get("/api/warehouses").status_code == 200
    # a cookie signed with the file key is accepted by a fresh "worker"
    c2 = app_mod.app.test_client()
    c2.set_cookie("session", _cookie_signed_with(
        key, {"user": "jd", "pwv": auth.password_version()}))
    assert c2.get("/api/warehouses").status_code == 200


def test_second_creator_uses_the_first_key(tmp_path):
    path = tmp_path / ".session_key"
    a = auth.load_or_create_session_key(path)
    b = auth.load_or_create_session_key(path)
    assert a == b
    assert [p.name for p in tmp_path.iterdir()] == [".session_key"]   # no temp left
    # a truncated / empty file is replaced, not trusted
    path.write_text("abc")
    c = auth.load_or_create_session_key(path)
    assert len(c) == 64 and c != "abc"


def test_fallback_warning_raises_a_feed_health_issue():
    from core import feed_health
    auth.note_secret_key_fallback("file")
    issue = feed_health.snapshot()["issues"]["session-key-not-set"]
    assert "FLASK_SECRET_KEY" in issue["message"]


# --- 2. sessions without pwv / off the allowlist -----------------------------

def test_session_without_pwv_is_refused_by_default(client):
    with client.session_transaction() as s:
        s["user"] = "jd"
    assert client.get("/api/warehouses").status_code == 401


def test_flag_off_still_checks_the_allowlist(client, monkeypatch):
    monkeypatch.setenv("SESSION_REQUIRE_PWV", "off")
    with client.session_transaction() as s:
        s["user"] = "mallory"
    assert client.get("/api/warehouses").status_code == 401
    with client.session_transaction() as s:
        s["user"] = "jd"
    assert client.get("/api/warehouses").status_code == 200


# --- 6. login throttle ------------------------------------------------------

def _ip(client, headers):
    with app_mod.app.test_request_context("/login", headers=headers,
                                          environ_base={"REMOTE_ADDR": "10.0.0.9"}):
        return app_mod._client_ip()


def test_client_ip_is_the_client_not_the_cloudflare_edge(client):
    assert _ip(client, {"X-Forwarded-For": "99.61.165.29, 104.22.17.40"}) == "99.61.165.29"
    # a spoofed leading entry does not move the key
    assert _ip(client, {"X-Forwarded-For": "1.2.3.4, 99.61.165.29, 104.22.17.40"}) \
        == "99.61.165.29"
    assert _ip(client, {"X-Forwarded-For": "1.2.3.4, 99.61.165.29, 104.22.17.40",
                        "CF-Connecting-IP": "99.61.165.29"}) == "99.61.165.29"
    assert _ip(client, {"True-Client-IP": "2001:db8::1"}) == "2001:db8::1"
    assert _ip(client, {"CF-Connecting-IP": "junk"}) == "10.0.0.9"
    assert _ip(client, {}) == "10.0.0.9"


def _bad_login(client, ip):
    return client.post("/login", data={"username": "jd", "password": "nope"},
                       headers={"CF-Connecting-IP": ip})


def test_lockout_is_per_client_and_shared_through_the_data_dir(client):
    for _ in range(app_mod._LOGIN_MAX_FAILS):
        assert _bad_login(client, "203.0.113.5").status_code == 200
    assert _bad_login(client, "203.0.113.5").status_code == 429
    # another client behind the same Cloudflare edge is unaffected
    r = client.post("/login", data={"username": "jd", "password": "pw1"},
                    headers={"CF-Connecting-IP": "203.0.113.6",
                             "X-Forwarded-For": "203.0.113.6, 104.22.17.40"})
    assert r.status_code == 302
    # the count is on disk (both workers see it), not in one process
    st = json.loads((it.DATA_DIR / "login_throttle.json").read_text())
    assert len(st["ips"]["203.0.113.5"]) == app_mod._LOGIN_MAX_FAILS


def test_old_failures_are_pruned(client):
    path = it.DATA_DIR / "login_throttle.json"
    it._write_json(path, {"ips": {"198.51.100.%d" % i: [1.0] for i in range(50)}})
    assert _bad_login(client, "203.0.113.7").status_code == 200
    st = json.loads(path.read_text())
    assert list(st["ips"]) == ["203.0.113.7"]


def test_global_cap_slows_failures_but_never_blocks_a_correct_login(client, monkeypatch):
    # PR27 review (f-e5c15f95): the global cap used to refuse even correct
    # credentials from every IP -- a lockout anyone could renew.
    monkeypatch.setattr(app_mod, "_LOGIN_GLOBAL_MAX", 5)
    monkeypatch.setattr(app_mod, "_login_sleep", lambda s: None)
    for i in range(4):
        assert _bad_login(client, "192.0.2.%d" % i).status_code == 200
    assert _bad_login(client, "192.0.2.4").status_code == 429   # over the cap
    r = client.post("/login", data={"username": "jd", "password": "pw1"},
                    headers={"CF-Connecting-IP": "192.0.2.200"})
    assert r.status_code == 302
