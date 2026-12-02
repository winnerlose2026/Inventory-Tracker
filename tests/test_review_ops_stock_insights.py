"""A valid usage window is kept when the next window's rise cannot be
explained even by merging the two."""
from integrations.stock_insights import count_checks
from test_stock_insights import _audit_counts, _item


def test_valid_window_survives_a_failed_merge():
    name = "Plain Bagel 4oz [USF - La Mirada]"
    key = name.lower()
    inv = {key: _item(last_count_qty=180.0, quantity=180.0)}
    audit = _audit_counts(name, [(32, 128, 128), (25, 100, 100),   # 28 used
                                 (18, 200, 200),                   # +100 rise
                                 (11, 190, 190), (4, 180, 180)])   # 10, 10
    c = count_checks(inv, [], audit)["items"][key]
    assert c["rise_windows"] == 1
    assert c["usage_4w_windows"] == 3          # was 2: the 28-cs week vanished
    assert abs(c["usage_4w"] - 16.0) < 0.5     # (28 + 10 + 10) / 21 d * 7
