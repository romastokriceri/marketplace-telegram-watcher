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
