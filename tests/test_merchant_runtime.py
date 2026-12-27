"""Fly the Merchant against a small in-memory game that enforces the server's trading rules."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from helpers import STOP_A, STOP_B, STOP_C, trade_market

from spacetraders_agent.api.errors import ApiError, ErrorCode, TransportError
from spacetraders_agent.api.models import Market
from spacetraders_agent.behaviors.merchant import Merchant
from spacetraders_agent.behaviors.miner import Miner
from spacetraders_agent.costs import CostBook
from spacetraders_agent.fleet import Fleet
from spacetraders_agent.orders.models import API_VERSION, ShipOrders
from spacetraders_agent.prices import PriceCache
from spacetraders_agent.state.store import Store
from spacetraders_agent.surveys import SurveyStore

START = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
LEG_SECONDS = 300
LEG_FUEL = 100


class Game:
    """One ship, a few markets, and prices that move 5% against us with every trade."""

    def __init__(self, markets, waypoint=STOP_A, credits=100_000, capacity=40, cargo=None, fuel=400):
        self.t = 1000.0
        self.markets = {wp: {s: list((*g, 20)[:4]) for s, g in goods.items()} for wp, goods in markets.items()}
        self.waypoint, self.docked, self.arrival = waypoint, False, 0.0
        self.credits, self.capacity, self.cargo, self.fuel = credits, capacity, dict(cargo or {}), fuel
        self.watched = set()  # markets where another ship of ours is parked
        self.log = []  # (op, waypoint, symbol, units, price)
        self.ops = []
        self.failures = {}  # op -> list of exceptions; True as first item = apply the call, then fail

    # the clocks the behavior sees
    def clock(self):
        return self.t

    def wall(self):
        return START + timedelta(seconds=self.t - 1000.0)

    async def submit(self, task):
        await asyncio.sleep(0)
        self.ops.append(task.op)
        planned = self.failures.get(task.op)
        if planned:
            lost, exc = planned.pop(0)
            if lost:
                getattr(self, f"do_{task.op}")(task)
            raise exc
        return getattr(self, f"do_{task.op}")(task)

    def nav(self):
        moving = self.t < self.arrival
        now = self.wall()
        return {
            "systemSymbol": "X1-AB12",
            "waypointSymbol": self.waypoint,
            "status": "IN_TRANSIT" if moving else "DOCKED" if self.docked else "IN_ORBIT",
            "flightMode": "CRUISE",
            "route": {
                "destination": {"symbol": self.waypoint},
                "origin": {"symbol": self.waypoint},
                "departureTime": now.isoformat(),
                "arrival": (now + timedelta(seconds=max(0.0, self.arrival - self.t))).isoformat(),
            },
        }

    def hold(self):
        items = [{"symbol": s, "units": u} for s, u in self.cargo.items() if u]
        return {"capacity": self.capacity, "units": sum(i["units"] for i in items), "inventory": items}

    def tank(self):
        return {"current": self.fuel, "capacity": 400}

    def present(self):
        assert self.t >= self.arrival, "acted while in transit"

    def do_get_player(self, task):
        return {"symbol": "CALLSIGN", "credits": self.credits}

    def do_get_ship(self, task):
        return {"symbol": "SHIP-1", "nav": self.nav(), "cargo": self.hold(), "fuel": self.tank()}

    def do_get_market(self, task):
        waypoint = task.path.split("/")[4]
        response = trade_market(waypoint, **self.markets[waypoint])
        here = waypoint == self.waypoint and self.t >= self.arrival
        return response if here or waypoint in self.watched else {**response, "tradeGoods": []}

    def do_dock(self, task):
        self.present()
        self.docked = True
        return {"nav": self.nav()}

    def do_orbit(self, task):
        self.present()
        self.docked = False
        return {"nav": self.nav()}

    def do_navigate(self, task):
        self.present()
        assert not self.docked
        if self.fuel < LEG_FUEL:
            raise ApiError(400, ErrorCode.NAVIGATE_INSUFFICIENT_FUEL, "not enough fuel")
        self.fuel -= LEG_FUEL
        self.waypoint, self.arrival = task.body["waypointSymbol"], self.t + LEG_SECONDS
        return {"nav": self.nav(), "fuel": self.tank()}

    def do_refuel(self, task):
        assert self.docked
        self.fuel = 400
        return {"fuel": self.tank(), "transaction": {"type": "PURCHASE", "tradeSymbol": "FUEL", "units": 3, "pricePerUnit": 50, "totalPrice": 150}}

    def trade(self, task, kind, side, sign):
        self.present()
        assert self.docked
        symbol, units = task.body["symbol"], task.body["units"]
        good = self.markets[self.waypoint][symbol]
        assert 0 < units <= good[3], "over the trade volume"
        price = good[side]
        if sign > 0 and price * units > self.credits:
            raise ApiError(400, ErrorCode.MARKET_INSUFFICIENT_CREDITS, "not enough credits")
        self.credits -= sign * price * units
        self.cargo[symbol] = self.cargo.get(symbol, 0) + sign * units
        assert self.cargo[symbol] >= 0 and sum(self.cargo.values()) <= self.capacity
        for i in (1, 2):
            good[i] = round(good[i] * (1 + sign * 0.05))
        self.log.append((task.op, self.waypoint, symbol, units, price))
        return {
            "agent": {"credits": self.credits},
            "cargo": self.hold(),
            "transaction": {"type": kind, "tradeSymbol": symbol, "units": units, "pricePerUnit": price, "totalPrice": price * units},
        }

    def do_buy(self, task):
        assert task.path == "/my/ships/SHIP-1/purchase"
        return self.trade(task, "PURCHASE", 1, +1)

    def do_sell(self, task):
        return self.trade(task, "SELL", 2, -1)


def merchant(game, store=None, **trade):
    orders = ShipOrders.model_validate(
        {
            "apiVersion": API_VERSION,
            "kind": "ShipOrders",
            "metadata": {"name": "ship-1"},
            "spec": {"shipSymbol": "SHIP-1", "trade": {"route": [STOP_A, STOP_B], "maxSpend": 1_000_000, **trade}},
        }
    )
    store = store or Store(":memory:")
    return Merchant(orders, game, store, clock=game.clock, wall_clock=game.wall, error_backoff=0, idle_seconds=0)


async def fly(ship, game, until, limit=400):
    """Step the ship until ``until()`` holds, moving time on for flights and rests."""
    if ship.facts is None:
        await ship.resync()
    for _ in range(limit):
        if until():
            return
        if game.t < game.arrival:
            game.t = game.arrival + 1
        step = await ship.step_once()
        game.t += 61 if step.action == "idle" else 0.5
    pytest.fail(f"gave up after {limit} steps; last ops {game.ops[-12:]}")


def two_way():
    return {
        STOP_A: {"IRON": ("EXPORT", 40, 38), "GOLD": ("IMPORT", 105, 100), "FUEL": ("EXCHANGE", 50, 45)},
        STOP_B: {"IRON": ("IMPORT", 82, 80), "GOLD": ("EXPORT", 50, 48)},
    }


async def test_first_lap_collects_prices_then_it_trades_both_ways(caplog):
    caplog.set_level("INFO")
    game = Game(two_way())
    ship = merchant(game)
    await fly(ship, game, lambda: ship.cycles == 2)
    trades = [(op, wp, symbol) for op, wp, symbol, _, _ in game.log]
    # A's first visit buys nothing: B's prices are unknown and no ship is there.
    assert trades[0] == ("buy", STOP_B, "GOLD")
    assert [t for i, t in enumerate(trades) if i == 0 or t != trades[i - 1]][:4] == [
        ("buy", STOP_B, "GOLD"),
        ("sell", STOP_A, "GOLD"),
        ("buy", STOP_A, "IRON"),
        ("sell", STOP_B, "IRON"),
    ]
    assert game.credits > 100_000
    text = caplog.text
    assert "from here: no prices, none of our ships is there" in text
    assert f"buy GOLD 20 @ 50 = 1000 cr, expect 100 at {STOP_A} (margin 50); spent 1000 of 1000000, credits 99000 (timeout 120s)" in text
    assert "sell GOLD 20 @ 100 = 2000 cr, profit 980 (paid 1020)" in text  # 20 @ 50 and 20 @ 52
    assert "SHIP-1 lap 1: sold" in text


async def test_three_stop_loop_buys_at_every_stop():
    game = Game(
        {
            STOP_A: {"IRON": ("EXPORT", 40, 38), "SILK": ("IMPORT", 95, 90)},
            STOP_B: {"IRON": ("IMPORT", 82, 80), "GOLD": ("EXPORT", 50, 48)},
            STOP_C: {"GOLD": ("IMPORT", 105, 100), "SILK": ("EXPORT", 30, 28)},
        },
        fuel=10_000,
    )
    ship = merchant(game, route=[STOP_A, STOP_B, STOP_C])
    await fly(ship, game, lambda: ship.cycles == 2)
    done = {(op, wp, symbol) for op, wp, symbol, _, _ in game.log}
    assert done == {
        ("buy", STOP_A, "IRON"), ("sell", STOP_B, "IRON"),
        ("buy", STOP_B, "GOLD"), ("sell", STOP_C, "GOLD"),
        ("buy", STOP_C, "SILK"), ("sell", STOP_A, "SILK"),
    }  # fmt: skip


async def test_every_trade_keeps_to_the_limits_while_prices_move():
    game = Game(two_way(), capacity=200)
    ship = merchant(game, goods=["IRON"], maxBuyPrice=46, minSellPrice=70, minMargin=30, maxLotsPerGood=9)
    await fly(ship, game, lambda: game.t > 4 * 3600)
    assert {op for op, *_ in game.log} == {"buy", "sell"}
    assert {symbol for _, _, symbol, _, _ in game.log} == {"IRON"}
    assert all(price <= 46 for op, *_, price in game.log if op == "buy")
    assert all(price >= 70 for op, *_, price in game.log if op == "sell")


async def test_buys_at_once_when_another_ship_can_see_the_next_market():
    game = Game(two_way())
    game.watched.add(STOP_B)
    ship = merchant(game)
    await fly(ship, game, lambda: bool(game.log))
    assert game.log[0][:3] == ("buy", STOP_A, "IRON")
    assert "navigate" not in game.ops


async def test_buys_at_once_on_prices_another_ship_left_in_the_cache():
    store = Store(":memory:")
    PriceCache(store.connection).record(Market.model_validate(trade_market(STOP_B, **two_way()[STOP_B])), START, "SHIP-9")
    game = Game(two_way())
    ship = merchant(game, store)
    await fly(ship, game, lambda: bool(game.log))
    assert game.ops.count("get_market") == 1


async def test_cost_survives_a_restart_so_nothing_is_sold_at_a_loss():
    store = Store(":memory:")
    game = Game(two_way())
    game.watched.add(STOP_B)
    ship = merchant(game, store)
    await fly(ship, game, lambda: "navigate" in game.ops)
    game.markets[STOP_B]["IRON"][2] = 30  # the price collapses on the way
    ship = merchant(game, store, goods=["IRON"])
    await fly(ship, game, lambda: game.t > 1000 + 7200)
    assert not [entry for entry in game.log if entry[0] == "sell"]
    assert game.waypoint == STOP_B  # a full hold and one buyer: wait there, burn no fuel
    assert "no stop pays enough for IRON 40 (min 41)" in store.get_status("SHIP-1")["message"]
    ship = merchant(game, store, goods=["IRON"], sellAtLoss=True)
    await fly(ship, game, lambda: any(op == "sell" for op, *_ in game.log))


async def test_purchase_whose_answer_was_lost_is_still_on_the_books():
    store = Store(":memory:")
    game = Game(two_way(), capacity=20)
    game.watched.add(STOP_B)
    game.failures["buy"] = [(True, TransportError("dropped"))]
    ship = merchant(game, store)
    await fly(ship, game, lambda: "navigate" in game.ops)
    assert len(game.log) == 1  # bought once, not again
    assert CostBook(store.connection).costs("SHIP-1")["IRON"].unit_cost == 40


async def test_locked_credits_are_tried_again_without_a_resync():
    game = Game(two_way())
    game.watched.add(STOP_B)
    game.failures["buy"] = [(False, ApiError(409, ErrorCode.RESOURCE_LOCKED, "locked"))]
    ship = merchant(game)
    await fly(ship, game, lambda: bool(game.log))
    assert game.ops.count("get_ship") == 1


async def test_spends_only_the_credits_we_have():
    game = Game(two_way(), credits=90)
    game.watched.add(STOP_B)
    ship = merchant(game)
    await fly(ship, game, lambda: "navigate" in game.ops)
    assert game.log == [("buy", STOP_A, "IRON", 2, 40)]


def most_tied_up(game):
    """The highest cost of goods in the hold at any moment, from the game's own trade log."""
    held, most = {}, 0
    for op, _, symbol, units, price in game.log:
        count, cost = held.get(symbol, (0, 0))
        if op == "buy":
            held[symbol] = (count + units, cost + units * price)
        else:
            held[symbol] = (count - units, cost * (count - units) / count)
        most = max(most, sum(cost for _, cost in held.values()))
    return most


@pytest.mark.parametrize("cap", [500, 1000, 1700])
async def test_never_ties_up_more_than_the_cap_and_keeps_trading(cap):
    game = Game(two_way())
    ship = merchant(game, maxSpend=cap)
    await fly(ship, game, lambda: ship.cycles == 3)
    assert 0.8 * cap < most_tied_up(game) <= cap
    bought = sum(units * price for op, *_, units, price in game.log if op == "buy")
    assert bought > cap  # sales free the credits, so it keeps buying lap after lap
    assert game.credits > 100_000


async def test_cap_counts_what_is_in_the_hold_after_a_restart():
    store = Store(":memory:")
    game = Game(two_way())
    game.watched.add(STOP_B)
    ship = merchant(game, store, maxSpend=600)
    await fly(ship, game, lambda: bool(game.log))
    ship = merchant(game, store, maxSpend=600)  # restarted with 600 already tied up
    await fly(ship, game, lambda: "navigate" in game.ops)
    assert game.log == [("buy", STOP_A, "IRON", 15, 40)]


async def test_a_purchase_whose_answer_was_lost_counts_toward_the_cap():
    game = Game(two_way())
    game.watched.add(STOP_B)
    game.failures["buy"] = [(True, TransportError("dropped"))]
    ship = merchant(game, maxSpend=600)
    await fly(ship, game, lambda: "navigate" in game.ops)
    assert game.log == [("buy", STOP_A, "IRON", 15, 40)]


async def test_credits_spent_by_another_ship_are_noticed():
    game = Game(two_way(), credits=1000)
    game.watched.add(STOP_B)
    ship = merchant(game)
    await fly(ship, game, lambda: game.ops[-1:] == ["dock"])
    game.credits = 80
    await fly(ship, game, lambda: bool(game.log))
    assert game.log[0][3] == 2


async def test_tops_up_the_tank_before_drifting():
    game = Game(two_way(), fuel=90)
    ship = merchant(game, refuelBelowFraction=0.1)
    await fly(ship, game, lambda: game.waypoint == STOP_B)
    assert "refuel" in game.ops
    assert ship.flight_mode_override is None


async def test_warns_when_prices_expire_before_the_ship_is_back(caplog):
    game = Game(two_way(), fuel=10_000)
    ship = merchant(game, maxPriceAgeMinutes=1)
    await fly(ship, game, lambda: game.ops.count("navigate") == 2)
    assert "raise it above the time a lap takes" not in caplog.text
    await fly(ship, game, lambda: game.ops.count("navigate") == 4)
    assert "raise it above the time a lap takes" in caplog.text
    assert not game.log


async def test_resting_ship_reads_the_market_every_minute_with_one_log_line(caplog):
    caplog.set_level("INFO")
    game = Game({STOP_A: {"IRON": ("EXPORT", 40, 38)}, STOP_B: {"IRON": ("IMPORT", 40, 39)}})
    game.watched.add(STOP_B)
    ship = merchant(game)
    await fly(ship, game, lambda: ship.phase == "Idle")
    caplog.clear()
    await fly(ship, game, lambda: game.t > 1000 + 5 * 60)
    assert 4 <= len(caplog.records) <= 5
    game.markets[STOP_B]["IRON"][2] = 90
    PriceCache(ship.store.connection).record(Market.model_validate(trade_market(STOP_B, **game.markets[STOP_B])), game.wall())
    await fly(ship, game, lambda: bool(game.log))


async def test_miner_fills_the_same_cache():
    store = Store(":memory:")
    prices = PriceCache(store.connection)
    game = Game(two_way(), waypoint=STOP_B, cargo={"IRON": 40})
    ship_data = game.do_get_ship(None)
    game.do_get_ship = lambda task: {**ship_data, "mounts": [{"symbol": "MOUNT_MINING_LASER_I"}]}
    orders = ShipOrders.model_validate(
        {
            "apiVersion": API_VERSION,
            "kind": "ShipOrders",
            "metadata": {"name": "ship-1"},
            "spec": {"shipSymbol": "SHIP-1", "mine": {"waypoint": STOP_C, "sellMarket": STOP_B}},
        }
    )
    miner = Miner(
        orders, game, store, SurveyStore(store.connection), prices, clock=game.clock, wall_clock=game.wall, error_backoff=0
    )
    await fly(miner, game, lambda: len(game.log) == 2)
    view = prices.view(STOP_B, game.wall())
    assert view.priced_by == "SHIP-1"
    assert view.prices["IRON"].sell_price == 76  # what the second load sold for


async def test_fleet_runs_a_merchant_for_trade_orders():
    game = Game(two_way())
    store = Store(":memory:")
    fleet = Fleet(None, game, store, SurveyStore(store.connection), PriceCache(store.connection))
    assert isinstance(fleet._behavior(merchant(game).orders), Merchant)
