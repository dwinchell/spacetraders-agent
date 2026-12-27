from datetime import datetime, timedelta, timezone

from helpers import STOP_A, STOP_B, trade_market

from spacetraders_agent.api.models import Cargo, CargoItem, Market
from spacetraders_agent.costs import CostBook
from spacetraders_agent.prices import PriceCache
from spacetraders_agent.state.store import Store

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)


def parsed(waypoint, **goods):
    return Market.model_validate(trade_market(waypoint, **goods))


def without_prices(waypoint, **goods):
    return Market.model_validate({**trade_market(waypoint, **goods), "tradeGoods": []})


def cache():
    return PriceCache(Store(":memory:").connection)


def test_prices_are_kept_with_their_age_and_who_saw_them():
    prices = cache()
    prices.record(parsed(STOP_A, IRON=("EXPORT", 40, 38)), NOW, "SHIP-1")
    view = prices.view(STOP_A, NOW + timedelta(minutes=5))
    assert (view.prices["IRON"].purchase_price, view.prices["IRON"].sell_price) == (40, 38)
    assert (view.age, view.priced_by, view.exports) == (300, "SHIP-1", {"IRON"})
    assert view.is_fresh(300) and not view.is_fresh(299)
    assert prices.view(STOP_B, NOW) is None


def test_prices_survive_a_restart(tmp_path):
    store = Store(tmp_path / "state.db")
    PriceCache(store.connection).record(parsed(STOP_A, IRON=("EXPORT", 40, 38)), NOW)
    store.close()
    assert PriceCache(Store(tmp_path / "state.db").connection).view(STOP_A, NOW).prices["IRON"].purchase_price == 40


def test_a_market_seen_from_afar_updates_the_lists_but_keeps_the_last_prices():
    prices = cache()
    prices.record(parsed(STOP_A, IRON=("EXPORT", 40, 38)), NOW)
    prices.record(without_prices(STOP_A, IRON=("EXPORT", 0, 0), FUEL=("EXCHANGE", 0, 0)), NOW + timedelta(minutes=9))
    view = prices.view(STOP_A, NOW + timedelta(minutes=9))
    assert view.prices["IRON"].purchase_price == 40
    assert view.age == 540
    assert view.exchange == {"FUEL"}


def test_never_priced_or_clock_moved_back_is_not_fresh():
    prices = cache()
    prices.record(without_prices(STOP_A, IRON=("EXPORT", 0, 0)), NOW)
    assert prices.view(STOP_A, NOW).age is None
    assert not prices.view(STOP_A, NOW).is_fresh(1e9)
    prices.record(parsed(STOP_A, IRON=("EXPORT", 40, 38)), NOW)
    assert not prices.view(STOP_A, NOW - timedelta(minutes=1)).is_fresh(1e9)


def test_a_trade_moves_only_the_side_it_traded_on():
    prices = cache()
    prices.record(parsed(STOP_A, IRON=("EXPORT", 40, 38)), NOW)
    prices.record_trade(STOP_A, {"type": "SELL", "tradeSymbol": "IRON", "pricePerUnit": 35})
    iron = prices.view(STOP_A, NOW).prices["IRON"]
    assert (iron.purchase_price, iron.sell_price) == (40, 35)


# -- what the cargo cost ---------------------------------------------------------


def hold(**goods):
    items = [CargoItem(symbol=s, units=u) for s, u in goods.items()]
    return Cargo(capacity=100, units=sum(goods.values()), inventory=items)


def test_cost_is_averaged_and_kept_when_part_is_sold():
    book = CostBook(Store(":memory:").connection)
    for units, price in ((10, 40), (10, 50)):
        book.begin_purchase("S", "IRON", units, price, STOP_A)
        book.finish_purchase("S", "IRON", units, units * price)
    book.reconcile("S", hold(IRON=5))
    assert book.costs("S")["IRON"].unit_cost == 45
    assert book.costs("OTHER") == {}
    book.reconcile("S", hold())
    assert book.costs("S") == {}


def test_a_purchase_with_a_lost_answer_counts_only_if_the_goods_arrived():
    book = CostBook(Store(":memory:").connection)
    book.begin_purchase("S", "IRON", 10, 40, STOP_A)
    book.reconcile("S", hold(IRON=10))
    assert book.costs("S")["IRON"].unit_cost == 40
    book.begin_purchase("S", "IRON", 10, 90, STOP_A)
    book.reconcile("S", hold(IRON=10))
    assert book.costs("S")["IRON"].unit_cost == 40
    book.begin_purchase("S", "COPPER", 10, 90, STOP_A)
    book.reconcile("S", hold(IRON=10))
    assert set(book.costs("S")) == {"IRON"}
