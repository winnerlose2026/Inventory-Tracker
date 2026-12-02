"""/api/sync raises the reports' issues / rejected lines into feed_health."""
import pytest

import app as app_mod

MASTER = "master-token"
H = {"X-Inventory-Token": MASTER}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("INVENTORY_API_TOKEN", MASTER)
    monkeypatch.delenv("INVENTORY_API_TOKENS", raising=False)
    app_mod.app.config["TESTING"] = True
    return app_mod.app.test_client()


def _fake_sync(monkeypatch, reports):
    import sync_inventory
    seen = {}

    def fake(dry_run=False):
        seen["dry_run"] = dry_run
        return reports
    monkeypatch.setattr(sync_inventory, "sync_all", fake)
    return seen


def test_sync_issues_and_bare_rejections_reach_feed_health(client, monkeypatch):
    from core import feed_health
    _fake_sync(monkeypatch, [
        {"source": "us foods", "issues": [
            {"key": "onhand-rejected:plain:m1",
             "message": "Plain: on_hand dated 2027-01-01 is in the future - refused",
             "severity": "error"}],
         "rejected": ["Plain: on_hand dated 2027-01-01 is in the future - refused",
                      "Sesame: something else refused"]},
        {"source": "cheney", "issues": [], "rejected": []}])
    r = client.post("/api/sync", json={}, headers=H)
    assert r.status_code == 200
    keys = set(feed_health.snapshot().get("issues") or {})
    assert "onhand-rejected:plain:m1" in keys
    extra = [k for k in keys if k.startswith("sync-rejected:us foods:")]
    assert len(extra) == 1                  # the covered line is not doubled


def test_dry_run_raises_nothing(client, monkeypatch):
    from core import feed_health
    _fake_sync(monkeypatch, [{"source": "x", "issues": [
        {"key": "onhand-rejected:x:1", "message": "m", "severity": "error"}]}])
    client.post("/api/sync", json={"dry_run": True}, headers=H)
    assert "onhand-rejected:x:1" not in (feed_health.snapshot().get("issues") or {})
