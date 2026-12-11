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
                        lambda t, tr, c, now: real(t, tr, c, NOW))
    body = {"body": SENT_1236}
    assert E._lineage_repeat_check(body, ["bmorris@onelineage.com"])
    assert E._lineage_repeat_check(body, ["robin.bell@usfoods.com"]) == []
    assert E._lineage_repeat_check(dict(body, allow_repeat=True, repeat_reason="JD asked"),
                                   ["bmorris@onelineage.com"]) == []
    html = {"html": "<p>" + SENT_1236.replace("\n", "<br>") + "</p>"}
    assert E._lineage_repeat_check(html, ["bmorris@onelineage.com"])
