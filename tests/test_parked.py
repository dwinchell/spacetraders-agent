"""The park orders: decisions first, then a ship in the small simulated game."""

from pathlib import Path

import pytest
from helpers import STOP_A, STOP_B, facts
from pydantic import ValidationError
from test_merchant_runtime import Game

from spacetraders_agent.api.errors import ApiError, ErrorCode
from spacetraders_agent.api.models import Waypoint
from spacetraders_agent.behaviors.parked import ParkedShip, ParkVisit, decide
from spacetraders_agent.fleet import Fleet
from spacetraders_agent.orders.models import API_VERSION, ParkSpec, ShipOrders
from spacetraders_agent.orders.source import FileOrdersSource
from spacetraders_agent.prices import PriceCache
from spacetraders_agent.shipyards import ShipyardCache
from spacetraders_agent.state.store import Store
from spacetraders_agent.surveys import SurveyStore

PARK = ParkSpec(waypoint=STOP_A)


def orders(**park):
    return ShipOrders.model_validate(
        {
            "apiVersion": API_VERSION,
            "kind": "ShipOrders",
            "metadata": {"name": "ship-1"},
            "spec": {"shipSymbol": "SHIP-1", "park": {"waypoint": STOP_B, **park}},
        }
    )


def place(*traits, waypoint=STOP_A):
    return Waypoint.model_validate(
        {"symbol": waypoint, "type": "ORBITAL_STATION", "traits": [{"symbol": t} for t in traits]}
    )


def visit(*traits, **times):
    return ParkVisit(place=place(*traits), place_at=0.0, **times)


def action(ship, seen, park=PARK, now=1000.0):
    return decide(ship, park, seen, "CRUISE", now).action


# -- orders ----------------------------------------------------------------------


def test_defaults():
    spec = orders().spec
    assert (spec.roles, spec.work_waypoint, spec.gather) == ("park", STOP_B, None)
    assert spec.park.check_prices_minutes == 5
    assert orders(checkPricesMinutes=0).spec.park.check_prices_minutes == 0


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"waypoint": "X1-AB12"}, "full waypoint symbol"),
        ({"waypoint": ""}, "full waypoint symbol"),
        ({"checkPricesMinutes": 0.5}, "at least 1"),
        ({"checkPricesMinutes": -1}, "checkPricesMinutes"),
        ({"buy": "SHIP_PROBE"}, "buy"),
    ],
)
def test_bad_park_orders_are_rejected(change, problem):
    with pytest.raises(ValidationError, match=problem):
        orders(**change)


@pytest.mark.parametrize(
    "other",
    [
        {"survey": {"waypoint": "A-B-C"}},
        {"mine": {"waypoint": "A-B-C", "sellMarket": "A-B-D"}},
        {"siphon": {"waypoint": "A-B-C", "sellMarket": "A-B-D"}},
        {"trade": {"route": ["A-B-C", "A-B-D"], "maxSpend": 5000}},
    ],
)
def test_park_cannot_be_combined_with_other_work(other):
    data = orders().model_dump(by_alias=True, exclude_none=True)
    with pytest.raises(ValidationError, match="spec.park cannot be combined"):
        ShipOrders.model_validate({**data, "spec": {**data["spec"], **other}})


def test_there_is_an_example_for_each_use():
    result = FileOrdersSource(Path(__file__).resolve().parents[1] / "examples" / "orders").load()
    assert result.errors == {}
    assert len([o for o in result.orders.values() if o.spec.roles == "park"]) == 3


# -- decisions -------------------------------------------------------------------


def test_flies_to_the_waypoint():
    assert action(facts(waypoint=STOP_B, status="DOCKED"), ParkVisit()) == "orbit"
    step = decide(facts(waypoint=STOP_B), PARK, ParkVisit(), "CRUISE", 0.0)
    assert (step.action, step.args) == ("navigate", {"waypoint": STOP_A})


def test_waypoint_in_another_system_stops_the_ship():
    step = decide(facts(waypoint=STOP_B), ParkSpec(waypoint="X1-ZZ9-A1"), ParkVisit(), "CRUISE", 0.0)
    assert step.action == "halt"
    assert "another system" in step.reason


def test_looks_at_the_place_before_reading_prices():
    assert action(facts(waypoint=STOP_A), ParkVisit()) == "get_waypoint"


def test_reads_what_the_place_has_and_nothing_else():
    here = facts(waypoint=STOP_A)
    assert action(here, visit("MARKETPLACE")) == "get_market"
    assert action(here, visit("MARKETPLACE", market_at=999.0)) == "wait"
    assert action(here, visit("SHIPYARD")) == "get_shipyard"
    assert action(here, visit("MARKETPLACE", "SHIPYARD", market_at=999.0)) == "get_shipyard"
    assert action(here, visit("BARREN")) == "idle"


def test_a_docked_ship_stays_docked():
    assert action(facts(waypoint=STOP_A, status="DOCKED"), visit("MARKETPLACE")) == "get_market"


def test_reads_again_when_the_time_is_up():
    here = facts(waypoint=STOP_A)
    seen = visit("MARKETPLACE", "SHIPYARD", market_at=1000.0, shipyard_at=1002.0)
    step = decide(here, PARK, seen, "CRUISE", 1010.0)
    assert (step.action, step.not_before) == ("wait", 1300.0)
    assert action(here, seen, now=1299.9) == "wait"
    assert action(here, seen, now=1300.0) == "get_market"
    seen.market_at = 1300.5
    assert action(here, seen, now=1302.0) == "get_shipyard"


def test_zero_minutes_reads_once():
    here, once = facts(waypoint=STOP_A), ParkSpec(waypoint=STOP_A, check_prices_minutes=0)
    assert action(here, visit("MARKETPLACE"), once) == "get_market"
    assert action(here, visit("MARKETPLACE", market_at=1.0), once, now=1e9) == "idle"


def test_an_uncharted_place_is_looked_at_again_later():
    here, seen = facts(waypoint=STOP_A), visit("UNCHARTED")
    step = decide(here, PARK, seen, "CRUISE", 10.0)
    assert (step.action, step.not_before) == ("wait", 300.0)
    assert "uncharted" in step.reason
    assert action(here, seen, now=300.0) == "get_waypoint"


# -- in the game -----------------------------------------------------------------


class Station(Game):
    """The merchant tests' game, plus waypoint traits and shipyards."""

    def __init__(self, markets, traits, yards=None, **kwargs):
        super().__init__(markets, **kwargs)
        self.traits, self.yards = traits, yards or {}
        self.sells_fuel = True

    def do_get_waypoint(self, task):
        waypoint = task.path.split("/")[4]
        return {"symbol": waypoint, "type": "PLANET", "traits": [{"symbol": t} for t in self.traits.get(waypoint, [])]}

    def do_get_market(self, task):
        response = super().do_get_market(task)
        return response if response["tradeGoods"] else {k: v for k, v in response.items() if k != "tradeGoods"}

    def do_get_shipyard(self, task):
        waypoint = task.path.split("/")[4]
        prices = self.yards[waypoint]
        yard = {"symbol": waypoint, "shipTypes": [{"type": t} for t in prices], "modificationsFee": 100}
        if waypoint == self.waypoint and self.t >= self.arrival:
            yard["ships"] = [
                {"type": t, "name": t, "supply": "MODERATE", "purchasePrice": p} for t, p in prices.items()
            ]
        return yard

    def do_set_flight_mode(self, task):
        self.mode = task.body["flightMode"]
        return {"nav": {**self.nav(), "flightMode": self.mode}}

    def do_navigate(self, task):
        if getattr(self, "mode", "CRUISE") == "DRIFT":
            self.fuel += 99  # drifting burns 1 unit instead of a whole leg
        return super().do_navigate(task)

    def do_refuel(self, task):
        if not self.sells_fuel:
            raise ApiError(400, ErrorCode.REFUEL_INVALID_WAYPOINT, "no fuel here")
        return super().do_refuel(task)


def parked(game, store=None, **park):
    store = store or Store(":memory:")
    clocks = {"clock": game.clock, "wall_clock": game.wall}
    return ParkedShip(orders(**park), game, store, **clocks, error_backoff=0, idle_seconds=0)


async def stay(ship, game, seconds, limit=500):
    """Step the ship, moving time straight on to whatever it waits for."""
    if ship.facts is None:
        await ship.resync()
    end = game.t + seconds
    for _ in range(limit):
        step = ship._decide()
        if step.action == "wait":
            game.t = step.not_before
        elif step.action == "idle":
            game.t += 60
        if game.t >= end:
            return
        await ship.step_once()
    pytest.fail(f"gave up after {limit} steps; last ops {game.ops[-12:]}")


SHOP = {STOP_B: {"IRON": ("IMPORT", 82, 80), "GOLD": ("EXPORT", 50, 48)}}
FLY_AND_READ = {"get_ship", "navigate", "get_waypoint", "get_market"}


async def test_probe_at_a_market_keeps_the_shared_prices_fresh(caplog):
    caplog.set_level("INFO")
    game = Station(SHOP, {STOP_B: ["MARKETPLACE"]})
    ship = parked(game)
    await stay(ship, game, 600)
    game.markets[STOP_B]["IRON"][2] = 91
    await stay(ship, game, 3600)
    view = PriceCache(ship.store.connection).view(STOP_B, game.wall())
    assert view.prices["IRON"].sell_price == 91
    assert view.age <= 300 and view.priced_by == "SHIP-1"
    # One reading each 5 minutes for an hour and a bit, and nothing else.
    assert 13 <= game.ops.count("get_market") <= 15
    assert set(game.ops) == FLY_AND_READ
    assert game.ops.count("get_waypoint") == game.ops.count("navigate") == 1
    assert game.credits == 100_000
    assert f"get_market at {STOP_B}: 2 goods priced, 2 new or changed (timeout 120s)" in caplog.text
    assert f"get_market at {STOP_B}: 2 goods priced, 1 new or changed (timeout 120s)" in caplog.text
    status = ship.store.get_status("SHIP-1")
    assert (status["phase"], status["message"]) == ("Parked", f"at {STOP_B}, reading market prices every 5 min")
    assert caplog.text.count("-> Parked") == 2  # arrived, then settled


async def test_ship_at_a_shipyard_reads_ship_prices_and_buys_nothing(caplog):
    caplog.set_level("INFO")
    yard = {STOP_B: {"SHIP_MINING_DRONE": 41_000, "SHIP_PROBE": 25_000}}
    game = Station(SHOP, {STOP_B: ["MARKETPLACE", "SHIPYARD"]}, yard)
    ship = parked(game, checkPricesMinutes=10)
    await stay(ship, game, 3600)
    view = ShipyardCache(ship.store.connection).view(STOP_B, game.wall())
    assert {t: p.price for t, p in view.prices.items()} == yard[STOP_B]
    assert view.age <= 600
    assert set(game.ops) == FLY_AND_READ | {"get_shipyard"}
    assert game.credits == 100_000
    assert f"get_shipyard at {STOP_B}: SHIP_PROBE 25000, SHIP_MINING_DRONE 41000 (timeout 120s)" in caplog.text


async def test_staged_ship_uses_no_requests_while_it_waits():
    game = Station({}, {STOP_B: ["BARREN"]})
    ship = parked(game)
    await stay(ship, game, 24 * 3600, limit=3000)
    assert game.waypoint == STOP_B
    assert game.ops == ["get_ship", "navigate", "get_waypoint"]
    assert "waiting for new orders" in ship.store.get_status("SHIP-1")["message"]


async def test_restart_while_parked_does_not_move_the_ship():
    game = Station(SHOP, {STOP_B: ["MARKETPLACE"]}, waypoint=STOP_B)
    await stay(parked(game), game, 60)
    assert "navigate" not in game.ops and "orbit" not in game.ops


async def test_buys_fuel_only_when_the_trip_needs_it():
    game = Station(SHOP, {STOP_B: ["MARKETPLACE"]}, fuel=90)
    ship = parked(game)
    await stay(ship, game, 900)
    assert game.waypoint == STOP_B
    assert game.ops.count("refuel") == 1
    assert ship.flight_mode_override is None


async def test_drifts_when_it_cannot_refuel():
    game = Station(SHOP, {STOP_B: ["MARKETPLACE"]}, fuel=90)
    game.sells_fuel = False
    ship = parked(game)
    await stay(ship, game, 900)
    assert game.waypoint == STOP_B
    assert game.mode == "DRIFT"
    assert game.ops.count("refuel") == 1


async def test_busy_ship_or_credits_are_tried_again_without_drifting():
    game = Station(SHOP, {STOP_B: ["MARKETPLACE"]}, fuel=90)
    game.failures["refuel"] = [(False, ApiError(409, ErrorCode.RESOURCE_LOCKED, "locked"))]
    ship = parked(game)
    await stay(ship, game, 900)
    assert game.ops.count("refuel") == 2
    assert not hasattr(game, "mode")


async def test_ship_moved_by_hand_goes_back():
    game = Station({STOP_A: {}, **SHOP}, {STOP_B: ["MARKETPLACE"]}, waypoint=STOP_B)
    ship = parked(game)
    await stay(ship, game, 60)
    game.waypoint = STOP_A
    await stay(ship, game, 1200)
    assert game.waypoint == STOP_B
    assert ship.visit.market_at > 1000


async def test_market_with_nothing_to_show_is_not_read_in_a_loop():
    game = Station({STOP_B: {}}, {STOP_B: ["MARKETPLACE"]}, waypoint=STOP_B)
    await stay(parked(game), game, 3600)
    assert 12 <= game.ops.count("get_market") <= 13


async def test_refused_reading_waits_for_the_next_check():
    game = Station(SHOP, {STOP_B: ["MARKETPLACE"]}, waypoint=STOP_B)
    game.failures["get_market"] = [(False, ApiError(404, ErrorCode.MARKET_NOT_FOUND, "no market"))]
    ship = parked(game)
    await stay(ship, game, 299)
    assert game.ops.count("get_market") == 1
    await stay(ship, game, 60)
    assert game.ops.count("get_market") == 2
    assert game.ops.count("get_ship") == 1


async def test_place_charted_while_the_ship_waits_starts_the_price_checks():
    game = Station(SHOP, {STOP_B: ["UNCHARTED"]}, waypoint=STOP_B)
    ship = parked(game)
    await stay(ship, game, 600)
    assert "get_market" not in game.ops
    game.traits[STOP_B] = ["MARKETPLACE"]
    await stay(ship, game, 600)
    assert "get_market" in game.ops


async def test_fleet_runs_park_orders():
    game = Station({}, {})
    store = Store(":memory:")
    fleet = Fleet(None, game, store, SurveyStore(store.connection), PriceCache(store.connection))
    assert isinstance(fleet._behavior(orders()), ParkedShip)
