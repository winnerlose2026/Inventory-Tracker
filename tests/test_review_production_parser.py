#!/usr/bin/env python3
"""Review fix: the single-token fuzzy fallback no longer throws away a
meaningful short qualifier ("WHT", "EGG", "W/W") and lands on Everything."""
import sys
sys.path.insert(0, ".")

import pytest

from integrations.production_pdf_parser import _normalize_variety


@pytest.mark.parametrize("raw", [
    "WHL WHT EVERYTHING", "W/W EVERYTHING", "W.W. EVERYTHING",
    "PARB-W/W EVERYTHING", "WHL WHEAT EVERYTHING", "WHOLE WHT EVERYTHING",
])
def test_whole_wheat_everything_spellings(raw):
    assert _normalize_variety(raw) == ("Whole Wheat Everything", True)


@pytest.mark.parametrize("raw", [
    "WHT EVERYTHING", "PARB-WHT EVERYTHING", "EGG EVERYTHING",
])
def test_ambiguous_qualifier_is_not_plain_everything(raw):
    assert _normalize_variety(raw) == ("In-House Inventory", False)


@pytest.mark.parametrize("raw", [
    "PAARB-EVERYTHING", "PARB EVRYTHING", "EVERYTHING 4OZ",
])
def test_filler_only_still_falls_back(raw):
    assert _normalize_variety(raw) == ("Everything", True)
