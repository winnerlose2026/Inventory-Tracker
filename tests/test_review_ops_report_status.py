"""report_status: newest-first Graph query that follows nextLink, and ET
times that respect daylight saving."""
from urllib.parse import parse_qs, urlparse

from integrations import report_status as RS


def test_rep_messages_orders_newest_first_and_follows_next_link(monkeypatch):
    urls = []
    pages = {
        0: {"value": [{"id": "a"}, {"id": "b"}],
            "@odata.nextLink": RS.GRAPH_BASE + "/users/x/messages?$skip=2"},
        1: {"value": [{"id": "c"}],
            "@odata.nextLink": RS.GRAPH_BASE + "/users/x/messages?$skip=3"},
        2: {"value": [{"id": "d"}]},
    }

    def fake_get(token, url):
        urls.append(url)
        return pages[len(urls) - 1]
    monkeypatch.setattr(RS, "_graph_get", fake_get)
    got = RS._rep_messages("t", "jd@x.com", "rep@usfoods.com",
                           "2026-11-01T00:00:00Z", top=2)
    assert [m["id"] for m in got] == ["a", "b", "c", "d"]
    q = parse_qs(urlparse(urls[0]).query)
    assert q["$orderby"] == ["receivedDateTime desc"]
    assert q["$filter"][0].startswith("receivedDateTime ge ")
    # bounded
    urls.clear()
    monkeypatch.setattr(RS, "_graph_get", lambda t, u: (urls.append(u) or {
        "value": [{"id": len(urls)}],
        "@odata.nextLink": RS.GRAPH_BASE + "/next"}))
    assert len(RS._rep_messages("t", "m", "r", "s", max_pages=3)) == 3


def test_eastern_time_follows_daylight_saving():
    assert RS._fmt_et("2026-07-01T16:00:00Z").startswith("Wed Jul 1, 12:00 PM")
    assert RS._fmt_et("2026-12-01T16:00:00Z").startswith("Tue Dec 1, 11:00 AM")
