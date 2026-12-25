from shop import cart


def test_new_coupon():
    assert cart.coupon(200, 10) == 180
