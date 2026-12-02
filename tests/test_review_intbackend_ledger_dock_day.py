"""Root cause of the "flaky" test_future_ship_date_is_pending_past_is_in_transit:
it was a server-clock bug, not test pollution. build_po_ledger compared a
stored ship / arrival DATE ("2026-12-02T00:00:00") with the server's naive
local clock. On a UTC server (Render; any shell without TZ set) from 7 pm
Eastern the server is already on the next day, so a PO shipping "tomorrow"
at the dock showed in_transit. The test failed every run in that window and
passed every run outside it. Dates are now reached at the DOCK's midnight."""
import time
from datetime import datetime

import pytest

from blueprints.pos import _date_le


@pytest.fixture
def utc_server():
    # Restore TZ by hand: never monkeypatch.undo() (it would also undo
    # conftest's data-dir isolation before its teardown runs).
    import os
    saved = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    time.tzset()
    yield
    if saved is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = saved
    time.tzset()


# 2026-12-01 21:00 Eastern == 2026-12-02 02:00 UTC (server clock, naive)
NOW = datetime(2026, 12, 2, 2, 0)


def test_tomorrow_at_the_dock_is_not_reached_at_9pm_eastern(utc_server):
    assert _date_le("2026-12-02T00:00:00", NOW, "Manassas, VA") is False
    assert _date_le("2026-12-02", NOW, "Manassas, VA") is False
    assert _date_le("2026-12-01T00:00:00", NOW, "Manassas, VA") is True
    assert _date_le("2026-11-30T00:00:00", NOW, "Manassas, VA") is True


def test_west_coast_dock_day(utc_server):
    # 2026-12-02 07:00 UTC is still Dec 1 (11 pm) in La Mirada
    now = datetime(2026, 12, 2, 7, 0)
    assert _date_le("2026-12-02T00:00:00", now, "La Mirada, CA") is False
    assert _date_le("2026-12-02T00:00:00", now, "Manassas, VA") is True


def test_timed_stamps_stay_instants(utc_server):
    assert _date_le("2026-12-02T01:30:00", NOW, "Manassas, VA") is True
    assert _date_le("2026-12-02T01:30:00Z", NOW, "Manassas, VA") is True
    assert _date_le("2026-12-01T22:00:00-05:00", NOW, "Manassas, VA") is False
    assert _date_le("", NOW, "Manassas, VA") is False
    assert _date_le("garbage", NOW, "Manassas, VA") is False


def test_unknown_warehouse_keeps_the_old_comparison(utc_server):
    assert _date_le("2026-12-02T00:00:00", NOW, "") is True
