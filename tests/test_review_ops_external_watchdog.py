"""scripts/external_watchdog.py -- the off-box check of the in-app
scheduler / watchdog / backup."""
import importlib.util
import io
import json
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)


@pytest.fixture
def ew(monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "external_watchdog_ut", ROOT / "scripts" / "external_watchdog.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setenv("INVENTORY_API_TOKEN", "tok")
    monkeypatch.setenv("APP_URL", "https://app.example")
    monkeypatch.delenv("EXTERNAL_WATCHDOG_EMAIL", raising=False)
    return mod


class _Resp:
    def __init__(self, status, body):
        self.status, self._b = status, json.dumps(body).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _opener(routes, calls):
    def op(req, timeout=0):
        path = req.full_url.split("https://app.example", 1)[1]
        calls.append((req.get_method(), path,
                      json.loads(req.data) if req.data else None))
        r = routes.get(path)
        if r is None or r == "down":
            raise ConnectionRefusedError("down")
        status, body = r
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "x", {},
                                         io.BytesIO(json.dumps(body).encode()))
        return _Resp(status, body)
    return op


def _green():
    return {"ok": True, "feeds": {n: {"stale": False, "last_ok": "x"}
                                  for n in ("scheduler", "watchdog", "backup")}}


def test_healthy_exits_0_and_sends_nothing(ew):
    calls = []
    routes = {"/readyz": (200, {"ok": True, "reasons": []}),
              "/api/feeds/health": (200, _green())}
    assert ew.main([], _opener(routes, calls), NOW) == 0
    assert [c[1] for c in calls] == ["/readyz", "/api/feeds/health"]


def test_stale_heartbeat_emails_once_a_day_and_exits_1(ew):
    calls = []
    feeds = _green()
    feeds["feeds"]["scheduler"] = {"stale": True, "last_ok": "2026-12-01T10:00:00Z"}
    routes = {"/readyz": (503, {"ok": False, "reasons": ["scheduler_heartbeat_stale"]}),
              "/api/feeds/health": (200, feeds),
              "/api/email/send": (200, {"ok": True, "sent": True})}
    assert ew.main([], _opener(routes, calls), NOW) == 1
    sends = [c for c in calls if c[1] == "/api/email/send"]
    assert len(sends) == 1
    body = sends[0][2]
    assert "scheduler" in body["body"] and body["to"] == ["jd@hhbagels.com"]
    assert body["idempotency_key"].startswith("external-watchdog-2026-12-01-")


def test_app_down_exits_1_with_a_clear_message(ew, capsys):
    calls = []
    assert ew.main([], _opener({"/readyz": "down"}, calls), NOW) == 1
    assert "not answering" in capsys.readouterr().err
    assert all(c[1] != "/api/email/send" for c in calls)


def test_lock_busy_alone_is_not_an_alert(ew):
    calls = []
    routes = {"/readyz": (503, {"ok": False, "reasons": ["data_lock_busy"]}),
              "/api/feeds/health": (200, _green())}
    assert ew.main([], _opener(routes, calls), NOW) == 0


def test_backup_never_reported_and_email_off(ew, monkeypatch):
    monkeypatch.setenv("EXTERNAL_WATCHDOG_EMAIL", "off")
    calls = []
    feeds = _green()
    del feeds["feeds"]["backup"]
    routes = {"/readyz": (200, {"ok": True}), "/api/feeds/health": (200, feeds)}
    assert ew.main([], _opener(routes, calls), NOW) == 1
    assert all(c[1] != "/api/email/send" for c in calls)


def test_no_token_exits_2(ew, monkeypatch):
    monkeypatch.delenv("INVENTORY_API_TOKEN")
    assert ew.main([], _opener({}, []), NOW) == 2


def test_render_yaml_declares_the_cron():
    yaml = pytest.importorskip("yaml")
    doc = yaml.safe_load((ROOT / "render.yaml").read_text())
    cron = [s for s in doc["services"] if s.get("name") == "external-watchdog"]
    assert cron and cron[0]["type"] == "cron"
    assert cron[0]["schedule"] == "*/30 * * * *"
    assert cron[0]["region"] == "virginia"
    assert cron[0]["startCommand"] == "python scripts/external_watchdog.py"
