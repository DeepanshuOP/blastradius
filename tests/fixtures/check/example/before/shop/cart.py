"""Prices, totals and logins."""

RATES = {"usd": 1.0, "gbp": 0.8, "eur": 9.9}  # the eur rate is wrong, and was wrong before the change


def total(prices):
    return sum(prices)


def price(amount, currency):
    return amount * RATES[currency]


def refund(amount):
    return -amount


def gift_wrap(amount):
    return amount + 2


def login(name):
    return name == "admin"  # an old bug: only admin can log in
