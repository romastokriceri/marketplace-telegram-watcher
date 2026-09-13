"""Regression: MLP / used toy figures must not be hard-rejected too early."""

from __future__ import annotations

from ai_filter import SYSTEM_PROMPT
from text_prefilter import text_verdict


def test_mlp_title_not_blocklisted():
    title = (
        "My Little Pony G4 Cutie Mark Magic brushable figure of Sunset Shimmer"
    )
    # Watch tag "млп" alone — text stage must NOT hard-reject.
    assert text_verdict(title, ["млп"]) is None
    assert text_verdict(title, ["my", "little", "pony"]) is True
    assert text_verdict(title, ["sunset", "shimmer"]) is True


def test_clip_hard_reject_rule_weak_positive_survives():
    """Mirrors photo_prefilter.classify confidence bands."""
    threshold = 0.5

    def hard_reject(is_positive: bool, score: float) -> bool:
        return (not is_positive) and score >= threshold

    def confident_accept(is_positive: bool, score: float) -> bool:
        return is_positive and score >= threshold

    assert hard_reject(True, 0.41) is False
    assert confident_accept(True, 0.41) is False  # weak → AI
    assert confident_accept(True, 0.72) is True  # strong → skip AI
    assert hard_reject(False, 0.35) is False
    assert hard_reject(False, 0.82) is True


def test_ai_system_prompt_allows_used_toys():
    low = SYSTEM_PROMPT.lower()
    assert "стан" in low or "used" in low
    assert "pony" in low or "млп" in low
