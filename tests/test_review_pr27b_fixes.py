"""PR #27 second Code Review round (2026-12-02)."""
from __future__ import annotations

from datetime import date

from integrations import bagel_inventory_worksheet as W
from test_review_parsers_worksheet import _parse, _sheet


class _Jan(date):
    @classmethod
    def today(cls):
        return cls(2027, 1, 6)


def test_yearless_weeks_across_new_year_take_the_january_column(monkeypatch):
    # f-8b6cb2c6: "12/28" then "1/4" -- every yearless label used to get the
    # same year, so December dated later than January and its stale count won.
    monkeypatch.setattr(W, "date", _Jan)
    data = _sheet(["12/21", "12/28", "1/4"],
                  [["1055064", 1150, "BAGEL, PLAIN", 40, 5, 44, 6, 12, 7]])
    ws = _parse(data)
    assert ws.lines[0].cases_on_hand == 12
    assert not any("rightmost" in w for w in ws.warnings), ws.warnings


def test_dated_then_yearless_label_rolls_into_the_new_year():
    data = _sheet(["12.28.26", "1/4"],
                  [["1055064", 1150, "BAGEL, PLAIN", 44, 6, 12, 7]])
    ws = _parse(data)
    assert ws.lines[0].cases_on_hand == 12


def test_pcs_rows_convert_like_eaches():
    # f-9195d7bb: the parser and the apply path must agree that PC/PCS are eaches.
    from integrations.parsers._common import normalize_to_cases
    assert normalize_to_cases(120, "PCS", 60) == (2.0, "cs")
    assert normalize_to_cases(60, "pc", 60) == (1.0, "cs")


def test_deliberate_sku_removal_resets_the_shrink_baseline(monkeypatch):
    # f-beef5539: a deliberate delete takes a pre-* snapshot, which the
    # watchdog treats as the new starting point instead of a loss.
    import inventory_tracker as it
    from integrations import backups
    monkeypatch.setenv("INVENTORY_API_TOKEN", "tok")
    import app as app_mod
    app_mod.app.config["TESTING"] = True
    it.save_inventory({k: {"name": k.upper(), "quantity": 1.0, "unit": "cs",
                           "on_order": [], "warehouse": "Zebulon, NC"}
                       for k in ("x", "y")})
    labels = []
    monkeypatch.setattr(backups, "make_snapshot",
                        lambda label="manual", **kw: labels.append(label) or {"ok": True})
    c = app_mod.app.test_client()
    r = c.delete("/api/inventory/X", headers={"X-Inventory-Token": "tok"})
    assert r.status_code == 200
    assert labels and labels[0].startswith("pre-")
    r = c.delete("/api/inventory/Nope", headers={"X-Inventory-Token": "tok"})
    assert r.status_code == 404 and len(labels) == 1
