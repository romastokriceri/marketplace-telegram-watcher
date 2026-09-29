"""Text prefilter regressions from false_pass / false_reject packs."""

from text_prefilter import text_verdict


def test_false_reject_baby_mlp_must_not_hard_block():
    assert (
        text_verdict(
            "My little Pony Rare Baby Buttons Knöpfchen Unicorn",
            ["my", "little", "pony"],
        )
        is True
    )
    assert (
        text_verdict(
            "Figurine my Little Pony baby newborn 2008",
            ["my", "little", "pony"],
        )
        is True
    )


def test_false_reject_postcard_and_lps_card_accessory():
    # "Postcard" must not match substring "card"
    assert (
        text_verdict(
            "Littlest Pet Shop Zebra 903 Postcard Pets 2008 LPS Authentic",
            ["littlest", "pet", "shop"],
        )
        is True
    )
    # LPS with accessory card — toy context → do not hard-reject on \bcard\b
    assert (
        text_verdict(
            "Littlest Pet Shop G7 #483 penguin w/ pink case and card",
            ["littlest", "pet", "shop"],
        )
        is True
    )


def test_false_pass_mlp_tshirt_hard_reject():
    assert (
        text_verdict("Süßes T-shirt my little pony", ["my", "little", "pony"])
        is False
    )
    assert (
        text_verdict(
            "My Little Pony Plush Shoulder Bag Fluttershy Soft Cartoon Cute Bag",
            ["my", "little", "pony"],
        )
        is False
    )


def test_real_trading_card_still_blocked():
    assert text_verdict("Pokemon trading card Pikachu", ["pikachu"]) is False


def test_books_hard_reject():
    assert text_verdict("My Little Pony story book", ["my", "little", "pony"]) is False
    assert text_verdict("MLP Kinderbuch mit Stickern", ["mlp"]) is False
    assert text_verdict("Guidebook Monster High", ["monster", "high"]) is False


def test_junk_classic_kids_dolls_hard_reject():
    assert text_verdict("Antique porcelain doll 1900", ["doll"]) is False
    assert text_verdict("Alte Porzellanpuppe Sammlung", ["puppe"]) is False
    assert text_verdict("Baby Born Kinderspuppe", ["puppe"]) is False
    assert (
        text_verdict("Vintage Doll House Miniature Lot", ["doll"]) is False
    )


def test_fashion_collectible_doll_still_ok():
    # Не різати цільові лінійки лише через слово doll.
    assert (
        text_verdict(
            "Monster High Draculaura doll fashion pack",
            ["monster", "high"],
        )
        is True
    )
    assert text_verdict("Bratz Yasmin doll", ["bratz"]) is True


def test_zero_overlap_multi_keywords_rejects_without_ai():
    # Не спір і без toy-context: пошук "casio watch", назва про посуд — без AI.
    assert text_verdict("Vintage ceramic bowl blue", ["casio", "watch"]) is False
    # Toy-context + нульовий overlap → None (AI), не silent reject
    assert text_verdict("My Little Pony figure", ["casio", "watch"]) is None


def test_partial_overlap_is_contested():
    # Спір → None → CLIP/AI.
    assert (
        text_verdict("Monster High backpack", ["monster", "high", "draculaura"])
        is None
    )


def test_short_tag_without_overlap_stays_contested():
    # "млп" vs англ. назва — не ріжемо на text, даємо CLIP/AI.
    assert text_verdict("My Little Pony figure", ["млп"]) is None
