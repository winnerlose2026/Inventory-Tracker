"""The global login cap refuses FAILED attempts with 429 (no sleep in the
request thread) and alerts, but never refuses correct credentials
(f-e5c15f95, f-b27f00ed)."""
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
    import time as _time
    def _no_sleep(s):
        raise AssertionError("login must never sleep in the request thread")
    monkeypatch.setattr(_time, "sleep", _no_sleep)
    for i in range(10):
        _login(client, "198.51.100.%d" % i, "bad")
    assert app_mod._LOGIN_GLOBAL_ISSUE in feed_health.snapshot()["issues"]
    for i in range(3):
        assert _login(client, "203.0.113.%d" % i, "pw1").status_code == 302
    # a failure from a fresh IP is refused at once while over the cap
    assert _login(client, "203.0.113.50", "bad").status_code == 429


def test_global_alert_is_refreshed_hourly_while_guessing_continues(client, monkeypatch):
    raised = []
    monkeypatch.setattr(app_mod, "_login_global_alert", raised.append)
    clock = [1_000_000.0]
    import time as _time
    monkeypatch.setattr(_time, "time", lambda: clock[0])
    def burst():
        for i in range(6):
            _login(client, "198.51.%d.%d" % (int(clock[0]) % 250, i), "bad")
    burst()
    assert raised.count("raise") == 1
    # Guessing continues every 5 minutes, so the 15-minute window never
    # drops under the cap: no second raise inside the hour ...
    for _ in range(11):
        clock[0] += 300
        burst()
    assert raised.count("raise") == 1 and "clear" not in raised
    # ... and once an hour has passed it is refreshed (last_seen moves on).
    clock[0] += 300
    burst()
    assert raised.count("raise") == 2


def test_own_ip_lock_still_holds_correct_credentials(client, monkeypatch):
    monkeypatch.setattr(app_mod, "_LOGIN_GLOBAL_MAX", 1000)
    for _ in range(app_mod._LOGIN_MAX_FAILS):
        assert _login(client, "192.0.2.9", "bad").status_code == 200
    assert _login(client, "192.0.2.9", "pw1").status_code == 429
    assert _login(client, "192.0.2.10", "pw1").status_code == 302


def test_global_alert_clears_once_back_under_the_cap(client, monkeypatch):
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


def test_alert_text_does_not_claim_a_slowdown(monkeypatch):
    # f-40db078a: failures are refused, not slowed; the alert must say so.
    seen = []
    from core import feed_health as fh
    monkeypatch.setattr(fh, "raise_issue", lambda k, msg, sev="warn": seen.append(msg))
    app_mod._login_global_alert("raise")
    assert seen and "NOT slowed" in seen[0] and "being slowed" not in seen[0]
