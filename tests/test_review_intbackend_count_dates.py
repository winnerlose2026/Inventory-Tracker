"""Undated on-hand counts (int-backend follow-up to the sync slice's refusal):

* _apply_email_event dates a count by source_received_at when count_date is
  empty, and refuses only a count with neither.
* The mail scanner stamps the received time on every count (ms365 Graph
  receivedDateTime; IMAP INTERNALDATE when the Date header is missing).
* The Cheney on-hand CSV takes the filename's date, and the HTTPS route
  stamps the drop's received time (as_of).
"""
import email

import inventory_tracker as it
import sync_inventory as sync
from integrations import email_scanner as ES
from integrations.base import SyncItem
from integrations.email_scanner import EmailEvent

from ingest_fakes import isolate, mime, sku

KEY, REC = sku("Plain", "Ocala", "Ocala, FL", distributor="Cheney Brothers",
               qty=100.0, last_count_at="2026-11-20T12:00:00")
REP = "maria.hernandez@usfoods.com"
TABLE = ("<table><tr><td>ITEM</td><td>Vendor#</td><td>CURRENT ON HAND</td></tr>"
         "<tr><td>7095637</td><td>1150</td><td>{q}</td></tr></table>")


def _report():
    return {"unmatched": [], "changes": [], "updated": 0, "unchanged": 0,
            "source": "test"}


def _evt(**kw):
    return EmailEvent(event_type="on_hand",
                      item=SyncItem(quantity=40, distributor="Cheney Brothers",
                                    variety="Plain", warehouse="Ocala, FL", unit="cs"),
                      source_message_id="m1", **kw)


def test_undated_count_takes_the_received_time():
    inv, usage, rep = {KEY: dict(REC)}, [], _report()
    sync._apply_email_event(_evt(source_received_at="2026-11-30T14:00:00Z"),
                            inv, usage, "2026-12-01T10:00:00", rep, False)
    assert not rep.get("rejected"), rep
    assert inv[KEY]["quantity"] == 40
    assert inv[KEY]["last_count_at"] == "2026-11-30T14:00:00Z"


def test_count_with_neither_date_is_still_refused():
    inv, usage, rep = {KEY: dict(REC)}, [], _report()
    sync._apply_email_event(_evt(), inv, usage, "2026-12-01T10:00:00", rep, False)
    assert inv[KEY]["quantity"] == 100.0 and rep["rejected"]
    assert any(i["key"].startswith("onhand-undated:") for i in rep["issues"])


def test_explicit_count_date_wins_over_received_time():
    e = sync._with_count_date_fallback(
        _evt(count_date="2026-11-28", source_received_at="2026-11-30T14:00:00Z"))
    assert e.count_date == "2026-11-28"
    restock = EmailEvent(event_type="restock", item=_evt().item,
                         source_received_at="2026-11-30T14:00:00Z")
    assert sync._with_count_date_fallback(restock).count_date == ""


def test_apply_events_dates_an_ingest_events_count(tmp_path, monkeypatch):
    isolate(tmp_path, monkeypatch, inventory={KEY: dict(REC)})
    rep = sync._apply_events([_evt(source_received_at="2026-11-30T14:00:00Z")])
    assert not rep.get("rejected"), rep
    assert it.load_inventory()[KEY]["last_count_at"] == "2026-11-30T14:00:00Z"


def _undated(m):
    del m["Date"]
    return email.message_from_bytes(m.as_bytes())


def test_scanner_stamps_received_time_on_counts():
    msg = _undated(mime(REP, "Weekly numbers", html=TABLE.format(q=12)))
    ev, _e, _c = ES.parse_message_with_errors(
        msg, received_at="2026-11-30T14:00:00Z")
    counts = [e for e in ev if e.event_type == "on_hand"]
    assert counts and all(e.source_received_at == "2026-11-30T14:00:00Z"
                          and e.count_date for e in counts)


def test_imap_internaldate_dates_a_message_without_a_date_header(monkeypatch):
    msg = _undated(mime(REP, "Weekly numbers", html=TABLE.format(q=9)))

    class F:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, u, p):
            pass

        def select(self, folder):
            pass

        def search(self, charset, crit):
            return "OK", [b"1"]

        def fetch(self, mid, spec):
            assert "INTERNALDATE" in spec
            return "OK", [(b'1 (INTERNALDATE "30-Nov-2026 09:00:00 -0500" BODY[] {1}',
                           msg.as_bytes())]

        def store(self, *a):
            return "OK", []
    monkeypatch.setattr(ES.imaplib, "IMAP4_SSL", F)
    for k, v in {"EMAIL_IMAP_HOST": "imap.x", "EMAIL_IMAP_USER": "u",
                 "EMAIL_IMAP_PASSWORD": "p", "EMAIL_IMAP_SEARCH": "ALL"}.items():
        monkeypatch.setenv(k, v)
    res = ES.ScanResult(source="imap")
    ES.EmailInboxClient()._scan_imap(res, 50)
    counts = [e for e in res.events if e.event_type == "on_hand"]
    assert counts and counts[0].source_received_at == "2026-11-30T14:00:00Z"
    assert counts[0].count_date.startswith("2026-11-30")


def test_imap_internaldate_parser():
    assert ES._imap_internaldate(
        b'1 (INTERNALDATE "01-Dec-2026 14:26:49 -0500" BODY[] {12}') == \
        "2026-12-01T19:26:49Z"
    assert ES._imap_internaldate(b"1 (BODY[] {1}") == ""


CSV = (b"item,description,warehouse,on hand\n"
       b"\n")


def test_cheney_csv_filename_date():
    from integrations.cheney_csv_inventory import _date_from_filename, _date_undated
    assert _date_from_filename("HH_onhand_20261130.csv") == "2026-11-30"
    assert _date_from_filename("onhand-2026-11-30.csv") == "2026-11-30"
    assert _date_from_filename("OrderGuide.csv") == ""
    evs = _date_undated([{"count_date": ""}, {"count_date": "2026-11-29"}],
                        "x_20261130.csv")
    assert [e["count_date"] for e in evs] == ["2026-11-30", "2026-11-29"]


def test_cheney_csv_route_stamps_as_of(tmp_path, monkeypatch):
    isolate(tmp_path, monkeypatch, inventory={KEY: dict(REC)})
    monkeypatch.setenv("INVENTORY_API_TOKEN", "tok")
    monkeypatch.delenv("INVENTORY_API_TOKENS", raising=False)
    import integrations.cheney_csv_inventory as C
    monkeypatch.setattr(C, "parse_inventory_csv", lambda text, filename="", **kw: ([{
        "event_type": "on_hand", "item": {"quantity": 33, "distributor": "Cheney Brothers",
                                          "variety": "Plain", "warehouse": "Ocala, FL",
                                          "unit": "cs"},
        "source_message_id": "cheney-csv:x#1", "source_subject": "s"}], []))
    from app import app
    app.config["TESTING"] = True
    c = app.test_client()
    H = {"X-Inventory-Token": "tok"}
    r = c.post("/api/ingest/cheney-inventory-csv?filename=x.csv&as_of=nope",
               data="a", headers=H)
    assert r.status_code == 400
    # no date anywhere: refused, the count stands
    r = c.post("/api/ingest/cheney-inventory-csv?filename=x.csv", data="a", headers=H)
    assert r.get_json()["reports"][0].get("rejected")
    assert it.load_inventory()[KEY]["quantity"] == 100.0
    r = c.post("/api/ingest/cheney-inventory-csv?filename=x.csv"
               "&as_of=2026-11-30T11:00:00Z", data="a", headers=H)
    assert not r.get_json()["reports"][0].get("rejected"), r.get_json()
    inv = it.load_inventory()[KEY]
    assert inv["quantity"] == 33 and inv["last_count_at"] == "2026-11-30T11:00:00Z"


def test_sync_cheney_feeds_passes_the_file_time():
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import sync_cheney_feeds as B
    url = B._ingest_url("https://x", "/api/ingest/cheney-inventory-csv", "0",
                        "a b.csv", as_of="2026-11-30T11:00:00Z")
    assert "as_of=2026-11-30T11%3A00%3A00Z" in url and "a+b.csv" in url
    assert "as_of" not in B._ingest_url("https://x", "/r", "0", "a.csv")


def test_cheney_stock_endpoint_holds_undated_on_hand(monkeypatch):
    import importlib.util
    import sys
    from pathlib import Path
    scripts = Path(__file__).resolve().parent.parent / "scripts"
    sys.path.insert(0, str(scripts))
    spec = importlib.util.spec_from_file_location(
        "ingest_cheney_stock_from_endpoint",
        scripts / "ingest_cheney_stock_from_endpoint.py")
    C = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(C)
    posted = []
    fac = {"warehouse": "Ocala, FL", "count_date": "2026-11-07", "image_b64": "aGk="}
    monkeypatch.setattr(C, "_get", lambda *a, **k: {"ok": True, "errors": [],
                                                    "facilities": [fac]})
    monkeypatch.setattr(C, "_post", lambda *a, **k: posted.append(a) or {"reports": [{}]})
    monkeypatch.setattr(C.ocr, "fmt_event_row", lambda e: "row")
    monkeypatch.setattr(C.ocr, "events_from_image", lambda *a, **k: ([{
        "event_type": "on_hand", "item": {"variety": "Plain", "warehouse": "Ocala, FL"}}],
        [], []))
    rc = C.main(["--api-token", "tok", "--app-url", "https://app", "--commit"])
    assert rc == 2 and posted == []          # held, nothing posted
    fac["received"] = "2026-11-09T14:00:00Z"
    rc = C.main(["--api-token", "tok", "--app-url", "https://app", "--commit"])
    ev = posted[-1][2]["events"][0]
    assert rc == 0 and ev["count_date"] == ev["source_received_at"] == "2026-11-09T14:00:00Z"
