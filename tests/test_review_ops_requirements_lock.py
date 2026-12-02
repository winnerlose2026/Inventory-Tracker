"""requirements.lock (what Render and CI install) satisfies the ranges in
requirements.txt, and pypdf stays on the line the PDF parsers were written
against."""
from pathlib import Path

import pytest

packaging = pytest.importorskip("packaging.requirements")
from packaging.requirements import Requirement  # noqa: E402
from packaging.utils import canonicalize_name  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def _lines(name):
    out = []
    for ln in (ROOT / name).read_text().splitlines():
        ln = ln.split("#", 1)[0].strip()
        if ln:
            out.append(ln)
    return out


def _lock():
    pins = {}
    for ln in _lines("requirements.lock"):
        name, _, ver = ln.partition("==")
        assert ver, f"requirements.lock line is not an exact pin: {ln}"
        pins[canonicalize_name(name)] = ver
    return pins


def test_lock_satisfies_requirements_txt():
    pins = _lock()
    for ln in _lines("requirements.txt"):
        req = Requirement(ln)
        name = canonicalize_name(req.name)
        assert name in pins, f"{req.name} is in requirements.txt but not locked"
        assert req.specifier.contains(pins[name], prereleases=True), (
            f"requirements.lock pins {req.name}=={pins[name]}, outside {req.specifier}")


def test_render_and_ci_install_the_lock():
    render = (ROOT / "render.yaml").read_text()
    assert "pip install -r requirements.txt" not in render
    assert render.count("buildCommand: pip install -r requirements.lock") >= 4
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "pip install -r requirements.lock" in ci


def test_pypdf_stays_below_4():
    """pypdf 4+ runs words together (checked 2026-12-01 with 7.2.0: "PLAIN
    BAGEL56 CS", "PickUpDate12/01") and moves label/value line breaks, which
    the Lineage / USF / Cheney PO regexes rely on. Raise only together with
    real-PDF parser fixtures that prove the new extraction."""
    from packaging.version import Version
    assert Version(_lock()["pypdf"]) < Version("4")
