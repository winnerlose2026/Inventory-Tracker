"""POST /api/watchdog/run answers 409 while another run holds the lock, so
scheduler._run_watchdog's 409 branch is reachable."""
import pytest

TOKEN = "wd-token"
H = {"X-Inventory-Token": TOKEN}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("INVENTORY_API_TOKEN", TOKEN)
    monkeypatch.delenv("INVENTORY_API_TOKENS", raising=False)
    import app as app_mod
    app_mod.app.config["TESTING"] = True
    return app_mod.app.test_client()


def test_already_running_is_409(client, monkeypatch):
    from integrations import watchdog
    monkeypatch.setattr(watchdog, "run", lambda **kw: {
        "ok": True, "skipped": "already running", "at": "x"})
    r = client.post("/api/watchdog/run", json={"send": False}, headers=H)
    assert r.status_code == 409 and r.get_json()["skipped"] == "already running"


def test_a_real_run_is_200(client, monkeypatch):
    from integrations import watchdog
    monkeypatch.setattr(watchdog, "run", lambda **kw: {"ok": True, "issues": {}})
    r = client.post("/api/watchdog/run", json={"send": False}, headers=H)
    assert r.status_code == 200 and r.get_json()["ok"] is True
