from types import SimpleNamespace

import pytest

from samba_agent.agents.buyer import BuyerAgent


@pytest.mark.parametrize(("site", "wanted", "selected", "matched"), [
    ("buyer.cm29", "블랙/001 M", "Black-M", True),
    ("buyer.cm29", "블랙/001 M", "Black-L", False),
    ("buyer.cm29", "블랙/001 M", "White-M", False),
    ("buyer.cm29", "블랙/001 M", "블랙/002 M", False),
    ("buyer.cm29", "블랙/001 M", "블랙 095 M", False),
    ("buyer.cm29", "블랙 095", "블랙 100", False),
    ("buyer.musinsa", "블랙/001 M", "Black-M", False),
])
def test_selected_option_preserves_size_and_color(site, wanted, selected, matched):
    buyer = BuyerAgent.__new__(BuyerAgent)
    buyer.spec = SimpleNamespace(name=site)
    buyer.evidence = []
    assert buyer._selected_matches(selected, wanted) is matched
