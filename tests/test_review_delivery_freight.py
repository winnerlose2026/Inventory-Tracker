"""2026-12 review fixes on the Freight side:

* bad stored / posted values (pallets "2.0", "05/15/2026") never 500 the
  invoice list -- they are coerced at ingest and on merge;
* every PO on a consolidated truck is captured and indexed;
* a plain "CHEFS WAREHOUSE" consignee is placed by its ZIP;
* attachment fetches retry, a network error loses one attachment (not the
  scan), and what was parsed before a failed listing is kept;
* bad request bodies are a 400;
* the manual lead-times apply writes ONE audit row per PO;
* scripts/ingest_lineage_msg_folder.py: no duplicates, a real dry run, one
  auth header.
"""
from __future__ import annotations

import io
import json
import socket
import sys
import types
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest

from test_freight_merge_and_index import H, env  # noqa: F401  (fixture)


# --- 7. tolerant list / coercion ---------------------------------------------

def test_a_bad_stored_value_does_not_break_the_invoice_list(env):  # noqa: F811
    it, c = env
    it.save_freight_invoices([
        {"invoice_number": "F1", "total_due": "1,000.50", "pallets": "2.0", "cases": "112",
         "ship_date": "2026-11-02", "dest_dc": "Hanover, MD",
         "line_items": [{"description": "BASIS ITEM", "total": "900.50"}, "junk"]},
        {"invoice_number": "F2", "total_due": None, "pallets": "x", "cases": None,
         "ship_date": None},
    ])
    r = c.get("/api/freight/invoices", headers=H)
    assert r.status_code == 200
    s = r.get_json()["summary"]
    assert s["total_cost"] == 1000.5 and s["total_pallets"] == 2 and s["total_cases"] == 112
    assert s["by_category"]["BASIS ITEM"]["total"] == 900.5


def test_ingest_coerces_numbers_and_dates_and_heals_stored_records(env):  # noqa: F811
    it, c = env
    it.save_freight_invoices([{"invoice_number": "OLD", "pallets": "3.0",
                               "ship_date": "05/14/2026", "total_due": "300"}])
    r = c.post("/api/freight/ingest", headers=H, json={"invoices": [
        {"invoice_number": "F1", "total_due": "928.08", "pallets": "2.0", "cases": "112",
         "ship_date": "05/15/2026", "po_number": "1095389"}]})
    assert r.get_json()["ok"]
    recs = {x["invoice_number"]: x for x in it.load_freight_invoices()}
    f1, old = recs["F1"], recs["OLD"]
    assert (f1["pallets"], f1["cases"], f1["total_due"]) == (2, 112, 928.08)
    assert f1["ship_date"] == "2026-05-15" and f1["cost_per_pallet"] == 464.04
    assert old["pallets"] == 3 and old["ship_date"] == "2026-05-14"


# --- 8. every PO on the truck ---------------------------------------------------

PDF_TEXT = """Freight Invoice
Invoice #: 7020657208
Invoice Date: 05/27/2026
Shipment ID: 1022507        Ship Date: 05/15/2026
Pick-up:    H&H BAGELS
WOODSIDE, NY 11377
Consignee:  CHEFS WAREHOUSE
{addr}
{cityline}
Reference Numbers: SHIPPER REF #: 1022507, ORDER #: 1022507, PO: 1095389, PO: 1095390
BASIS ITEM     FLT 1.00   608.5800   608.58
Weight 2,300   Volume 0   Pallets 2   TOTAL DUE 928.08 USD
Distance(mi) 219   Cases 112
"""


def _parse(monkeypatch, cityline, addr="7477 CANDLEWOOD RD."):
    import integrations.lineage_freight_parser as P
    monkeypatch.setattr(P, "_pdf_text", lambda b: PDF_TEXT.format(addr=addr, cityline=cityline))
    return P.parse_freight_pdf(b"%PDF")


def test_every_po_on_the_invoice_is_captured(monkeypatch):
    inv = _parse(monkeypatch, "HANOVER, MD 21076")
    assert inv.po_numbers == ["1095389", "1095390"] and inv.po_number == "1095389"


def test_the_ship_date_index_has_every_po(env):  # noqa: F811
    it, c = env
    import blueprints.freight as F
    it.save_freight_invoices([{"invoice_number": "F1", "ship_date": "2026-05-15",
                               "po_number": "1095389", "po_numbers": ["1095389", "1095390"]}])
    assert F._freight_ship_date_index() == {"1095389": "2026-05-15", "1095390": "2026-05-15"}


# --- 9. CW consignee placed by ZIP ------------------------------------------------

@pytest.mark.parametrize("cityline,dc", [
    ("HANOVER, MD 21076", "Hanover, MD"),
    ("OPA LOCKA, FL 33054", "Opa Locka, FL"),
    ("OPA LOCKA, FL, 33054", "Opa Locka, FL"),
    ("ADDISON, IL 60101", "Chicago, IL"),
    ("BRONX, NY 10474", "Bronx, NY"),
    ("SOMEWHERE", "Hanover, MD"),                 # no ZIP: the old default
])
def test_chefs_warehouse_consignee_is_placed_by_zip(monkeypatch, cityline, dc):
    inv = _parse(monkeypatch, cityline)
    assert (inv.dest_dc, inv.distributor) == (dc, "Chefs Warehouse")


# --- 10. scan resilience ------------------------------------------------------------

class _Resp:
    def __init__(self, body):
        self._b = body if isinstance(body, bytes) else json.dumps(body).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _scan_env(tmp_path, monkeypatch):
    for k, v in (("MS365_TENANT_ID", "t"), ("MS365_CLIENT_ID", "c"),
                 ("MS365_CLIENT_SECRET", "s"), ("MS365_USER", "JD@ms.hhbagels.com")):
        monkeypatch.setenv(k, v)
    import time
    monkeypatch.setattr(time, "sleep", lambda s: None)


def test_scan_survives_attachment_timeouts_and_keeps_what_it_parsed(env, tmp_path,  # noqa: F811
                                                                      monkeypatch):
    it, c = env
    _scan_env(tmp_path, monkeypatch)
    import integrations.lineage_freight_parser as P
    from integrations.lineage_freight_parser import FreightInvoice
    monkeypatch.setattr(P, "parse_freight_pdf", lambda pb, **k: FreightInvoice(
        invoice_number=pb.decode(), ship_date="2026-11-02", po_number="393072B2",
        total_due=100.0, pallets=1, cases=56))
    state = {"m1_fails": 1}

    def urlopen(req, timeout=None):
        url = req.full_url
        if urllib.parse.urlparse(url).hostname == "login.microsoftonline.com":
            return _Resp({"access_token": "g"})
        if url.endswith("/m1/attachments/a1/$value"):
            if state["m1_fails"]:
                state["m1_fails"] -= 1
                raise urllib.error.URLError("reset")          # retried
            return _Resp(b"INV-1")
        if url.endswith("/m2/attachments/a2/$value"):
            raise socket.timeout("timed out")                 # lost: this one only
        if "/attachments?" in url:
            mid = "m1" if "/m1/" in url else "m2"
            return _Resp({"value": [{"id": "a1" if mid == "m1" else "a2",
                                     "name": "inv.pdf", "contentType": "application/pdf"}]})
        if "page2" in url:
            raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(b"{}"))
        if "/messages?" in url:
            msg = lambda i: {"id": f"m{i}", "subject": "Billable Invoice(s) from LINEAGE",  # noqa: E731
                             "from": {"emailAddress": {"address": "noreply@tms.e2open.com"}},
                             "hasAttachments": True}
            return _Resp({"value": [msg(1), msg(2)],
                          "@odata.nextLink": "https://graph.microsoft.com/v1.0/page2"})
        raise AssertionError(url)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    r = c.post("/api/freight/scan", json={"lookback_days": 14}, headers=H)
    body = r.get_json()
    assert r.status_code == 200 and body["ok"] is False      # the listing failed ...
    assert body["invoices_saved"] == 1                       # ... INV-1 kept anyway
    assert any("fetch-att failed" in e for e in body["errors"])
    assert [x["invoice_number"] for x in it.load_freight_invoices()] == ["INV-1"]


# --- 13. bad bodies -------------------------------------------------------------------

def test_freight_routes_answer_400_on_bad_bodies(env, tmp_path, monkeypatch):  # noqa: F811
    it, c = env
    _scan_env(tmp_path, monkeypatch)
    recorded = []
    import blueprints.freight as F
    monkeypatch.setattr(F, "_record_freight_scan", lambda *a, **k: recorded.append(a))
    for url, body in (("/api/freight/scan", [1]),
                      ("/api/freight/scan", {"since_date": 5}),
                      ("/api/freight/scan", {"since_date": "05/15/2026"}),
                      ("/api/freight/scan", {"mailboxes": ["a"]}),
                      ("/api/freight/ingest", [1]),
                      ("/api/freight/apply-ship-dates", "x")):
        r = c.post(url, json=body, headers=H)
        assert r.status_code == 400, (url, body, r.get_json())
    assert recorded == []


# --- 14. one audit row per PO -------------------------------------------------------

def test_manual_lead_times_apply_writes_one_audit_row_per_po(env, monkeypatch):  # noqa: F811
    it, c = env
    import blueprints.freight as F
    monkeypatch.setattr(F, "current_lead_time_model",
                        lambda: {"model": {}, "samples": [], "excluded": []})
    ship = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00")
    it.save_inventory({"plain bagel 4oz [usf - houston]": {
        "name": "Plain Bagel 4oz [USF - Houston]", "distributor": "US Foods",
        "warehouse": "Houston, TX", "quantity": 10,
        "on_order": [{"po_number": "393072B2", "qty": 56, "ship_date": ship,
                      "arrival_date": (datetime.now() + timedelta(days=30)).strftime(
                          "%Y-%m-%dT00:00:00"),
                      "arrival_source": "ship+transit", "transit_days": 29}]}})
    out = c.post("/api/freight/lead-times/apply", json={"dry_run": False}, headers=H).get_json()
    assert out["ok"] and out["pos_changed"] == 1, out
    rows = [a for a in it._read_json(it.INVENTORY_AUDIT_FILE, [])
            if a.get("po_number") == "393072B2"]
    assert len(rows) == 1 and rows[0]["source"] == "lead-times-apply", rows


# --- 16. the .msg backfill script ----------------------------------------------------

def _script(monkeypatch):
    fake = types.ModuleType("extract_msg")
    monkeypatch.setitem(sys.modules, "extract_msg", fake)
    sys.modules.pop("scripts.ingest_lineage_msg_folder", None)
    from scripts import ingest_lineage_msg_folder as S
    return S, fake


def test_msg_backfill_dedupes_and_dry_run_posts_nothing(tmp_path, monkeypatch):
    S, fake = _script(monkeypatch)
    (tmp_path / "a.msg").write_bytes(b"x")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.msg").write_bytes(b"x")
    opened = []

    class Att:
        longFilename = "inv.pdf"
        shortFilename = ""
        data = b"%PDF"

    class Msg:
        subject = "Billable Invoice(s) from LINEAGE FREIGHT MANAGEMENT LLC"
        messageId = ""
        attachments = [Att()]

    fake.openMsg = lambda p: (opened.append(p), Msg())[1]
    from integrations.lineage_freight_parser import FreightInvoice
    monkeypatch.setattr(S, "parse_freight_pdf",
                        lambda pb, **k: FreightInvoice(invoice_number=k["source_message_id"]))
    recs = S._walk_msg(tmp_path)
    assert len(opened) == 2 and len(recs) == 2            # a.msg read once, not twice

    posted = []
    monkeypatch.setattr(S, "_post", lambda *a, **k: posted.append(a) or {})
    monkeypatch.setattr(sys, "argv", ["x", str(tmp_path), "--app-url", "https://a.b",
                                      "--api-token", "t", "--dry-run"])
    assert S.main() == 0 and posted == []


def test_msg_backfill_sends_only_the_inventory_token(monkeypatch):
    S, _fake = _script(monkeypatch)
    seen = []

    def urlopen(req, timeout=None):
        seen.append({k.lower(): v for k, v in req.header_items()})
        return _Resp({"ok": True})
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    S._post("https://a.b", "t", [{"invoice_number": "1"}])
    assert seen[0]["x-inventory-token"] == "t" and "authorization" not in seen[0]
