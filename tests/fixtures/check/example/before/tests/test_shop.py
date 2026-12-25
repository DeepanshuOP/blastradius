import tempfile
from pathlib import Path

import pytest

from shop import cart


def test_checkout_total():
    assert cart.total([10, 20]) == 30


def test_old_login():
    assert cart.login("maria")


def test_clock():
    """Passes every second time it runs, wherever it runs: an unreliable test with a repeatable pattern."""
    counter = Path(tempfile.gettempdir()) / "shop-clock-count"
    count = int(counter.read_text()) + 1 if counter.exists() else 1
    counter.write_text(str(count))
    assert count % 2 == 0


def test_refund():
    assert cart.refund(5) == -5


def test_gift_wrap():
    assert cart.gift_wrap(10) == 12


@pytest.mark.parametrize("currency, expected", [("usd", 10), ("gbp", 8), ("eur", 9)], ids=["usd", "gbp", "eur"])
def test_price(currency, expected):
    assert cart.price(10, currency) == expected


def test_shop_name_comes_from_the_env_file():
    assert "SHOP_NAME=Corner Shop" in Path(".env").read_text()


def test_empty_cart():
    assert cart.total([]) == 0
