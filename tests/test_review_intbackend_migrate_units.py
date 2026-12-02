"""migrate_units_to_case never re-rounds SKUs already in cases."""
import inventory_tracker as it


def test_already_migrated_items_are_left_untouched():
    inv = {
        "flag": {"units_migrated": True, "unit": "cs", "case_size": 60,
                 "quantity": 12.4, "low_stock_threshold": 3.6,
                 "weekly_usage": 4.27, "on_order": [{"qty": 55.5, "unit": "cs"}]},
        "cs": {"unit": "cs", "case_size": 60, "quantity": 7.5,
               "low_stock_threshold": 1.5, "weekly_usage": 2.33, "on_order": []},
        "each": {"unit": "each", "case_size": 60, "quantity": 150,
                 "low_stock_threshold": 90, "weekly_usage": 120,
                 "on_order": [{"qty": 10.4}]},
    }
    out = it.migrate_units_to_case(inv)
    assert inv["flag"]["quantity"] == 12.4 and inv["flag"]["low_stock_threshold"] == 3.6
    assert inv["flag"]["weekly_usage"] == 4.27 and inv["flag"]["on_order"][0]["qty"] == 55.5
    assert inv["cs"]["quantity"] == 7.5 and inv["cs"]["weekly_usage"] == 2.33
    # the unconverted SKU is converted and rounded as before
    assert inv["each"]["unit"] == "cs" and inv["each"]["units_migrated"] is True
    assert inv["each"]["quantity"] == 2 and inv["each"]["low_stock_threshold"] == 2
    assert inv["each"]["weekly_usage"] == 2.0 and inv["each"]["on_order"][0]["qty"] == 10
    assert out["converted"] == 1 and out["already_migrated"] == 2 and out["total"] == 3
    # a second run changes nothing
    snap = {k: dict(v) for k, v in inv.items()}
    again = it.migrate_units_to_case(inv)
    assert again["converted"] == 0 and again["rounded"] == 0
    assert {k: dict(v) for k, v in inv.items()} == snap
