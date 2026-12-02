#!/usr/bin/env python3
"""Review fix: a parse-error stub retried with lines goes through the
normal resend / overlap checks instead of being swapped in place."""
import sys
sys.path.insert(0, ".")

import pytest

import inventory_tracker as it
import integrations.production_store as ps
from integrations.production_pdf_parser import parse_production_text


@pytest.fixture
def datadir(tmp_path, monkeypatch):
    monkeypatch.setattr(it, "DATA_DIR", tmp_path)
    monkeypatch.setattr(it, "PRODUCTION_FILE", tmp_path / "production.json")
    monkeypatch.setattr(ps, "ledger_po_index", lambda ledger=None: {})
    it._FILE_CACHE.clear()
    yield tmp_path
    it._FILE_CACHE.clear()


SUBJ = "Daily Production OCALA.PO.054511751617"
TEXT = ("CS Count SKU\n24 CS PARB-ONION\n32 CS PARB-ASIAGO\n"
        "56 Total CasesOCALA.PO.054511751617\nLot#\n1151091526\n1159091526\n")


def _record(mid, recv):
    sheet = parse_production_text(TEXT, subject=SUBJ, received_at=recv)
    return ps.record_from_sheet(sheet, message_id=mid, subject=SUBJ,
                                received_at=recv), sheet


def test_ocr_retry_of_stub_does_not_double_a_booked_sheet(datadir):
    stub = {"source_message_id": "<m1>", "lines": [], "parse_error": "scanned",
            "received_at": "2026-09-16T18:00:00Z", "subject": SUBJ,
            "ingested_at": "2026-09-16T18:01:00Z"}
    it.save_production([stub])
    r2, s2 = _record("<m2>", "2026-09-16T18:30:00Z")
    assert ps.store_parsed([(r2, s2.po_body, s2.po_subject)])[0][0] == "ingested"
    r1, s1 = _record("<m1>", "2026-09-16T18:00:00Z")      # OCR of the stub
    [(status, _)] = ps.store_parsed([(r1, s1.po_body, s1.po_subject)])
    recs = it.load_production()
    assert status == "superseded"
    assert len(recs) == 1
    assert sum(L["cs_count"] for L in recs[0]["lines"]) == 56
    assert "<m1>" in recs[0]["replaced"]
    # and the stub never comes back on a later retry
    assert ps.store_parsed([(r1, "", "")])[0][0] == "duplicate"
    assert len(it.load_production()) == 1


def test_stub_retry_alone_is_ingested_and_keeps_received_at(datadir):
    stub = {"source_message_id": "<m1>", "lines": [], "parse_error": "scanned",
            "received_at": "2026-09-16T18:00:00Z", "subject": SUBJ}
    it.save_production([stub])
    r1, s1 = _record("<m1>", "2026-09-17T00:00:00Z")
    [(status, _)] = ps.store_parsed([(r1, s1.po_body, s1.po_subject)])
    recs = it.load_production()
    assert status == "ingested" and len(recs) == 1
    assert recs[0]["received_at"] == "2026-09-16T18:00:00Z" and recs[0]["lines"]
