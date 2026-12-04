"""24B-Notfall-Lane darf nicht als MODEL/FALLBACK greifen."""
from __future__ import annotations

import harvester as H


def test_forbidden_24b_detection():
    assert H._is_forbidden_24b("mistral-small-3.2-24b:schleppi")
    assert H._is_forbidden_24b("mistral-small-3.2-24b")
    assert not H._is_forbidden_24b("mistral-small-4-119b:schleppi")
    assert not H._is_forbidden_24b("mistral-large-4:cloud")


def test_sanitize_fallback_drops_24b():
    assert H._sanitize_fallback("mistral-small-3.2-24b:schleppi") == ""
    assert H._sanitize_fallback("mistral-small-4-119b:schleppi") == (
        "mistral-small-4-119b:schleppi"
    )
    assert H._sanitize_fallback("") == ""
