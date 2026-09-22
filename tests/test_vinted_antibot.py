"""Hard Datadome challenge vs normal SSR with Datadome JS."""

from vinted_antibot import html_looks_like_hard_challenge


def test_normal_vinted_ssr_with_datadome_js_not_challenge():
    html = """
    <html><head><script src="https://js.datadome.co/tags.js"></script></head>
    <body>
      <div data-testid="auth-select-type--login-email">Log in with email</div>
      <input name="email" type="email" />
      <script>window.ddjskey="abc"; /* captcha vendor loaded */</script>
    </body></html>
    """
    assert html_looks_like_hard_challenge(html) is False


def test_bare_datadome_word_alone_not_challenge():
    html = "<html><body>" + ("x" * 20_000) + " datadome cookie set </body></html>"
    assert html_looks_like_hard_challenge(html) is False


def test_captcha_delivery_is_hard_challenge():
    html = """
    <html><body>
      <iframe src="https://geo.captcha-delivery.com/captcha/"></iframe>
      Please verify you are a human
    </body></html>
    """
    assert html_looks_like_hard_challenge(html) is True


def test_short_datadome_captcha_interstitial():
    html = "<html><body>datadome captcha loading...</body></html>"
    assert html_looks_like_hard_challenge(html) is True


def test_cf_just_a_moment():
    html = "<html><title>Just a moment...</title><body>cf-challenge</body></html>"
    assert html_looks_like_hard_challenge(html) is True
