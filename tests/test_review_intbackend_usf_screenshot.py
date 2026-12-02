"""Houston buyer screen (int-backend follow-ups):

* The October-only Pumpernickel LTO (1055066) is optional: a December screen
  without it is complete, and every other expected item is still required.
* An unreadable typed usage line drops only THAT line (intverify): the other
  usage lines and the screen's on-hand counts still apply, and the problem is
  raised as an issue through /api/email/ingest-events.
"""
import base64
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import usf_screenshot_ocr as R  # noqa: E402
from integrations import usf_screenshot as S  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "usf_screenshot"
GOOD_USAGE = "1055010 – 5 cases a week\n7095637 – 19 cases a week\n"
BAD_USAGE = GOOD_USAGE + "7309056 - about twenty or so\n"


def _table(day="2026-10-13", drop=()):
    data = json.loads((FIX / f"houston_{day}.boxes.json").read_text())
    boxes = [S.Box(t, x0, x1, y0, y1, sc) for t, x0, x1, y0, y1, sc in data["boxes"]]
    table = S.parse_buyer_screen(boxes, image_width=data["image_width"])
    table.rows = [r for r in table.rows if r.usf_item_no not in drop]
    return table


def test_screen_without_the_pumpernickel_lto_is_complete():
    rows, warnings = S.validate_table(_table(drop={"1055066"}), "Houston, TX")
    assert warnings == [] and len(rows) == 12


def test_other_missing_items_still_block():
    _rows, warnings = S.validate_table(_table(drop={"1055066", "1055010"}),
                                       "Houston, TX")
    w = [x for x in warnings if "missing" in x]
    assert w and "1055010" in w[0] and "1055066" not in w[0]


def _reader(drop=()):
    def read(img_bytes, warehouse):
        table = _table(drop=drop)
        rows, warnings = S.validate_table(table, warehouse)
        return {"table": table, "rows": rows, "warnings": warnings, "notes": []}
    return read


def _msg(body, images=True):
    img = [{"name": "image001.png",
            "b64": base64.b64encode(b"x" * 50_000).decode()}] if images else []
    return {"sender": "tom.foley@usfoods.com",
            "subject": "RE: Weekly Bagel Inventory & Usage Report — H&H Bagels",
            "sent": "2026-12-01T14:26:49Z", "message_id": "<dec1>",
            "body_text": body, "images": img}


def test_bad_usage_line_keeps_on_hand_and_drops_only_that_line(monkeypatch):
    monkeypatch.setattr(R, "read_screenshot", _reader(drop={"1055066"}))
    res = R.process_message(_msg(BAD_USAGE), "Houston, TX")
    assert res["status"] == "ok"
    assert [e["event_type"] for e in res["events"]] == ["on_hand"] * 12
    # the two readable lines still apply; only 7309056's is dropped
    assert res["usage"] == {"1055010": 5.0, "7095637": 19.0}
    by_item = {e["item"].get("distributor_sku"): e["item"].get("weekly_usage")
               for e in res["events"]}
    assert by_item.get("7309056") is None
    assert res["usage_issues"] and "7309056" in res["usage_issues"][0]
    # a clean body still carries its usage
    ok = R.process_message(_msg(GOOD_USAGE), "Houston, TX")
    assert ok["status"] == "ok" and not ok["usage_issues"]
    assert any(e["item"].get("weekly_usage") == 19.0 for e in ok["events"])


def test_usage_only_message_with_a_bad_line_keeps_the_good_lines(monkeypatch):
    res = R.process_message(_msg(BAD_USAGE, images=False), "Houston, TX")
    assert res["status"] == "usage-only"
    assert res["usage"] == {"1055010": 5.0, "7095637": 19.0}
    assert len(res["events"]) == 2
    assert any("not understood" in w for w in res["warnings"])
    # nothing readable at all: blocked
    only_bad = R.process_message(_msg("7309056 - about twenty or so\n",
                                      images=False), "Houston, TX")
    assert only_bad["status"] == "blocked" and only_bad["events"] == []


def test_main_posts_counts_and_raises_the_usage_issue(monkeypatch, capsys):
    monkeypatch.setattr(R, "read_screenshot", _reader(drop={"1055066"}))
    monkeypatch.setattr(R, "fetch_messages", lambda *a, **k: {
        "ok": True, "messages": [_msg(BAD_USAGE)], "last_count_at": ""})
    posted = []

    def http(method, url, token, payload=None, timeout=180):
        posted.append(payload)
        return {"reports": [{"status": "ok", "updated": 12, "unchanged": 0}]}
    monkeypatch.setattr(R, "_http", http)
    rc = R.main(["--commit", "--api-token", "t", "--app-url", "https://x.example"])
    assert rc == R.EXIT_OK
    p = posted[0]
    assert len(p["events"]) == 12 and p["dry_run"] is False
    assert p["issues"] and p["issues"][0]["key"].startswith(
        "usf-screenshot-usage:Houston, TX:")
    assert "NOT applied" in p["issues"][0]["message"]


@pytest.fixture
def client(tmp_path, monkeypatch):
    from ingest_fakes import isolate
    isolate(tmp_path, monkeypatch)
    monkeypatch.setenv("INVENTORY_API_TOKEN", "tok")
    monkeypatch.delenv("INVENTORY_API_TOKENS", raising=False)
    from app import app
    app.config["TESTING"] = True
    return app.test_client()


def test_ingest_events_raises_caller_issues(client):
    from core import feed_health
    body = {"source": "usf-screenshot-ocr", "events": [], "issues": [
        {"key": "usf-screenshot-usage:Houston, TX:<dec1>",
         "message": "typed usage not applied", "severity": "warn"}]}
    r = client.post("/api/email/ingest-events", json=dict(body, dry_run=True),
                    headers={"X-Inventory-Token": "tok"})
    assert r.status_code == 200
    assert not feed_health.snapshot().get("issues")
    r = client.post("/api/email/ingest-events", json=body,
                    headers={"X-Inventory-Token": "tok"})
    assert r.status_code == 200
    assert "ingest:usf-screenshot-usage:Houston, TX:<dec1>" in feed_health.snapshot()["issues"]
    bad = client.post("/api/email/ingest-events", json={"issues": "x"},
                      headers={"X-Inventory-Token": "tok"})
    assert bad.status_code == 400
