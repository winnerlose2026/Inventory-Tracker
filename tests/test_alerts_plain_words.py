"""The 12/30/2026 "7 thing(s) need a look" email: six of the seven were the
tracker misreading ordinary mail, one needed JD, and nothing said which."""
import io
from datetime import datetime, timedelta, timezone

import openpyxl
import pytest

from core import feed_health
from integrations import alert_email, alert_text, rep_absence, watchdog
from integrations import chefs_warehouse_po_parser as cw
from integrations import email_scanner as es
from integrations.usfoods_inventory_report import parse_report_xlsx

NOW = datetime(2026, 12, 30, 13, 40, tzinfo=timezone.utc)
TOM = "tom.foley@usfoods.com"
OOO = ("I will be out of the office the week of the 28th and returning January "
       "4th.\r\n\r\nRob Hanson will be covering emails.\r\n\r\n"
       "ROBERT.HANSON@usfoods.com\r\n\r\nThank you.\r\n\r\nTom Foley | Area Buyer\r\n"
       "tom.foley@usfoods.com")


@pytest.fixture
def sent(monkeypatch):
    box = []
    monkeypatch.setattr(watchdog, "_send_email", lambda s, b, h="":
                        (box.append((s, b, h)) or (True, "sent")))
    monkeypatch.delenv("ALERTS_ENABLED", raising=False)
    return box


def _green(now):
    rec = feed_health._load()
    ts = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for n in ("mailbox-scan", "forecast-burn", "backup"):
        rec["feeds"][n] = {"ok": True, "last_attempt": ts, "last_ok": ts, "detail": ""}
    feed_health._save(rec)


def _age(key, days, now=NOW):
    rec = feed_health._load()
    rec["issues"][key]["first_seen"] = (now - timedelta(days=days)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    feed_health._save(rec)


# --- root causes -------------------------------------------------------------

def _xlsx(rows):
    wb = openpyxl.Workbook()
    for r in rows:
        wb.active.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _zebulon(labels=("CURRENT", "ON ORDER", "Forecast", "Forecast")):
    return _xlsx([
        [None, None, None, *labels],
        ["*ITEM", "Vendor#", "Description", "ON HAND", datetime(2027, 1, 20),
         datetime(2027, 1, 3), datetime(2027, 1, 10)],
        [1055010, 1184, "BAGEL, EGG", 28, 0, 3.53, 3.31],
        [7095637, 1150, "BAGEL, PLN", 77, 24, 13.52, 12.98]])


def test_zebulon_header_split_over_two_rows_gives_usage_and_on_order():
    r = parse_report_xlsx(_zebulon())
    assert r.warnings == [] and r.week_label == "Forecast 1/3/2027"
    egg, plain = r.lines
    assert (egg.cases_on_hand, egg.on_order, egg.weekly_usage) == (28, 0, 3.42)
    assert (plain.cases_on_hand, plain.on_order, plain.weekly_usage) == (77, 24, 13.25)


def test_a_merged_forecast_cell_carries_right_but_on_order_never_does():
    r = parse_report_xlsx(_zebulon(("CURRENT", "ON ORDER", "Forecast", None)))
    assert r.lines[1].weekly_usage == 13.25
    r = parse_report_xlsx(_zebulon(("CURRENT", "ON ORDER", None, None)))
    assert r.lines[1].weekly_usage is None and r.warnings


def test_cw_item_is_recognised_without_the_hh():
    assert cw.resolve_variety("10507825", "BAGELS EVERYTHING") == "Everything"
    assert cw.resolve_variety("10507825SLD", "BAGELS EVERYTHING SLICED") == "Everything Sliced"
    assert cw.resolve_variety("10599999", "H&H BAGELS ONION") == "Onion"
    # name and item number disagree: never guess
    assert cw.resolve_variety("10507825", "BAGELS SESAME") == ""
    assert cw.resolve_variety("10599999", "MYSTERY") == ""


def test_cw_learns_item_numbers_from_pos_on_file():
    learned = cw.learned_items([{"lines": [
        {"cw_item": "10511111", "variety": "Onion"},
        {"cw_item": "10511111SLD", "variety": "Onion Sliced"},
        {"cw_item": "10522222", "variety": "Egg"},
        {"cw_item": "10522222", "variety": "Plain"},
        {"cw_item": "10533333", "variety": ""}]}])
    assert learned == {"10511111": "Onion"}
    assert cw.resolve_variety("10511111", "NEW WORDING", learned) == "Onion"


@pytest.mark.parametrize("text,is_po", [
    ("you may receive purchase orders (POs) for Bensenville (2099, 3Y)", False),
    ("PURCHASE ORDER # 1293018", True),
    ("Purchase Order\nBAGEL, PLN 4.25 Z", True),
    ("Purchase order summary 24 CS", True)])
def test_a_letter_about_purchase_orders_is_not_an_order(monkeypatch, text, is_po):
    import pypdf
    page = type("P", (), {"extract_text": lambda self: text})()
    monkeypatch.setattr(pypdf, "PdfReader",
                        lambda b: type("R", (), {"pages": [page]})())
    assert es._pdf_text_looks_like_po(b"%PDF") is is_po


def _report(sender, subject, xlsx):
    return es._usfoods_inventory_report_to_events("", "", sender, "<m>", subject,
                                                  xlsx=xlsx)


def test_a_sale_flyer_is_quiet_but_a_new_reps_count_is_not():
    promo = _xlsx([["APN", "DESCRIPTION", "CURRENT ON HAND"],
                   [1700962, "BEEF, BOTTOM SIRLOIN", 33],
                   [1771492, "BEEF, CHUCK", 83]])
    assert _report("ari@usfoods.com", "Holiday Promo", promo) == ([], [])
    ev, errs = _report("new.rep@usfoods.com", "numbers", _zebulon())
    assert ev == [] and "unknown rep" in errs[0]


# --- out of office -----------------------------------------------------------

def test_out_of_office_reply_names_the_return_date_and_the_cover():
    assert rep_absence.note(TOM, "Automatic reply: x", OOO, "2026-12-24T15:33:35Z")
    a = rep_absence.for_warehouse("Houston, TX", NOW)
    assert (a["name"], a["until"]) == ("Tom Foley", "2027-01-04")
    assert a["cover"] == {"name": "Rob Hanson", "email": "robert.hanson@usfoods.com"}
    assert rep_absence.for_warehouse(
        "Houston, TX", datetime(2027, 1, 4, 14, tzinfo=timezone.utc)) == {}


def test_the_covers_count_lands_on_the_right_warehouse_and_only_while_covering(monkeypatch):
    rep_absence.note(TOM, "Automatic reply: x", OOO, "2026-12-24T15:33:35Z")
    who = "robert.hanson@usfoods.com"
    assert rep_absence.cover_for(who, NOW) == ("US Foods", "Houston, TX")
    assert rep_absence.cover_for(who, NOW + timedelta(days=30)) == (None, None)
    monkeypatch.setattr(rep_absence, "covers", lambda now=None: {who: "Houston, TX"})
    ev, errs = _report(who, "RE: H&H Bagels: Houston inventory", _zebulon())
    assert errs == [] and {e.item.warehouse for e in ev} == {"Houston, TX"}
    from integrations.usf_screenshot import senders_for_warehouse
    assert who in senders_for_warehouse("Houston, TX")


def test_absence_ignores_strangers_and_covers_at_another_company():
    assert not rep_absence.note("x@evil.example", "Automatic reply: x", OOO,
                                "2026-12-24T15:33:35Z")
    rep_absence.note(TOM, "Automatic reply: x",
                     "Back 1/4. Contact bob@evil.example", "2026-12-24T15:33:35Z")
    assert rep_absence.for_warehouse("Houston, TX", NOW)["cover"] == {}
    assert rep_absence.covers(NOW) == {}


# --- wording and routing -----------------------------------------------------

def _dec30():
    """The seven issues of the 12/30 email, as stored."""
    ri = feed_health.raise_issue
    pdf = ("PO PDF 'IMPORTANT: Network Update - Plainfield': could not be read -- 0 "
           "lines (PO# not found).")
    ri("po-parse:<FT1>", "'IMPORTANT: Network Update - Plainfield' from "
       "VendorCompliance.Shared@usfoods.com (JD@ms.hhbagels.com): " + pdf, "error")
    for i in "ab":
        ri("partial-parse:" + i, "partial parse: inventory & usage report (Zebulon, "
           "NC): on hand was read but NO usage column was found (expected Cases / "
           "Forecast) -- weekly usage not refreshed. Headers seen: *ITEM | " + i)
    ri("unknown-rep:1", "inventory & usage report ('Holiday Promo'): unknown rep "
       "'Ari.Gonzales@usfoods.com' -- add them to usfoods_inventory_report.X")
    for n in ("1291179", "1293018"):
        ri("unmapped:" + n, f"chefs-warehouse PO {n}: unmapped descriptions "
           "['BAGELS EVERYTHING'] -- add them to chefs_warehouse_po_parser.X")
    ri("warehouse-stale:Houston, TX",
       "Houston, TX (US Foods) has not sent a count in 9 days (last: 2026-12-21).")


def test_houston_card_says_who_to_email_and_hands_over_the_email():
    _dec30()
    rep_absence.note(TOM, "Automatic reply: x", OOO, "2026-12-24T15:33:35Z")
    d = alert_text.describe("warehouse-stale:Houston, TX", feed_health.snapshot()[
        "issues"]["warehouse-stale:Houston, TX"], NOW)
    assert d["title"] == "Houston’s count is 9 days old"
    assert "Tom Foley is out of office until Mon, Jan 4" in d["why"]
    assert "Rob Hanson" in d["do"]
    assert d["link"][0] == "Email Rob"
    assert d["link"][1].startswith("mailto:robert.hanson@usfoods.com?subject=")


def test_the_same_problem_is_one_line_and_no_code_names_reach_the_email(sent):
    _dec30()
    _green(NOW)
    watchdog.run(NOW)
    assert len(sent) == 1
    subject, body, html = sent[0]
    assert subject == "Today: An order email couldn’t be read (+1 more)"
    for noise in ("CW_DESCRIPTION", "REPORT_SENDER", "Headers seen", "partial parse",
                  "unmapped descriptions", "thing(s)", "/api/"):
        assert noise not in body and noise not in html
    assert body.count("Zebulon") == 1
    assert "<script" not in html and "Do this:" in html


def test_one_document_is_one_alert_not_three():
    import inventory_tracker as it
    _green(NOW)
    err = "PO PDF 'X': could not be read -- 0 lines (PO# not found)."
    feed_health.raise_issue("po-parse:<m1@x>", "'X' from a@usfoods.com: " + err, "error")
    it.save_scan_health({"ts": datetime.now().isoformat(), "po_failures": [err]})
    it._write_json(it.UNPARSED_REPORTS_FILE, [
        {"id": "<m1@x>", "sender": "a@usfoods.com", "subject": "X",
         "received": "2026-12-23T17:40:13Z"}])
    keys = watchdog.run(NOW, send=False)["issues"]
    assert [k for k in keys if k.startswith(("po-parse", "scan-po", "unparsed"))] == [
        "po-parse:<m1@x>"]


def test_the_trackers_own_problems_never_email_until_they_last_three_days(sent):
    _green(NOW)
    feed_health.raise_issue("unmapped:1", "PO 1: unmapped descriptions ['X']")
    _age("unmapped:1", 1)
    watchdog.run(NOW)
    assert sent == []
    later = NOW + timedelta(days=3)
    _green(later)
    watchdog.run(later)
    assert len(sent) == 1 and "Hasn’t cleared by itself" in sent[0][1]


def test_a_this_week_item_waits_for_morning_and_repeats_every_third_day(sent):
    evening = NOW - timedelta(hours=17)
    _green(evening)
    watchdog.run(evening)
    feed_health.raise_issue("po-gap:US Foods|Alcoa, TN", "Alcoa: no PO for 40 days")
    _green(evening)
    watchdog.run(evening + timedelta(hours=1))
    assert sent == []
    days = []
    for n in range(7):
        t = NOW + timedelta(days=n)
        _green(t)
        before = len(sent)
        watchdog.run(t)
        days.append(len(sent) - before)
    assert days == [1, 0, 0, 1, 0, 0, 1]


def test_every_key_the_code_raises_has_words_and_bad_input_never_breaks_it():
    for key in ("po-total:1", "po-stuck:1", "po-chase:1", "po-untracked:1",
                "po-arrived-unconfirmed:1", "junk-mail:<x>", "report-held:Zebulon, NC:<x>",
                "on-order-mismatch:Zebulon, NC", "login-global-backoff",
                "inventory-empty", "graph-subscriptions:renew-urgent", "books:x",
                "warehouse-stale:", "production-sheet:x", "brand-new:thing"):
        d = alert_text.describe(key, {"message": "", "severity": "warn"}, NOW)
        assert d["tier"] in ("now", "soon", "tracker") and d["title"], key
        assert d["do"] or d["tier"] == "tracker", key


def test_text_from_an_email_is_escaped():
    d = alert_text.describe("odd:1", {"message": "<img src=x onerror=1> bad"}, NOW)
    out = alert_email.html([d], [], {}, "https://x")
    assert "<img src=x" not in out and "&lt;img" in out


def test_closed_alerts_are_remembered_and_trend_waits_for_two_weeks_of_log():
    feed_health.raise_issue("unmapped:1", "a")
    feed_health.clear_issue("unmapped:1")
    feed_health.raise_issue("books:1", "b")
    feed_health.clear_issues_with_prefix("books:")
    now = datetime.now(timezone.utc) + timedelta(seconds=5)
    stats = watchdog._week_stats(feed_health.snapshot(), now)
    assert stats == {"cleared_7d": 2}
    rec = feed_health._load()
    rec["resolved"][0].update(first_seen=(now - timedelta(days=9)).isoformat(),
                              closed_at=(now - timedelta(days=15)).isoformat())
    assert watchdog._week_stats(rec, now)["prev_7d"] == 1


def test_alert_email_carries_the_real_logo_within_the_send_limits():
    (img,) = alert_email.logo_attachment()
    assert img["content_type"] == "image/png" and len(img["content_b64"]) < 40000


# --- review findings on PR #54 ----------------------------------------------

@pytest.mark.parametrize("key,severity", [
    ("feed-stale:backup-offsite", "error"), ("feed-failing:mailbox-scan", "warn"),
    ("feed-stale:some-new-required-feed", "error")])
def test_a_required_feed_that_stops_is_todays_problem(key, severity):
    d = alert_text.describe(key, {"message": "X has not run", "severity": severity}, NOW)
    assert d["tier"] == "now"


def test_scan_and_watchdog_share_one_unparsed_issue_so_it_can_grow_old():
    import inventory_tracker as it
    from blueprints.email import _collect_scan_issues
    _green(NOW)
    entry = {"id": "<m9@x>", "sender": "rep@usfoods.com", "subject": "Weekly inventory",
             "mailbox": "jd", "received": "2026-12-23T17:40:13Z"}
    it._write_json(it.UNPARSED_REPORTS_FILE, [entry])
    scan = type("S", (), {"issues": [], "unparsed": [entry]})()
    (issue,) = _collect_scan_issues({}, scan)
    feed_health.raise_issue(issue["key"], issue["message"], issue["severity"])
    _age(issue["key"], 4)
    old = feed_health.snapshot()["issues"][issue["key"]]["first_seen"]
    watchdog.run(NOW, send=False)
    left = {k: v for k, v in feed_health.snapshot()["issues"].items()
            if k.startswith("unparsed:")}
    assert list(left) == [issue["key"]] and left[issue["key"]]["first_seen"] == old


def test_an_issue_that_flaps_keeps_its_age():
    feed_health.raise_issue("unmapped:7", "x")
    _age("unmapped:7", 5)
    old = feed_health.snapshot()["issues"]["unmapped:7"]["first_seen"]
    feed_health.clear_issue("unmapped:7")
    feed_health.raise_issue("unmapped:7", "x")
    assert feed_health.snapshot()["issues"]["unmapped:7"]["first_seen"] == old


def test_one_cover_for_two_warehouses_is_never_guessed():
    rep_absence.note(TOM, "Automatic reply: x", OOO, "2026-12-24T15:33:35Z")
    rep_absence.note("sam.travlos@usfoods.com", "Automatic reply: x", OOO,
                     "2026-12-24T15:33:35Z")
    assert rep_absence.cover_for("robert.hanson@usfoods.com", NOW) == (None, None)
