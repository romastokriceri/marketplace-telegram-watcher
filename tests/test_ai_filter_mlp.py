"""Regression: MLP / used toy figures must not be hard-rejected too early."""

from __future__ import annotations

from ai_filter import SYSTEM_PROMPT, _banned_category, _clearly_allowed_collectible
from text_prefilter import text_verdict


def test_mlp_title_not_blocklisted():
    title = (
        "My Little Pony G4 Cutie Mark Magic brushable figure of Sunset Shimmer"
    )
    # Watch tag "млп" alone — text stage must NOT hard-reject.
    assert text_verdict(title, ["млп"]) is None
    assert text_verdict(title, ["my", "little", "pony"]) is True
    assert text_verdict(title, ["sunset", "shimmer"]) is True


def test_false_reject_examples_are_allow_listed():
    """Реальні хибні AI FILTER: NOT PASSED від власника (2026-09-29)."""
    cases = [
        ("Ml sunset shimmer cutie mark magic", ["my", "little", "pony"]),
        (
            "Lots de pet shop non officiel, Marque: Littlest Pet Shop, État: Neuf sans étiquette",
            ["littlest", "pet", "shop"],
        ),
        (
            "Monster High Freaky Fusion Hybrids Avea Trotter 12in Doll Removable Clothes",
            ["monster", "high"],
        ),
        (
            "Monster High Freaky Fusion Jackson Jekyll 11in Doll Removable Clothes + Accs",
            ["monster", "high"],
        ),
    ]
    for title, keywords in cases:
        assert _banned_category(title) is None, title
        assert _clearly_allowed_collectible(title) is True, title
        # text_prefilter не має різати через clothes/kinder до AI
        assert text_verdict(title, keywords) is not False, title


def test_merch_false_pass_blocked():
    """Шапка LPS / гаманець MH — не фігурки (2026-09-29 false pass)."""
    bonnet = (
        "Bonnet Little Petshop neuf, Marque: Littlest Pet Shop, "
        "État: Neuf avec étiquette, Taille: Universel"
    )
    wallet = (
        "Portafoglio della moster high, Marque: Monster High, État: Très bon état"
    )
    assert _clearly_allowed_collectible(bonnet) is False
    assert _clearly_allowed_collectible(wallet) is False
    assert _banned_category(bonnet) == "шапки"
    assert _banned_category(wallet) == "сумки"
    assert text_verdict(bonnet, ["littlest", "pet", "shop"]) is False
    assert text_verdict(wallet, ["monster", "high"]) is False


def test_human_clothes_still_banned():
    assert _banned_category("Kids jeans size 128 blue denim") == "одяг"
    assert _clearly_allowed_collectible("Random plastic toy lot") is False
    # MLP + jeans: doll_context → keyword-бан одягу не ріже (йде на AI/фото)
    assert _banned_category("My Little Pony kids jeans size 128") is None
    # Без toy-context "clothes"/"kids" лишаються hard-reject на text
    assert text_verdict("Nice clothes size M", ["clothes"]) is False
    assert text_verdict("Kids scooter blue", ["scooter"]) is False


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
    assert "non officiel" in low or "unofficial" in low
    assert "removable clothes" in low
