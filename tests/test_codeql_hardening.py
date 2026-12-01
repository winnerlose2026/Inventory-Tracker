"""Pin the CodeQL-driven hardening: backup path containment, the Cheney
sender check, and the bytes-only workbook parser."""
import io
from pathlib import Path

import pytest


def test_backup_name_must_stay_a_direct_child(tmp_path):
    from integrations.backups import _contained
    assert _contained(tmp_path, "a.tar.gz") == tmp_path / "a.tar.gz"
    for bad in ("../x", "a/b", "/etc/passwd", ""):
        with pytest.raises(ValueError):
            _contained(tmp_path, bad)


def test_cheney_stock_images_rejects_a_non_email_sender(monkeypatch):
    monkeypatch.setenv("INVENTORY_API_TOKEN", "tok")
    from app import app
    c = app.test_client()
    h = {"X-Inventory-Token": "tok"}
    for bad in ("not-an-email", "a@b", "x y@z.com", "a@b.com'OR'1"):
        r = c.get("/api/email/cheney-stock-images", headers=h,
                  query_string={"sender": bad})
        assert r.status_code == 400, bad
        assert r.get_json()["ok"] is False


def test_workbook_parser_refuses_paths(tmp_path):
    from integrations.bakery_workbook import parse_workbook_detailed
    for src in ("x.xlsx", Path("x.xlsx"), 42):
        with pytest.raises(TypeError):
            parse_workbook_detailed(src)
    with pytest.raises(TypeError):
        parse_workbook_detailed(str(tmp_path / "nope.xlsx"))


def test_pwv_is_stable_and_follows_the_password(monkeypatch):
    from core.auth import password_version
    monkeypatch.setenv("INVENTORY_PASSWORD", "one")
    a = password_version()
    assert a == password_version() and len(a) == 12
    monkeypatch.setenv("INVENTORY_PASSWORD", "two")
    assert password_version() != a
