"""Issue keys added in PR #27 all have a close path (f-9ba7b0ba)."""
from datetime import datetime, timedelta, timezone

from core import feed_health
from integrations import ingest_health as IH

from ingest_fakes import isolate

APPLY_KEYS = [
    "onhand-undated:plain bagel [cb - ocala]:<m1>",
    "unit-rejected:plain bagel [cb - ocala]:<m2>",
    "sync-rejected:usfoods:abcdef0123456789",
    "ingest:usf-screenshot-usage:Alcoa, TN:<m3>",
    "po-gap:Cheney Brothers|Ocala, FL",
]


def test_per_event_issues_age_out_like_onhand_rejected(tmp_path, monkeypatch):
    isolate(tmp_path, monkeypatch, inventory={})
    for k in APPLY_KEYS:
        feed_health.raise_issue(k, "x")
    feed_health.raise_issue("po-parse:<keep>", "scan-owned, not ours")
    now = datetime.now(timezone.utc)
    assert IH.expire_stale_issues(now=now) == []
    closed = IH.expire_stale_issues(now=now + timedelta(days=IH.STALE_ISSUE_DAYS + 1))
    assert sorted(closed) == sorted(APPLY_KEYS)
    assert list(feed_health.snapshot()["issues"]) == ["po-parse:<keep>"]


def test_production_sender_refused_expires_after_a_week(tmp_path, monkeypatch):
    isolate(tmp_path, monkeypatch, inventory={})
    from core.auth import raise_production_sender_refused
    raise_production_sender_refused("new@bakery.example", "Daily Production", "scan")
    key = "production-sender-refused:new@bakery.example"
    assert key in feed_health.snapshot()["issues"]
    now = datetime.now(timezone.utc)
    assert IH.expire_stale_issues(now=now + timedelta(days=6)) == []
    assert IH.expire_stale_issues(now=now + timedelta(days=8)) == [key]


def test_login_global_backoff_expires_after_a_day(tmp_path, monkeypatch):
    isolate(tmp_path, monkeypatch, inventory={})
    feed_health.raise_issue("login-global-backoff", "x")
    now = datetime.now(timezone.utc)
    assert IH.expire_stale_issues(now=now + timedelta(hours=12)) == []
    assert IH.expire_stale_issues(now=now + timedelta(days=2)) == ["login-global-backoff"]
