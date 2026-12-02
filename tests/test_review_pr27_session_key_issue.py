"""session-key-not-set closes once FLASK_SECRET_KEY is in use (f-f87a0c22)."""
import app as app_mod
from core import feed_health


def test_env_secret_clears_the_issue_at_the_first_request(monkeypatch):
    feed_health.raise_issue("session-key-not-set", "FLASK_SECRET_KEY is not set")
    monkeypatch.setattr(app_mod, "_ENV_SECRET", ("k" * 64, "env"))
    monkeypatch.setitem(app_mod._SECRET_ISSUE_CLEARED, "done", False)
    app_mod.app.config["TESTING"] = True
    app_mod.app.test_client().get("/healthz")
    assert "session-key-not-set" not in feed_health.snapshot()["issues"]
    # once per process: a later raise is not cleared by every request
    feed_health.raise_issue("session-key-not-set", "x")
    app_mod.app.test_client().get("/healthz")
    assert "session-key-not-set" in feed_health.snapshot()["issues"]


def test_without_env_secret_the_issue_stays(monkeypatch):
    feed_health.raise_issue("session-key-not-set", "FLASK_SECRET_KEY is not set")
    monkeypatch.setattr(app_mod, "_ENV_SECRET", None)
    monkeypatch.setitem(app_mod._SECRET_ISSUE_CLEARED, "done", False)
    app_mod.app.config["TESTING"] = True
    app_mod.app.test_client().get("/healthz")
    assert "session-key-not-set" in feed_health.snapshot()["issues"]
