"""The global login cap slows FAILED attempts and alerts, but never refuses
correct credentials (f-e5c15f95)."""
import threading

import pytest

import app as app_mod
from core import feed_health


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("INVENTORY_USERNAMES", "jd")
    monkeypatch.setenv("INVENTORY_PASSWORD", "pw1")
    monkeypatch.delenv("TRUSTED_PROXY_HOPS", raising=False)
    monkeypatch.setattr(app_mod, "_LOGIN_GLOBAL_MAX", 5)
    app_mod.app.config["TESTING"] = True
    return app_mod.app.test_client()


def _login(c, ip, pw):
    return c.post("/login", data={"username": "jd", "password": pw},
                  headers={"CF-Connecting-IP": ip})


def test_correct_login_works_from_any_ip_during_global_backoff(client, monkeypatch):
    slept = []
    monkeypatch.setattr(app_mod, "_login_sleep", slept.append)
    for i in range(10):
        _login(client, "198.51.100.%d" % i, "bad")
    assert slept and max(slept) <= app_mod._LOGIN_GLOBAL_FAIL_SLEEP_S
    assert app_mod._LOGIN_GLOBAL_ISSUE in feed_health.snapshot()["issues"]
    for i in range(3):
        assert _login(client, "203.0.113.%d" % i, "pw1").status_code == 302
    # a failure from a fresh IP is slowed and refused while over the cap
    n = len(slept)
    assert _login(client, "203.0.113.50", "bad").status_code == 429
    assert len(slept) == n + 1


def test_own_ip_lock_still_holds_correct_credentials(client, monkeypatch):
    monkeypatch.setattr(app_mod, "_LOGIN_GLOBAL_MAX", 1000)
    for _ in range(app_mod._LOGIN_MAX_FAILS):
        assert _login(client, "192.0.2.9", "bad").status_code == 200
    assert _login(client, "192.0.2.9", "pw1").status_code == 429
    assert _login(client, "192.0.2.10", "pw1").status_code == 302


def test_global_alert_clears_once_back_under_the_cap(client, monkeypatch):
    monkeypatch.setattr(app_mod, "_login_sleep", lambda s: None)
    for i in range(6):
        _login(client, "198.51.100.%d" % i, "bad")
    assert app_mod._LOGIN_GLOBAL_ISSUE in feed_health.snapshot()["issues"]
    monkeypatch.setattr(app_mod, "_LOGIN_GLOBAL_MAX", 1000)
    _login(client, "198.51.100.99", "bad")
    assert app_mod._LOGIN_GLOBAL_ISSUE not in feed_health.snapshot()["issues"]


def test_concurrent_failures_are_all_recorded(client, monkeypatch):
    monkeypatch.setattr(app_mod, "_LOGIN_GLOBAL_MAX", 10_000)
    monkeypatch.setattr(app_mod, "_LOGIN_MAX_FAILS", 10_000)
    ts = [threading.Thread(target=lambda: [app_mod._login_failure("192.0.2.77")
                                           for _ in range(10)])
          for _ in range(5)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    got = app_mod._throttle_update(lambda st, now: (len(st["ips"]["192.0.2.77"]), False))
    assert got == 50
