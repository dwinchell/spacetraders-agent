from datetime import datetime, timezone

import pytest
from helpers import STOP_A, STOP_B, STOP_C, facts, trade_market, trade_spec

from spacetraders_agent.api.models import Market
from spacetraders_agent.behaviors.base import Phase
from spacetraders_agent.behaviors.merchant import TradeVisit, decide, required_margin
from spacetraders_agent.costs import Cost
from spacetraders_agent.prices import PriceCache
from spacetraders_agent.state.store import Store

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
MINUTE = 60


def d(f, trade=None, here=None, ages=None, costs=None, credits=None, visit=None, **others):
    """Decide for a ship that has just read ``here``; ``others`` are cached markets by route letter."""
    trade = trade or trade_spec()
    stops = {"b": STOP_B, "c": STOP_C, "a": STOP_A}
    cache = PriceCache(Store(":memory:").connection)
    visit = visit or TradeVisit()
    visit.read_at = 1000.0
    if here is not None:
        market = Market.model_validate(trade_market(f.waypoint, **here))
        cache.record(market, NOW)
        visit.market = market
    for letter, goods in others.items():
        seen = datetime.fromtimestamp(NOW.timestamp() - (ages or {}).get(letter, 0), timezone.utc)
        cache.record(Market.model_validate(trade_market(stops[letter], **goods)), seen)
    views = {s: v for s in trade.route if (v := cache.view(s, NOW)) is not None}
    return decide(f, trade, visit, views, costs or {}, credits, "CRUISE", 1000.0)


def at(waypoint, status="DOCKED", **kw):
    return facts(waypoint=waypoint, status=status, **kw)


SELLS_IRON = {"IRON": ("EXPORT", 40, 38)}
BUYS_IRON = {"IRON": ("IMPORT", 62, 60)}


# -- buying ----------------------------------------------------------------------


def test_buys_what_the_next_stop_pays_more_for():
    step = d(at(STOP_A), here=SELLS_IRON, b=BUYS_IRON)
    assert (step.action, step.args["symbol"], step.args["units"]) == ("buy", "IRON", 20)  # one trade volume
    assert d(at(STOP_A, status="IN_ORBIT"), here=SELLS_IRON, b=BUYS_IRON).action == "dock"


def test_best_margin_is_bought_first():
    here = {**SELLS_IRON, "COPPER": ("EXPORT", 10, 9)}
    step = d(at(STOP_A), here=here, b={**BUYS_IRON, "COPPER": ("IMPORT", 55, 50)})
    assert step.args["symbol"] == "COPPER"


@pytest.mark.parametrize(
    ("limits", "buys"),
    [
        ({"min_margin": 20}, True),
        ({"min_margin": 21}, False),
        ({"min_margin": "50%"}, True),
        ({"min_margin": "50.1%"}, False),
        ({"max_buy_price": 40}, True),
        ({"max_buy_price": 39}, False),
        ({"min_sell_price": 60}, True),
        ({"min_sell_price": 61}, False),
        ({"min_margin": 21, "good_limits": {"IRON": {"min_margin": 20}}}, True),
        ({"good_limits": {"IRON": {"max_buy_price": 39}}}, False),
    ],
)
def test_limits_on_buying(limits, buys):
    step = d(at(STOP_A), trade=trade_spec(**limits), here=SELLS_IRON, b=BUYS_IRON)
    assert (step.action == "buy") is buys


def test_percent_margin_is_of_the_buy_price():
    assert required_margin("15%", 200) == 30
    assert required_margin(15, 200) == 15


def test_a_loss_is_never_bought_by_default():
    assert d(at(STOP_A), here=SELLS_IRON, b={"IRON": ("IMPORT", 45, 40)}).action == "idle"


def test_default_goods_are_exported_here_and_imported_there():
    here = {
        "EXCHANGED": ("EXCHANGE", 1, 1),
        "FUEL": ("EXPORT", 1, 1),
        "IMPORTED": ("IMPORT", 1, 1),
        "ELSEWHERE": ("EXPORT", 1, 1),
    }
    there = {"EXCHANGED": ("IMPORT", 99, 99), "FUEL": ("IMPORT", 99, 99), "IMPORTED": ("IMPORT", 99, 99)}
    assert d(at(STOP_A), here=here, b=there).action == "idle"
    for good in ("EXCHANGED", "FUEL", "IMPORTED"):
        assert d(at(STOP_A), trade=trade_spec(goods=[good]), here=here, b=there).args["symbol"] == good


def test_a_goods_list_leaves_out_everything_else():
    assert d(at(STOP_A), trade=trade_spec(goods=["GOLD"]), here=SELLS_IRON, b=BUYS_IRON).action == "idle"


def test_purchase_size_is_capped_by_room_lots_and_credits():
    there = {"IRON": ("IMPORT", 62, 60, 8)}  # the next stop takes 8 at a time
    assert d(at(STOP_A), here=SELLS_IRON, b=there).args["units"] == 16
    held = {"cargo": {"IRON": 6}}
    costs = {"IRON": Cost(40, STOP_A)}
    assert d(at(STOP_A, **held), here=SELLS_IRON, b=there, costs=costs).args["units"] == 10
    assert d(at(STOP_A, cargo={"GOLD": 27}), here=SELLS_IRON, b=BUYS_IRON).args["units"] == 3
    assert d(at(STOP_A), here=SELLS_IRON, b=BUYS_IRON, credits=130).args["units"] == 3


def test_spending_cap_counts_the_goods_in_the_hold():
    capped = trade_spec(max_spend=1000)
    assert d(at(STOP_A), trade=capped, here=SELLS_IRON, b=BUYS_IRON).args["units"] == 20  # 800 of 1000
    f, costs = at(STOP_A, cargo={"GOLD": 8}), {"GOLD": Cost(100, STOP_C)}
    assert d(f, trade=capped, here=SELLS_IRON, b=BUYS_IRON, costs=costs).args["units"] == 5  # 200 left
    assert d(f, trade=capped, here=SELLS_IRON, b=BUYS_IRON, costs=costs, credits=90).args["units"] == 2
    assert d(f, trade=capped, here=SELLS_IRON, b=BUYS_IRON).args["units"] == 20  # GOLD we did not pay for


def test_at_the_cap_it_flies_on_and_sells():
    capped, costs = trade_spec(max_spend=400), {"IRON": Cost(40, STOP_A)}
    f = at(STOP_A, "IN_ORBIT", cargo={"IRON": 10})
    step = d(f, trade=capped, here=SELLS_IRON, b=BUYS_IRON, costs=costs)
    assert (step.action, step.args) == ("navigate", {"waypoint": STOP_B})
    step = d(at(STOP_B, cargo={"IRON": 10}), trade=capped, here=BUYS_IRON, a=SELLS_IRON, costs=costs)
    assert (step.action, step.args) == ("sell", {"symbol": "IRON", "units": 10})


def test_over_the_cap_it_buys_nothing():
    f, costs = at(STOP_A, "IN_ORBIT", cargo={"IRON": 10}), {"IRON": Cost(45, STOP_A)}
    assert d(f, trade=trade_spec(max_spend=400), here=SELLS_IRON, b=BUYS_IRON, costs=costs).action == "navigate"


def test_buys_something_cheaper_when_the_best_good_is_over_the_cap():
    here = {**SELLS_IRON, "GOLD": ("EXPORT", 900, 890)}
    there = {**BUYS_IRON, "GOLD": ("IMPORT", 1500, 1400)}
    assert d(at(STOP_A), trade=trade_spec(max_spend=500), here=here, b=there).args["symbol"] == "IRON"


def test_at_the_cap_it_rests_instead_of_flying_for_prices_it_cannot_use():
    f, costs = at(STOP_B, "IN_ORBIT", cargo={"IRON": 10}), {"IRON": Cost(40, STOP_C)}
    trade = trade_spec(max_spend=400)
    here = {"IRON": ("IMPORT", 50, 30), "GOLD": ("EXPORT", 10, 9)}
    known = dict(here=here, a={"GOLD": ("IMPORT", 50, 48)}, costs=costs, ages={"a": 31 * MINUTE})
    step = d(f, trade=trade, **known)
    assert step.action == "idle"
    assert "400 of maxSpend 400 is tied up in the hold" in step.reason


def test_reads_the_market_again_before_buying_more_of_the_same_good():
    visit = TradeVisit(traded={"IRON"})
    step = d(at(STOP_A, cargo={"IRON": 20}), here=SELLS_IRON, b=BUYS_IRON, costs={"IRON": Cost(40, STOP_A)}, visit=visit)
    assert step.action == "get_market"


# -- checking prices before buying -------------------------------------------------


def test_unknown_or_old_prices_are_asked_for_before_buying():
    step = d(at(STOP_A), here=SELLS_IRON)
    assert (step.action, step.args) == ("check_market", {"waypoint": STOP_B})
    old = {"b": 31 * MINUTE}
    assert d(at(STOP_A), here=SELLS_IRON, b=BUYS_IRON, ages=old).action == "check_market"
    assert d(at(STOP_A), here=SELLS_IRON, b=BUYS_IRON, ages={"b": 29 * MINUTE}).action == "buy"
    assert d(at(STOP_A), trade=trade_spec(max_price_age_minutes=60), here=SELLS_IRON, b=BUYS_IRON, ages=old).action == "buy"


def test_flies_on_without_buying_when_nobody_is_there_to_see_prices():
    old = {"b": 31 * MINUTE}
    step = d(at(STOP_A, "IN_ORBIT"), here=SELLS_IRON, b=BUYS_IRON, ages=old, visit=TradeVisit(asked_next=True))
    assert (step.action, step.args, step.phase) == ("navigate", {"waypoint": STOP_B}, Phase.CHECK_PRICES)


def test_no_price_check_for_goods_over_the_buying_limit():
    trade = trade_spec(goods=["IRON"], max_buy_price=39)
    assert d(at(STOP_A), trade=trade, here=SELLS_IRON).action != "check_market"


# -- selling -----------------------------------------------------------------------


def test_sells_before_buying():
    here = {**BUYS_IRON, "GOLD": ("EXPORT", 10, 9)}
    step = d(at(STOP_B, cargo={"IRON": 25}), here=here, a={"GOLD": ("IMPORT", 99, 90)}, costs={"IRON": Cost(40, STOP_A)})
    assert (step.action, step.args) == ("sell", {"symbol": "IRON", "units": 20})


@pytest.mark.parametrize(
    ("overrides", "price", "sells"),
    [
        ({}, 40, True),  # break even
        ({}, 39, False),  # a loss
        ({"min_margin": 15}, 41, True),  # the margin decides buying, not selling
        ({"min_sell_price": 50}, 49, False),
        ({"sell_at_loss": True}, 39, True),
        ({"sell_at_loss": True, "min_sell_price": 50}, 49, False),
    ],
)
def test_limits_on_selling(overrides, price, sells):
    here = {"IRON": ("IMPORT", 99, price)}
    f = at(STOP_B, cargo={"IRON": 5})
    step = d(f, trade=trade_spec(**overrides), here=here, a={}, costs={"IRON": Cost(39.5, STOP_A)})
    assert (step.action == "sell") is sells


def test_never_sells_goods_back_where_they_were_bought():
    f = at(STOP_A, "IN_ORBIT", cargo={"IRON": 30})
    step = d(f, trade=trade_spec(sell_at_loss=True), here=SELLS_IRON, b=BUYS_IRON, costs={"IRON": Cost(40, STOP_A)})
    assert (step.action, step.args) == ("navigate", {"waypoint": STOP_B})


def test_cargo_nobody_pays_enough_for_waits_until_prices_are_old():
    f = at(STOP_B, "IN_ORBIT", cargo={"IRON": 30})
    known = dict(here={"IRON": ("IMPORT", 50, 30)}, a={"IRON": ("EXPORT", 45, 35)}, costs={"IRON": Cost(40, STOP_C)})
    step = d(f, **known)
    assert step.action == "idle"
    assert "IRON 30 (min 40)" in step.reason
    assert d(f, **known, ages={"a": 31 * MINUTE}).action == "navigate"


# -- the route ---------------------------------------------------------------------


def test_route_loops_back_to_the_first_stop():
    trade = trade_spec(route=[STOP_A, STOP_B, STOP_C])
    f = at(STOP_C, "IN_ORBIT", cargo={"IRON": 30})
    step = d(f, trade=trade, here={}, a=BUYS_IRON, b={}, costs={"IRON": Cost(40, STOP_C)})
    assert step.args == {"waypoint": STOP_A}


def test_moves_on_empty_when_a_later_leg_pays():
    trade = trade_spec(route=[STOP_A, STOP_B, STOP_C])
    gold = {"b": {"GOLD": ("EXPORT", 10, 9)}, "c": {"GOLD": ("IMPORT", 50, 48)}}
    step = d(at(STOP_A, "IN_ORBIT"), trade=trade, here=SELLS_IRON, **gold)
    assert (step.action, step.args) == ("navigate", {"waypoint": STOP_B})


def test_waits_instead_of_burning_fuel_when_no_leg_pays():
    step = d(at(STOP_A, "IN_ORBIT"), here=SELLS_IRON, b={"IRON": ("IMPORT", 45, 40)})
    assert step.action == "idle"


def test_goes_to_the_first_stop_from_elsewhere():
    assert d(at("X1-AB12-Z9", "IN_ORBIT")).args == {"waypoint": STOP_A}


def test_refuels_before_buying():
    here = {**SELLS_IRON, "FUEL": ("EXCHANGE", 70, 60)}
    assert d(at(STOP_A, fuel=(100, 400)), here=here, b=BUYS_IRON).action == "refuel"
    assert d(at(STOP_A, fuel=(300, 400)), here=here, b=BUYS_IRON).action == "buy"


def test_reads_the_market_on_arrival_and_leaves_the_cache_current():
    assert d(at(STOP_A, "IN_ORBIT")).action == "get_market"
    f = at(STOP_A, cargo={"IRON": 30})
    step = d(f, here=SELLS_IRON, b=BUYS_IRON, costs={"IRON": Cost(40, STOP_A)}, visit=TradeVisit(traded={"IRON"}))
    assert step.action == "get_market"


def test_a_ship_without_a_hold_halts():
    assert d(at(STOP_A, capacity=0)).action == "halt"
