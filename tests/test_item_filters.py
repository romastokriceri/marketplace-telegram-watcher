"""Три незалежні фільтри (час / рейтинг) + парсинг «Ajouté il y a N minutes»."""

from __future__ import annotations

import time

import pytest

import item_filters
from base import Item
from vinted_parser import VintedParser, parse_relative_listed_age


def _item(**kw) -> Item:
    base = dict(
        platform="vinted",
        item_id="1",
        title="t",
        price=1.0,
        currency="EUR",
        url="https://www.vinted.fr/items/1",
        image_url="",
    )
    base.update(kw)
    return Item(**base)


@pytest.mark.parametrize(
    "text,seconds",
    [
        ("Ajouté il y a 24 minutes", 1440),
        ("Il y a 2 heures", 7200),
        ("il y a un jour", 86400),
        ("il y a 3 semaines", 3 * 7 * 86400),
        ("il y a 30 secondes", 30),
        ("Added 24 minutes ago", 1440),
        ("an hour ago", 3600),
        ("vor einer Stunde", 3600),
        ("2h ago", 7200),
    ],
)
def test_relative_age_parsing(text, seconds):
    now = 1_000_000.0
    assert round(now - parse_relative_listed_age(text, now=now)) == seconds


def test_just_now_and_garbage():
    now = 1_000_000.0
    assert parse_relative_listed_age("il y a quelques secondes", now=now) == now
    assert parse_relative_listed_age("ceci est autre chose", now=now) is None


@pytest.mark.parametrize(
    "html",
    [
        "<dl><dt>Marque</dt><dd>Kayou</dd><dt>Ajouté</dt><dd>Il y a 24 minutes</dd></dl>",
        "<div><span>Ajouté il y a 24 minutes</span></div>",
        "<div><span>Added</span><span>24 minutes ago</span></div>",
    ],
)
def test_item_page_age_label_fr_uk(html):
    patch = VintedParser._enrichment_from_item_html(html)
    assert abs((time.time() - patch["created_at_ts"]) - 1440) < 5


def test_time_filter_independent(monkeypatch):
    monkeypatch.delenv("FILTER_TIME_ENABLED", raising=False)
    now = time.time()
    old = _item(published_at_ts=now - 1440)
    v = item_filters.check_time(old, max_age_s=300, now_ts=now, require_ts=True)
    assert v.skip and v.reason == "age"
    no_ts = _item()
    assert item_filters.check_time(no_ts, max_age_s=300, now_ts=now, require_ts=True).skip
    assert not item_filters.check_time(no_ts, max_age_s=300, now_ts=now, require_ts=False).skip

    monkeypatch.setenv("FILTER_TIME_ENABLED", "0")
    assert not item_filters.check_time(old, max_age_s=300, now_ts=now, require_ts=True).skip


def test_rating_filter_independent(monkeypatch):
    monkeypatch.setenv("SELLER_MIN_ACCOUNT_AGE_ENABLED", "0")
    monkeypatch.setenv("VINTED_SKIP_ZERO_FEEDBACK", "1")
    monkeypatch.setenv("VINTED_SELLER_RATING_FILTER_ENABLED", "1")
    monkeypatch.setenv("VINTED_MIN_SELLER_RATING", "4")
    monkeypatch.delenv("FILTER_RATING_ENABLED", raising=False)

    zero = _item(seller_meta={"feedback_count": 0})
    low = _item(seller_meta={"feedback_count": 5, "feedback_reputation": 3.5})
    ok = _item(seller_meta={"feedback_count": 5, "feedback_reputation": 4.8})
    assert item_filters.check_rating(zero).reason == "feedback"
    assert item_filters.check_rating(low).reason == "rating"
    assert not item_filters.check_rating(ok).skip
    assert not item_filters.check_rating(_item()).skip  # невідомо = пропускаємо

    monkeypatch.setenv("FILTER_RATING_ENABLED", "0")
    assert not item_filters.check_rating(zero).skip
    assert not item_filters.check_rating(low).skip


def test_time_and_rating_do_not_affect_each_other(monkeypatch):
    monkeypatch.setenv("SELLER_MIN_ACCOUNT_AGE_ENABLED", "0")
    now = time.time()
    bad_rating_fresh = _item(
        published_at_ts=now - 10, seller_meta={"feedback_count": 0}
    )
    monkeypatch.setenv("FILTER_RATING_ENABLED", "0")
    monkeypatch.setenv("FILTER_TIME_ENABLED", "1")
    assert not item_filters.check_time(
        bad_rating_fresh, max_age_s=300, now_ts=now, require_ts=True
    ).skip
    assert not item_filters.check_rating(bad_rating_fresh).skip


def test_rating_scale_fraction_is_converted_to_stars(monkeypatch):
    import seller_filters

    monkeypatch.setenv("SELLER_MIN_ACCOUNT_AGE_ENABLED", "0")
    monkeypatch.setenv("VINTED_SELLER_RATING_FILTER_ENABLED", "1")
    monkeypatch.setenv("VINTED_MIN_SELLER_RATING", "4")
    monkeypatch.delenv("FILTER_RATING_ENABLED", raising=False)

    # частка 0..1 була б відсіяна як «0.98 < 4»
    assert seller_filters.parse_seller_rating({"feedback_reputation": 0.98}) == pytest.approx(4.9)
    assert not item_filters.check_rating(
        _item(seller_meta={"feedback_count": 10, "feedback_reputation": 0.98})
    ).skip
    assert item_filters.check_rating(
        _item(seller_meta={"feedback_count": 10, "feedback_reputation": 0.6})
    ).skip  # 3.0 зірки
    # зірки 0..5 не змінюються
    assert seller_filters.parse_seller_rating({"rating": 4.5}) == 4.5
    assert seller_filters.parse_seller_rating({"rating": "4,8/5"}) == pytest.approx(4.8)


def test_describe_seller():
    import seller_filters

    assert seller_filters.describe_seller(None) == "rating=? feedback=? account_days=?"
    text = seller_filters.describe_seller({"rating": 4.5, "feedback_count": 12})
    assert "rating=4.50" in text and "feedback=12" in text
