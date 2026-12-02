"""/api/sync (sync_all) used to raw-overwrite on-hand, bypassing every count
guard. Its quantities now go through _apply_events as dated on_hand events."""
import inventory_tracker as it
import sync_inventory as sync
from integrations.base import DistributorClient, SyncItem

from ingest_fakes import sku

KEY, REC = sku("Plain", "Manassas", "Manassas, VA", qty=50.0)


class Feed(DistributorClient):
    name = "US Foods"

    def __init__(self, qty, price=None):
        self.qty, self.price = qty, price

    def fetch_inventory(self):
        return [SyncItem(quantity=self.qty, distributor="US Foods", variety="Plain",
                         warehouse="Manassas, VA", unit="cs", price=self.price)]


def test_base_client_defaults_to_no_live_credentials():
    assert DistributorClient()._has_live_credentials() is False


def test_feed_count_is_dated_and_logged():
    it.save_inventory({KEY: dict(REC)})
    it.save_usage([])
    [rep] = sync.sync_all([Feed(42.0, price=31.0)])
    item = it.load_inventory()[KEY]
    assert item["quantity"] == 42.0
    assert item["last_count_at"]          # was never stamped before
    assert item["price"] == 31.0
    assert rep["source"] == "csv" and rep["updated"] >= 1
    assert "_events" not in rep


def test_feed_mfg_code_quantity_is_refused():
    it.save_inventory({KEY: dict(REC)})
    it.save_usage([])
    [rep] = sync.sync_all([Feed(1184.0)])
    assert it.load_inventory()[KEY]["quantity"] == 50.0
    assert rep.get("rejected")


def test_dry_run_changes_nothing():
    it.save_inventory({KEY: dict(REC)})
    it.save_usage([])
    sync.sync_all([Feed(42.0, price=31.0)], dry_run=True)
    item = it.load_inventory()[KEY]
    assert item["quantity"] == 50.0 and item["price"] == 0.0
