"""sync_inventory.py was truncated on main (ended mid-identifier "report"),
so `--with-email` NameError'd and `python sync_inventory.py` did nothing."""
from pathlib import Path

import sync_inventory as sync

SRC = Path(sync.__file__).read_text(encoding="utf-8")


def test_file_ends_cleanly_with_main_guard():
    assert SRC.endswith("\n")
    assert 'if __name__ == "__main__":\n    main()\n' in SRC[-200:]
    assert callable(sync._print_report)


def _email_report():
    return {"distributor": "Email Inbox", "source": "graph", "status": "ok",
            "fetched": 2, "updated": 1, "unchanged": 1, "unmatched": [],
            "error": None,
            "changes": [
                {"name": "Plain", "old_quantity": 1.0, "new_quantity": 3.0,
                 "delta": 2.0, "event_type": "restock"},
                {"po_number": "CW1", "event_type": "cw_po_new"},
            ]}


def test_main_with_email_runs_scan_and_prints(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(sync, "sync_all",
                        lambda clients, dry_run=False: calls.append("sync") or [])
    monkeypatch.setattr(sync, "scan_email",
                        lambda dry_run=False: calls.append(("email", dry_run))
                        or _email_report())
    monkeypatch.setattr(sync.sys, "argv",
                        ["sync_inventory.py", "--with-email", "--dry-run"])
    sync.main()
    assert calls == ["sync", ("email", True)]
    out = capsys.readouterr().out
    assert "Email Inbox" in out and "CW1" in out and "Plain" in out
