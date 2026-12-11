"""Inventory tab rows follow the locked variety order (JD 2026-12-09),
not the alphabet, inside every warehouse."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from blueprints.inventory import VARIETY_DISPLAY_ORDER, _variety_display_key

WH = "[CB - Punta Gorda]"


def _items(varieties):
    return [{"name": f"{v} Bagel 4oz {WH}"} for v in varieties]


def test_locked_order_beats_alphabetical():
    shuffled = sorted(VARIETY_DISPLAY_ORDER) + ["Pumpernickel"]
    got = [i["name"].split(" Bagel")[0]
           for i in sorted(_items(shuffled), key=_variety_display_key)]
    assert got == list(VARIETY_DISPLAY_ORDER) + ["Pumpernickel"]
    assert got[:3] == ["Plain", "Everything", "Cinnamon Raisin"]


def test_everything_and_whole_wheat_everything_do_not_collide():
    a = _variety_display_key({"name": f"Everything Bagel 4oz {WH}"})
    b = _variety_display_key({"name": f"Whole Wheat Everything Bagel 4oz {WH}"})
    assert a < b and a[0] == 1


def test_unlisted_varieties_sort_last_alphabetically():
    keys = sorted([_variety_display_key({"name": n}) for n in
                   ("Zaatar Bagel", "Pumpernickel Bagel", "Plain Bagel")])
    assert [k[1].split(" bagel")[0] for k in keys] == ["plain", "pumpernickel", "zaatar"]
