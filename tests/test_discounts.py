from datetime import date

from fuelwise.discounts import Discount, best_fill_cost


def D(**kw):
    base = dict(id=1, name="d", scope="brand", brand="Liberty", station_id=None, cents_off=0, percent_off=0,
                fixed_off=0, min_spend=0, fuels="", min_litres=0, max_litres=None, valid_from=None,
                valid_until=None, weekdays="", uses_remaining=None, stackable=0)
    base.update(kw)
    return Discount.from_row(base)


ST = {"id": "qld:1", "brand": "Liberty"}


def test_brand_and_station_scope():
    assert D().eligible(ST, "DL", date(2026, 12, 17))
    assert not D(brand="Ampol").eligible(ST, "DL", date(2026, 12, 17))
    assert D(scope="station", station_id="qld:1").eligible({"id": "qld:1", "brand": "X"}, "DL", date(2026, 12, 17))
    assert D(scope="any").eligible({"id": "z", "brand": "Shell"}, "DL", date(2026, 12, 17))


def test_brand_normalisation():
    assert D(brand="7 Eleven").eligible({"id": "a", "brand": "7-Eleven"}, "U91", date(2026, 1, 1))


def test_validity_weekday_fuel_uses():
    d = date(2026, 12, 17)  # Thursday = 3
    assert not D(valid_until="2026-12-16").eligible(ST, "DL", d)
    assert not D(valid_from="2026-12-18").eligible(ST, "DL", d)
    assert D(weekdays="3").eligible(ST, "DL", d) and not D(weekdays="1").eligible(ST, "DL", d)
    assert not D(fuels="U91,E10").eligible(ST, "DL", d)
    assert not D(uses_remaining=0).eligible(ST, "DL", d)


def test_saving_caps():
    assert D(cents_off=4).saving(200, 50) == 2.0
    assert D(cents_off=4, max_litres=150).saving(200, 200) == 6.0
    assert D(cents_off=10, min_litres=30).saving(200, 20) == 0
    assert D(fixed_off=5, min_spend=50).saving(200, 20) == 0      # $40 spend
    assert D(fixed_off=5, min_spend=50).saving(200, 30) == 5
    assert abs(D(percent_off=5).saving(200, 50) - 5.0) < 1e-9


def test_combining():
    member = D(id=1, cents_off=4)                    # non-stackable
    coupon = D(id=2, cents_off=10, uses_remaining=1)  # non-stackable, limited
    app = D(id=3, cents_off=2, stackable=1)
    cost, used = best_fill_cost(200, 50, [member, coupon, app])
    assert round(cost, 2) == round(100 - 5 - 1, 2) and {d.id for d in used} == {2, 3}
    cost, used = best_fill_cost(200, 50, [member, coupon, app], frozenset({2}))
    assert round(cost, 2) == 97.0 and {d.id for d in used} == {1, 3}
