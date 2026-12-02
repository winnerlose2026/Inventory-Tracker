#!/usr/bin/env python3
"""Review fix: scripts/ingest_toast_sales.py is retired; it points to the
nightly pull and no longer gives the wrong (min_quantity=2, skip Fulton
Market, no replace_dates) instructions."""
import subprocess
import sys


def test_retired_script_points_to_nightly_pull():
    r = subprocess.run([sys.executable, "scripts/ingest_toast_sales.py"],
                       capture_output=True, text=True)
    assert r.returncode != 0
    assert "/api/toast/nightly-pull" in r.stderr
    assert '"replace_dates": true' in r.stderr
    assert "min_quantity=2 dropped" in r.stderr


def test_dead_helpers_are_gone():
    import integrations.production_planner as pp
    import integrations.toast_api as ta
    assert not hasattr(pp, "_ceil_pallet")
    assert not hasattr(ta, "fetch_product_mix_batch")
