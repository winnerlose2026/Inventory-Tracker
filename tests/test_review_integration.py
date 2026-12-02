"""Cross-slice fixes made while merging the 2026-12-01 code-review branches."""

from __future__ import annotations

import urllib.parse
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory

from test_freight_scan_graph_query import TOKEN, _Resp, _client


def test_freight_scan_ignores_a_lineage_subject_from_an_outside_sender(monkeypatch):
    """A "Lineage Freight Billable Invoice" subject is only trusted from a
    Lineage domain or an internal hhbagels.com forward."""
    import time
    monkeypatch.setattr(time, "sleep", lambda s: None)
    fetched = []

    def urlopen(req, timeout=None):
        url = req.full_url
        if urllib.parse.urlparse(url).hostname == "login.microsoftonline.com":
            return _Resp({"access_token": "graph-tok"})
        if "/attachments" in url:
            fetched.append(url)
            return _Resp({"value": []})
        if "/messages?" in url:
            return _Resp({"value": [
                {"id": "spoof", "subject": "Lineage Freight Billable Invoice",
                 "from": {"emailAddress": {"address": "billing@evil.example"}},
                 "hasAttachments": True},
                {"id": "fwd", "subject": "FW: Lineage Freight Billable Invoice",
                 "from": {"emailAddress": {"address": "jd@hhbagels.com"}},
                 "hasAttachments": True},
            ]})
        raise AssertionError(f"unexpected Graph call {url}")

    with TemporaryDirectory() as td:
        c = _client(Path(td), monkeypatch)
        monkeypatch.setattr(urllib.request, "urlopen", urlopen)
        r = c.post("/api/freight/scan", json={"lookback_days": 14, "dry_run": True},
                   headers={"X-Inventory-Token": TOKEN})
        assert r.status_code == 200, r.get_json()
    assert not any("/spoof/" in u for u in fetched)
    assert any("/fwd/" in u for u in fetched)
