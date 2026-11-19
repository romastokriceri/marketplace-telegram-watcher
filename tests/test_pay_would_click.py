"""would_click (dry-run Mac) = Pay не натискався: не pay_unverified, повтор можливий."""
import purchase_intents
import vinted_checkout_codes as codes


def test_would_click_is_not_charged_and_retryable():
    info = codes.describe_pay("would_click")
    assert info.status == purchase_intents.STATUS_CONFIRMED
    assert info.release is True
    assert info.show_cancel is True


def test_unknown_code_still_not_retried():
    info = codes.describe_pay("something_new")
    assert info.release is False
    assert info.status == "pay_unverified"
