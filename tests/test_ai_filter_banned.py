from ai_filter import _banned_category


def test_bans_plush_and_book():
    assert _banned_category("MLP Plushie Soft Toy") == "плюш"
    assert _banned_category("My Little Pony Junior Novel Paperback") == "книги_медіа"


def test_bans_poster_and_trading_card():
    assert _banned_category("Monster High Wall Poster A3") == "мерч_друк"
    assert _banned_category("Bratz Trading Card Lot") == "мерч_друк"


def test_allows_doll_with_clothes_word():
    # свідомо НЕ банимо "clothes"/"shoes" — комплект ляльки
    assert _banned_category("Monster High Doll Original Clothes Shoes") is None


def test_allows_bare_card_and_sd():
    assert _banned_category("Nintendo Switch with SD card") is None
    assert _banned_category("Bratz doll with accessories") is None
