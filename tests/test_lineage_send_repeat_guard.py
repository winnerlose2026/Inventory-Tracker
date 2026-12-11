"""JD 12/11: nothing goes to Lineage that repeats what they told us.

Belinda wrote on 12/10 that La Mirada moved 3209214C to 0900AM/23rd, pickup
1100AM/18th. US Foods confirmed the same appointment to us on 12/11 and a
session passed it on to her at 12:36 as news: "I sent this information to
you yesterday." """
from datetime import datetime, timezone

from integrations import po_delivery as D

UTC = timezone.utc
NOW = datetime(2026, 12, 11, 17, 36, tzinfo=UTC)
BEL = "bmorris@onelineage.com"

TRACK = {
    "3209214C": {"po_number": "3209214C", "status": "scheduled",
                 "requested_at": "2026-12-04T20:46:06Z",
                 "delivery_appt": "2026-12-23T09:00:00-08:00"},
    "2897175G": {"po_number": "2897175G", "status": "requested",
                 "requested_at": "2026-11-27T16:14:52Z"},
    "1248798": {"po_number": "1248798", "status": "delivered", "delivery_final": True,
                "delivered_at": "2026-12-16T12:00:00-05:00",
                "requested_at": "2026-11-27T16:14:52Z"},
}
CACHE = {
    "threads": {"c13": {"po_numbers": ["3209214C", "2897175G", "1248798"]}},
    "messages": {
        "b1210": {"conversation_id": "c13", "from": BEL, "sent": "2026-12-10T18:04:29Z",
                  "text": "Good afternoon\nI just received notification that this delivery "
                          "appt was changed to 0900AM/23rd for PO#3209214C. Please see below "
                          "screenshot. We can pick this up 1100AM/18th\nBelinda Morris"},
        "b1202": {"conversation_id": "c13", "from": BEL, "sent": "2026-12-02T23:23:59Z",
                  "text": "These will not be dispatched until next week\nPO 2897175G"},
    },
}
SENT_1236 = ("Hi Belinda,\n\nQuick update on PO 3209214C (US Foods, La Mirada, CA, 784 cs): "
             "US Foods has updated the PO on their end, and La Mirada receiving confirmed the "
             "delivery appointment for Wednesday 12/23 at 9:00 AM, confirmation #18167326. "
             "Pickup from Woodside stays Friday 12/18 at 11:00 AM.\n\nThanks,\nJD")


def test_the_1236_update_is_refused_as_a_repeat():
    hits = D.lineage_already_said(SENT_1236, TRACK, CACHE, NOW)
    assert [(h["po_number"], h["kind"]) for h in hits] == [("3209214C", "repeat")]
    assert "Belinda already told us this on Thu 12/10" in hits[0]["why"]


def test_a_real_change_still_goes_out():
    moved = SENT_1236.replace("12/23 at 9:00 AM", "12/22 at 9:00 AM")
    assert D.lineage_already_said(moved, TRACK, CACHE, NOW) == []


def test_the_1141_zebulon_ask_was_fine():
    ask = ("Hi Belinda and Rojean,\n\nChecking in on PO 2897175G (US Foods, Zebulon, NC, "
           "224 cs). It went out from Woodside on the Bozel truck yesterday, 12/10. Can you "
           "send over the confirmed delivery appointment at Zebulon?")
    assert D.lineage_already_said(ask, TRACK, CACHE, NOW) == []


def test_asking_about_a_po_she_just_answered_is_refused():
    cache = {"threads": CACHE["threads"], "messages": dict(CACHE["messages"], b1211={
        "conversation_id": "c13", "from": BEL, "sent": "2026-12-11T15:00:00Z",
        "text": "2897175G-delivery 0800AM/14th"})}
    ask = "Hi Belinda,\n\nAny update on PO 2897175G (US Foods, Zebulon, NC)?"
    hits = D.lineage_already_said(ask, TRACK, cache, NOW)
    assert hits and hits[0]["po_number"] == "2897175G"


def test_asking_about_a_confirmed_delivery_is_refused():
    ask = "Hi Belinda,\n\nCan you confirm PO 1248798 delivered?"
    hits = D.lineage_already_said(ask, TRACK, CACHE, NOW)
    assert hits == [{"po_number": "1248798", "kind": "ask",
                     "why": "already confirmed delivered 2026-12-16"}]


def test_send_endpoint_refuses_repeats_to_lineage_only(monkeypatch):
    import blueprints.email as E
    monkeypatch.setattr("inventory_tracker.load_po_delivery", lambda: TRACK)
    monkeypatch.setattr("inventory_tracker.load_po_delivery_threads", lambda: CACHE)
    monkeypatch.setattr(D, "_ET", D._ET)
    import integrations.po_delivery as P
    real = P.lineage_already_said
    monkeypatch.setattr(P, "lineage_already_said",
                        lambda t, tr, c, now, **kw: real(t, tr, c, NOW, **kw))
    body = {"body": SENT_1236}
    assert E._lineage_repeat_check(body, ["bmorris@onelineage.com"])
    assert E._lineage_repeat_check(body, ["robin.bell@usfoods.com"]) == []
    assert E._lineage_repeat_check(dict(body, allow_repeat=True, repeat_reason="JD asked"),
                                   ["bmorris@onelineage.com"]) == []
    html = {"html": "<p>" + SENT_1236.replace("\n", "<br>") + "</p>"}
    assert E._lineage_repeat_check(html, ["bmorris@onelineage.com"])


def test_html_to_text_handles_pathological_input_fast():
    """CodeQL py/polynomial-redos: a long run of '<' must not go quadratic."""
    import time
    from blueprints.email import _html_to_text
    t0 = time.time()
    _html_to_text("<" * 200000)
    assert time.time() - t0 < 2


def test_html_to_text_keeps_line_breaks_and_entities():
    from blueprints.email import _html_to_text
    out = _html_to_text("<p>PO 3209214C &amp; more</p><div>Pickup<br/>Fri 12/18</div>")
    lines = [ln.strip() for ln in out.split("\n") if ln.strip()]
    assert lines == ["PO 3209214C & more", "Pickup", "Fri 12/18"]


def test_line_split_long_space_run_is_fast_and_equivalent():
    import time
    t0 = time.time()
    D._split_lines("a." + " " * 100000 + "b")
    assert time.time() - t0 < 2
    parts = D._split_lines("Done.   Next line\nThird")
    assert parts == ["Done.", "Next line", "Third"]


def _cache(*msgs):
    return {"threads": CACHE["threads"],
            "messages": {f"m{i}": m for i, m in enumerate(msgs)}}


def _msg(sent, text, frm=BEL):
    return {"conversation_id": "c13", "from": frm, "sent": sent, "text": text}


def test_moving_back_to_a_date_lineage_replaced_is_news():
    """Lineage gave 12/20 on 12/05 and replaced it on 12/10; a move back to 12/20
    is not something they already told us."""
    cache = _cache(_msg("2026-12-05T18:00:00Z", "PO 3209214C delivery 0800AM/20th"),
                   _msg("2026-12-10T18:00:00Z", "PO 3209214C delivery 0900AM/23rd"))
    back = "Hi Belinda,\n\nPO 3209214C delivery is now 12/20 at 8:00 AM.\n\nThanks"
    assert D.lineage_already_said(back, TRACK, cache, NOW) == []
    same = "Hi Belinda,\n\nPO 3209214C delivery is 12/23 at 9:00 AM.\n\nThanks"
    assert D.lineage_already_said(same, TRACK, cache, NOW)


def test_a_new_time_or_role_on_a_known_day_is_news():
    cache = _cache(_msg("2026-12-10T18:00:00Z",
                        "delivery appt changed to 0900AM/23rd for PO 3209214C\nWe can pick up 1100AM/18th"))
    later = "Hi,\n\nPO 3209214C: US Foods moved the appointment to 2:00 PM 12/23."
    assert D.lineage_already_said(later, TRACK, cache, NOW) == []
    role = "Hi,\n\nPO 3209214C delivery is now 12/18 at 11:00 AM."
    assert D.lineage_already_said(role, TRACK, cache, NOW) == []
    no_time = "Hi,\n\nPO 3209214C delivery stays 12/23."
    assert D.lineage_already_said(no_time, TRACK, cache, NOW) == []


def test_answering_a_lineage_question_is_not_a_repeat():
    cache = _cache(_msg("2026-12-11T15:00:00Z",
                        "Can you confirm PO 3209214C delivery is still 0900AM/23rd?"))
    yes = "Yes -- PO 3209214C is still set for 12/23 at 9:00 AM."
    assert D.lineage_already_said(yes, TRACK, cache, NOW) == []
    # their statement, then a later question: the question adds nothing to what they said
    cache = _cache(_msg("2026-12-10T18:00:00Z", "PO 3209214C delivery 0900AM/23rd"),
                   _msg("2026-12-11T15:00:00Z", "Is PO 3209214C still 12/23?"))
    assert D.lineage_already_said(yes, TRACK, cache, NOW)
    cache["messages"]["m1"]["text"] = "Is PO 3209214C still 12/23 0900AM?"
    cache["messages"]["m1"]["id"] = "q1"
    asked = D.lineage_already_said(yes, TRACK, cache, NOW, reply_to="m1")
    assert asked == []
    # the send endpoint passes the Graph id, not the cache key
    cache["messages"]["m1"]["graph_id"] = "AAMk-graph-1"
    assert D.lineage_already_said(yes, TRACK, cache, NOW, reply_to="AAMk-graph-1") == []


def test_cancel_or_shortage_on_a_known_appointment_is_news():
    cache = _cache(_msg("2026-12-10T18:00:00Z", "PO 3209214C delivery 0900AM/23rd"))
    cancelled = ("US Foods cancelled the 12/23 9:00 AM delivery appointment for PO 3209214C. "
                 "Please hold the truck.")
    assert D.lineage_already_said(cancelled, TRACK, cache, NOW) == []
    short = "PO 3209214C delivered 12/23 at 9:00 AM but was rejected / 20 cs short"
    assert D.lineage_already_said(short, TRACK, cache, NOW) == []


def test_signature_address_does_not_switch_off_the_guard():
    sig = "\n\nJD\n109 West 27th Street, Suite #3B, New York, NY 10001"
    cache = _cache(_msg("2026-12-10T18:00:00Z", "PO 3209214C delivery 0900AM/23rd"))
    same = "Hi Belinda,\n\nPO 3209214C delivery is 12/23 at 9:00 AM." + sig
    assert D.lineage_already_said(same, TRACK, cache, NOW)
    # a date move without a clock time still counts as news
    stays = "Hi Belinda,\n\nPO 3209214C delivery stays 12/23." + sig
    assert D.lineage_already_said(stays, TRACK, cache, NOW) == []


def test_news_with_a_courtesy_question_goes_out():
    cache = _cache(_msg("2026-12-11T15:00:00Z", "PO 3209214C delivery 0900AM/23rd"))
    moved = "US Foods moved PO 3209214C to 12/22 at 9 AM. Can you confirm pickup still works?"
    assert D.lineage_already_said(moved, TRACK, cache, NOW) == []
    short = "PO 1248798 arrived 20 cs short -- can you check?"
    assert D.lineage_already_said(short, TRACK, cache, NOW) == []


def test_us_foods_ask_uses_the_24h_hold():
    # Belinda answered 30 weekday hours ago: fine for a US Foods PO (24h hold),
    # still held for anyone else (48h).
    now = datetime(2026, 12, 11, 17, 36, tzinfo=UTC)
    cache = _cache(_msg("2026-12-10T10:00:00Z", "2897175G delivery 0800AM/14th"))
    ask = "Hi Belinda,\n\nAny update on PO 2897175G?"
    assert D.lineage_already_said(ask, TRACK, cache, now,
                                  distributors={"2897175G": "US Foods"}) == []
    assert D.lineage_already_said(ask, TRACK, cache, now,
                                  distributors={"2897175G": "Other Dist"})


def test_lineage_subdomains_and_second_domain_count():
    assert D.is_lineage_addr("x@us.onelineage.com")
    assert D.is_lineage_addr("x@lineagelogistics.com")
    assert not D.is_lineage_addr("x@notonelineage.com")
    cache = _cache(_msg("2026-12-10T18:00:00Z", "PO 3209214C delivery 0900AM/23rd",
                        frm="x@lineagelogistics.com"))
    assert D.lineage_already_said("PO 3209214C delivery is 12/23 at 9:00 AM",
                                  TRACK, cache, NOW)


def test_api_token_caller_cannot_override(monkeypatch):
    import blueprints.email as E
    monkeypatch.setattr("inventory_tracker.load_po_delivery", lambda: TRACK)
    monkeypatch.setattr("inventory_tracker.load_po_delivery_threads", lambda: CACHE)
    import integrations.po_delivery as P
    real = P.lineage_already_said
    monkeypatch.setattr(P, "lineage_already_said",
                        lambda t, tr, c, now, **kw: real(t, tr, c, NOW, **kw))
    body = {"body": SENT_1236, "allow_repeat": True, "repeat_reason": "ok"}
    assert E._lineage_repeat_check(body, ["bmorris@onelineage.com"], token_caller=True)
    assert E._lineage_repeat_check(body, ["bmorris@onelineage.com"], token_caller=False) == []


def test_new_date_without_a_clock_time_plus_a_question_goes_out():
    cache = _cache(_msg("2026-12-11T15:00:00Z", "PO 3209214C delivery 0800AM/14th"))
    moved = "US Foods now wants PO 3209214C on 12/16 instead. Can you confirm that works?"
    assert D.lineage_already_said(moved, TRACK, cache, NOW) == []
    # ...but a bare ask with only a street address is still an ask
    sig = "\n\nJD\n109 West 27th Street, Suite #3B, New York, NY 10001"
    cache = _cache(_msg("2026-12-11T15:00:00Z", "PO 3209214C delivery 0800AM/14th"))
    ask = "Can you confirm PO 3209214C delivery time?" + sig
    held = D.lineage_already_said(ask, TRACK, cache, NOW)
    assert held and held[0]["kind"] == "ask"
    assert not D._ADDR_RE.search("US Foods now wants PO 3209214C on 12/16 instead.")


def test_five_digit_numbers_and_common_words_do_not_look_like_an_address():
    for line in (
        "US Foods appt #58213: PO 3209214C on 12/16 at 9:00 AM. Can you confirm?",
        "US Foods now wants PO 3209214C on 12/16 -- is there any way you can take it?",
        "PO 3209214C moved to 12/16, 2 drivers on the way. Floor space ok?",
    ):
        assert not D._ADDR_RE.search(line), line
    for line in ("109 West 27th Street, Suite #3B, New York, NY 10001",
                 "New York, NY 10001", "500 Main St."):
        assert D._ADDR_RE.search(line), line
    cache = _cache(_msg("2026-12-11T15:00:00Z", "PO 3209214C delivery 0800AM/14th"))
    for body in (
        "US Foods appt #58213: PO 3209214C on 12/16 at 9:00 AM. Can you confirm?",
        "US Foods now wants PO 3209214C on 12/16 -- is there any way you can take it?",
    ):
        assert D.lineage_already_said(body, TRACK, cache, NOW) == [], body


def test_trucking_prose_with_a_number_is_not_an_address():
    for line in ("US Foods now wants PO 3209214C on 12/16, it is a 2 hour drive",
                 "3 trucks on the road", "5 pallets in the lane"):
        assert not D._ADDR_RE.search(line), line
    cache = _cache(_msg("2026-12-11T15:00:00Z", "PO 3209214C delivery 0800AM/14th"))
    body = "US Foods now wants PO 3209214C on 12/16, it is a 2 hour drive -- can you take it?"
    assert D.lineage_already_said(body, TRACK, cache, NOW) == []
    # a line that names the PO or a clock time is never skipped as an address
    body = "PO 3209214C on 12/16 at 9:00 AM, 500 Main St dock. Can you confirm?"
    assert D.lineage_already_said(body, TRACK, cache, NOW) == []
