"""docs/server_flow.md не відстає від таблиць у коді."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import vinted_accounts_db as va  # noqa: E402
import vinted_checkout_codes as cc  # noqa: E402
import vinted_login_flow as flow  # noqa: E402

DOC = ROOT / "docs" / "server_flow.md"


@pytest.fixture(scope="module")
def doc() -> str:
    if not DOC.exists():
        pytest.skip("docs/server_flow.md відсутній")
    return DOC.read_text(encoding="utf-8")


def test_every_status_is_documented(doc):
    for status in va.STATUSES:
        assert f"`{status}`" in doc, status


@pytest.mark.parametrize("code", sorted(
    set(va.CODE_TO_STATUS) | set(flow.CODE_INFO) | set(cc.PREPARE_MESSAGES) | set(cc.PAY_TABLE)))
def test_every_code_is_documented(doc, code):
    assert f"`{code}`" in doc, code


def test_every_env_var_the_code_reads_is_documented(doc):
    for var in ("MAC_CHECKOUT_URL", "MAC_AGENT_SECRET", "VINTED_PAY_ON_CONFIRM", "CHECKOUT_MODE",
                "ACCOUNTS_ENCRYPTION_KEY", "MAC_AGENT_ALLOW_REMOTE"):
        assert var in doc, var
