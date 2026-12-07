"""JD 12/7: US Foods and Cheney POs wait 24 weekday hours after a Lineage
answer before the next automatic follow-up, not 48.

Miss that prompted it: Belinda's Thu 12/3 9:59 AM ET reply "PO 014511791574
pickup 1400PM/3rd, still working on delivery appt" (Cheney Riviera Beach, the
priority DC) held every chase for 48 weekday hours; the Monday 9:50 AM cron
missed the end of the hold by 9 minutes, so the load went 4 days unchased."""
from datetime import datetime, timezone

from integrations import po_delivery as D

UTC = timezone.utc
PO = "014511791574"
REPLY = {"message_id": "<m1@lineage>", "from": "bmorris@onelineage.com",
         "sent": "2026-12-03T14:59:35Z",
         "text": f"- PO {PO}  pickup 1400PM/3rd, still working on delivery appt"}
REC = {"po_number": PO, "requested_at": "2026-11-27T16:14:52Z"}


def test_priority_distributor_names():
    assert D.is_priority_distributor("Cheney Brothers")
    assert D.is_priority_distributor("US Foods")
    assert not D.is_priority_distributor("Chefs Warehouse")
    assert not D.is_priority_distributor("")


def test_answer_hold_is_one_business_day_for_priority():
    # Fri 12/4 4:00 PM ET: ~25 weekday hours after the reply
    now = datetime(2026, 12, 4, 21, 0, tzinfo=UTC)
    assert D.told_to_wait(REC, "schedule", [REPLY], [PO], now, priority=True) is None
    held = D.told_to_wait(REC, "schedule", [REPLY], [PO], now)
    assert held and "2 business days" in held
    # inside the first business day, priority still holds (1 business day)
    early = datetime(2026, 12, 3, 20, 0, tzinfo=UTC)
    held = D.told_to_wait(REC, "schedule", [REPLY], [PO], early, priority=True)
    assert held and "1 business day" in held


def test_answered_since_chase_shortens_for_priority(monkeypatch):
    rec = dict(REC)
    monkeypatch.setattr(D, "_last_chase",
                        lambda r: datetime(2026, 12, 3, 14, 51, tzinfo=UTC))
    now = datetime(2026, 12, 4, 21, 0, tzinfo=UTC)
    assert D.answered_since_chase(rec, [REPLY], [PO], now, priority=True) is None
    assert D.answered_since_chase(rec, [REPLY], [PO], now) is not None
