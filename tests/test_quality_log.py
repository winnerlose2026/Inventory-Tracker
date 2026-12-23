"""Production lots and quality checks (integrations/quality_log.py)."""
import io
from datetime import date, datetime

import openpyxl
import pytest

import inventory_tracker as it
from integrations import quality_log as ql

GOOD = {"date": "2026-12-21", "lot": "1150122126", "appearance": 5, "crust": 4, "crumb": 4,
        "flavor": 5, "weights": "4.3, 4.4 4.5", "reviewer": "JD"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("INVENTORY_API_TOKEN", "t")
    import app as app_mod
    c = app_mod.app.test_client()
    c.environ_base["HTTP_X_INVENTORY_TOKEN"] = "t"
    return c


def _sheet():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Monday"
    ws.append(["Date", "Bake Time of Day", "Lot # if Available", "Bagel Variety", "Bagel Type",
               "Color", "Appearance (1-5)", "Crust (1-5)", "Crumb (1-5)", "Flavor (1-5)",
               "Avg. Weight (oz)", "Score", "Notes/Issues", "Reviewed"])
    ws.append([datetime(2025, 3, 3), "Morning", 1160030325, "Plain", "Full Bake", "Golden Brown",
               5, 5, 4, 5, "=SUM(4.3+4.3+4.4)/3", "=SUM(G2:J2)", "Great shine", "JD", "New Recipe"])
    ws.append([datetime(2025, 3, 3), "Afternoon", "N/A", "Poppy", "ParBake", "Golden Brown",
               4, 4, 4, 4, 4.5, "=SUM(G3:J3)", "Good", "JD"])
    ws.append([None] * 11 + ["=SUM(G4:J4)"])           # the sheet's empty score rows
    ws.append([datetime(2025, 3, 4), "Morning", "N/A", "Plain", "ParBake", "Golden Brown",
               9, 4, 4, 4, 4.5, None, "", "JD"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_lot_number_spells_out_the_bagel_and_the_bake_date():
    assert ql.parse_lot("1158122126") == {"variety": "Everything", "bake_type": "ParBake",
                                          "bake_date": "2026-12-21"}
    assert ql.parse_lot("1160021025")["bake_type"] == "Full Bake"
    assert ql.parse_lot("1150999926")["bake_date"] == ""
    assert ql.parse_lot("N/A")["variety"] == ""


def test_twelve_digit_lot_numbers_decode_like_the_ten_digit_form():
    assert ql.parse_lot("115812212026") == {"variety": "Everything", "bake_type": "ParBake",
                                            "bake_date": "2026-12-21"}
    assert ql.parse_lot("116002102025")["bake_type"] == "Full Bake"
    assert ql.parse_lot("115099992026")["bake_date"] == ""
    e, errors = ql.clean_entry(dict(GOOD, lot="115012212026", variety="Sesame", bake_type=""),
                               date(2026, 12, 23))
    assert any("is Plain, not Sesame" in x for x in errors)
    e, errors = ql.clean_entry(dict(GOOD, lot="115012212026", variety="", bake_type=""),
                               date(2026, 12, 23))
    assert e["variety"] == "Plain" and e["bake_type"] == "ParBake"


def test_a_sheet_with_a_non_iso_date_does_not_break_the_lots():
    prod = [{"production_date": "12/21/2026", "warehouse": "W", "po_number": "1",
             "lines": [{"variety": "Plain", "cs_count": 3, "lot_number": "115012212026"}]},
            {"production_date": "2026-02-30", "warehouse": "W", "po_number": "2",
             "lines": [{"variety": "Plain", "cs_count": 4, "lot_number": "115012212026"}]}]
    (lot,) = ql.build_lots(prod, [])
    assert lot["cases"] == 7 and lot["bake_date"] == "2026-12-21"
    assert lot["lot_date_odd"] is False and lot["production_dates"] == []


def test_clean_entry_fills_from_the_lot_and_scores_out_of_20():
    e, errors = ql.clean_entry(GOOD, date(2026, 12, 23))
    assert not errors and (e["variety"], e["bake_type"]) == ("Plain", "ParBake")
    v = ql.view(e)
    assert v["score"] == 18 and v["avg_weight"] == 4.4


@pytest.mark.parametrize("change, word", [
    ({"appearance": 6}, "1 to 5"), ({"date": "2026-12-24"}, "future"), ({"date": ""}, "date"),
    ({"variety": "Sesame"}, "is Plain"), ({"weights": "440"}, "ounces"), ({"hold": True}, "issue"),
    ({"issue_type": "Nope"}, "choices"), ({"lot": "<b>1</b>"}, "characters"),
    ({"issue_type": "Other", "cases_affected": "nan"}, "number")])
def test_bad_input_is_refused_in_words(change, word):
    _e, errors = ql.clean_entry(dict(GOOD, **change), date(2026, 12, 23))
    assert any(word in x for x in errors), errors


def test_lots_join_sheets_and_checks_and_say_where_it_went():
    prod = [{"production_date": "2026-12-21", "warehouse": "Manassas, VA", "po_number": "4224275O",
             "lines": [{"variety": "Plain", "cs_count": 32, "lot_number": "1150122126"},
                       {"variety": "Sesame", "cs_count": 5, "lot_number": ""}]},
            {"production_date": "2025-12-03", "warehouse": "Riviera Beach, FL", "po_number": "9",
             "lines": [{"variety": "Plain", "cs_count": 40, "lot_number": "1150011242"}]}]
    log = [ql.clean_entry(dict(GOOD, issue_type="Mold / shelf life", hold=True), date(2026, 12, 23))[0],
           ql.clean_entry(dict(GOOD, lot="1160021025", date="2025-02-10"), date(2026, 12, 23))[0]]
    lots = {x["lot"]: x for x in ql.build_lots(prod, log)}
    a = lots["1150122126"]
    assert a["status"] == "hold" and a["cases"] == 32
    assert a["shipments"][0]["po_number"] == "4224275O"
    assert lots["1160021025"]["on_sheet"] is False and lots["1160021025"]["status"] == "checked"
    odd = lots["1150011242"]                    # spells 2042: the sheet's date wins
    assert odd["lot_date_odd"] and odd["bake_date"] == "2025-12-03"


def test_spreadsheet_keeps_every_weighing_and_reports_bad_rows():
    rows, problems = ql.read_workbook(io.BytesIO(_sheet()), date(2026, 12, 23))
    assert len(rows) == 2
    assert rows[0]["weights"] == [4.3, 4.3, 4.4] and rows[0]["tag"] == "New Recipe"
    assert rows[1]["variety"] == "Poppy Seed" and rows[1]["lot"] == ""
    assert len(problems) == 1 and "Monday row 5" in problems[0]


def test_import_twice_adds_nothing_the_second_time(client):
    def send(q=""):
        return client.post("/api/quality/import" + q, data={"file": (io.BytesIO(_sheet()), "q.xlsx")})
    assert send("?dry_run=1").get_json()["added"] == 2
    assert client.get("/api/quality").get_json()["checks"] == []
    assert send().get_json()["added"] == 2
    again = send().get_json()
    assert again["added"] == 0 and again["already_there"] == 2
    bad = client.post("/api/quality/import", data={"file": (io.BytesIO(b"nope"), "q.xlsx")})
    assert bad.status_code == 400


def test_add_edit_resolve_delete(client):
    body = dict(GOOD, date="2026-01-05", lot="1150010526", issue_type="Underweight",
                severity="Major", hold=True, cases_affected=12, request_id="r1")
    made = client.post("/api/quality/checks", json=body).get_json()["check"]
    assert client.post("/api/quality/checks", json=body).get_json()["repeat"] is True
    assert client.get("/api/quality").get_json()["lots"][0]["status"] == "hold"
    url = "/api/quality/checks/" + made["id"]
    done = client.put(url, json=dict(body, issue_status="resolved", action="Pulled")).get_json()["check"]
    assert done["hold"] is False and done["resolved_at"] and done["created_at"] == made["created_at"]
    assert client.get("/api/quality").get_json()["lots"][0]["status"] == "resolved"
    assert client.put(url, json=dict(body, date="")).status_code == 400
    assert client.delete(url).get_json()["ok"] is True
    assert client.delete(url).status_code == 404
    assert it._read_json(it.QC_LOG_FILE, None) == []


def test_needs_a_login():
    import app as app_mod
    c = app_mod.app.test_client()
    assert c.get("/api/quality").status_code in (401, 302, 403)
    assert c.post("/api/quality/checks", json=GOOD).status_code in (401, 403)
