from dataclasses import replace
from datetime import datetime, timezone

import pytest
from helpers import facts

from spacetraders_agent.api.models import Market, Waypoint
from spacetraders_agent.behaviors.base import Phase
from spacetraders_agent.behaviors.explorer import ExplorerVisit, Known, decide, lessons
from spacetraders_agent.orders.models import ExploreSpec
from spacetraders_agent.prices import MarketSummary
from spacetraders_agent.starmap import StarMap
from spacetraders_agent.state.store import Store

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
A, B, C, GATE = "X1-AB12-A1", "X1-AB12-B2", "X1-AB12-C3", "X1-AB12-G9"
OTHER_GATE = "X1-ZZ9-G1"
UNSEEN = MarketSummary(age=None, sells_fuel=False)
FUEL = MarketSummary(age=60, sells_fuel=True)


def wp(symbol, x=0, y=0, *traits, kind="PLANET", building=False):
    return Waypoint(
        symbol=symbol,
        type=kind,
        x=x,
        y=y,
        traits=[{"symbol": t} for t in traits],
        is_under_construction=building,
    )


def known(*places, markets=None, shipyards=None, other=(), links=None, **more):
    """The map after listing X1-AB12, and X1-ZZ9 when ``other`` places are given."""
    starmap = StarMap(Store(":memory:").connection)
    starmap.record_system("X1-AB12", "RED_STAR", 0, 0, places, NOW)
    if other:
        starmap.record_system("X1-ZZ9", "RED_STAR", 9, 9, other, NOW)
    for gate, to in (links or {}).items():
        starmap.record_gate(gate, to, NOW)
    return Known(
        starmap, markets or {}, shipyards or {}, now=0.0, wall_ts=NOW.timestamp(), start_system="X1-AB12", **more
    )


def explore(**parts):
    return ExploreSpec.model_validate(parts or {"currentSystem": {}})


def step_of(ship, spec, world, visit=None, **options):
    return decide(ship, spec, visit or ExplorerVisit(), world, **options).step


def test_waits_for_arrival():
    ship = replace(facts(A), nav_status="IN_TRANSIT", arrival_at=50.0, destination=B)
    plan = decide(ship, explore(), ExplorerVisit(), known(wp(A)))
    assert (plan.step.action, plan.step.not_before, plan.place) == ("wait", 50.0, B)


def test_lists_the_system_first_and_waits_while_another_ship_does():
    world = Known(StarMap(Store(":memory:").connection), {}, {}, now=10.0, wall_ts=0.0)
    plan = decide(facts(A), explore(), ExplorerVisit(), world)
    assert (plan.step.action, plan.reading) == ("list_system", "X1-AB12")
    step = step_of(facts(A), explore(), replace(world, being_read=frozenset({"X1-AB12"})))
    assert step.action == "wait" and step.not_before > 10.0


def test_reads_public_facts_from_afar_before_flying():
    world = known(wp(A), wp(B, 5, 0, "MARKETPLACE"), wp(C, 9, 0, "UNCHARTED"))
    step = step_of(facts(A), explore(), world)
    assert (step.action, step.args) == ("read_market", {"waypoint": B})


def test_charts_before_reading_what_the_place_has():
    place = wp(A, 0, 0, "UNCHARTED", kind="JUMP_GATE")
    assert lessons(known(place).map.place(A), explore(), known(place)) == ["chart", "get_jump_gate"]
    assert step_of(facts(A), explore(), known(place)).action == "chart"


def test_reads_the_market_and_shipyard_it_is_at():
    world = known(wp(A, 0, 0, "MARKETPLACE", "SHIPYARD"), markets={A: UNSEEN}, shipyards={A: None})
    assert step_of(facts(A, status="DOCKED"), explore(), world).action == "get_market"
    world = replace(world, markets={A: MarketSummary(age=60, sells_fuel=False)})
    assert step_of(facts(A), explore(), world).action == "get_shipyard"


def test_goes_to_the_nearest_place_and_settles_ties_by_the_visit_order():
    places = [wp(A), wp(B, 10, 0, "UNCHARTED"), wp(C, 0, 10, "MARKETPLACE"), wp("X1-AB12-D4", 90, 0, "UNCHARTED")]
    world = known(*places, markets={C: UNSEEN})
    plan = decide(facts(A), explore(), ExplorerVisit(), world)
    assert (plan.step.action, plan.step.args["waypoint"], plan.place) == ("navigate", B, B)
    markets_first = explore(currentSystem={"visit": ["MARKETPLACE", "UNCHARTED"]})
    assert step_of(facts(A), markets_first, world).args["waypoint"] == C


def test_leaves_places_that_other_explorers_claimed():
    world = known(wp(A), wp(B, 5, 0, "UNCHARTED"), wp(C, 90, 0, "UNCHARTED"), claimed=frozenset({B}))
    assert step_of(facts(A), explore(), world).args["waypoint"] == C
    step = step_of(facts(A), explore(), replace(world, claimed=frozenset({B, C})))
    assert step.action == "idle" and "other ships" in step.reason


def test_keeps_the_place_it_chose():
    world = known(wp(A), wp(B, 5, 0, "UNCHARTED"), wp(C, 90, 0, "UNCHARTED"), own_place=C)
    assert step_of(facts(A), explore(), world).args["waypoint"] == C


def test_visits_only_what_the_orders_name():
    world = known(wp(A), wp(B, 5, 0, "UNCHARTED"), wp(C, 90, 0, "SHIPYARD"), shipyards={C: None})
    step = step_of(facts(A), explore(currentSystem={"visit": ["SHIPYARD"]}), world)
    assert step.args["waypoint"] == C
    # An uncharted place with unknown traits has nothing to offer a ship that must not chart.
    no_charts = explore(currentSystem={"chart": False, "visit": ["UNCHARTED"]})
    assert step_of(facts(A), no_charts, world).action == "idle"


@pytest.mark.parametrize(
    "mounts, scan, cooldown, action",
    [
        (["MOUNT_SENSOR_ARRAY_I"], True, 0.0, "scan_waypoints"),
        (["MOUNT_SENSOR_ARRAY_I"], False, 0.0, "navigate"),
        (["MOUNT_SENSOR_ARRAY_I"], True, 99.0, "navigate"),  # do not wait for the cooldown
        ([], True, 0.0, "navigate"),
    ],
)
def test_scans_only_with_a_sensor_array_that_is_ready(mounts, scan, cooldown, action):
    world = known(wp(A), wp(B, 5, 0, "UNCHARTED"))
    ship = facts(A, mounts=mounts, cooldown_ready_at=cooldown)
    assert step_of(ship, explore(currentSystem={"scan": scan}), world).action == action


def test_scans_once_per_place():
    world = known(wp(A), wp(B, 5, 0, "UNCHARTED"), refused={("scan_waypoints", A)})
    assert step_of(facts(A, mounts=["MOUNT_SENSOR_ARRAY_I"]), explore(), world).action == "navigate"


def test_refuels_when_low_at_a_place_that_sells_fuel():
    world = known(wp(A, 0, 0, "MARKETPLACE"), wp(B, 5, 0, "UNCHARTED"), markets={A: FUEL})
    assert step_of(facts(A, fuel=(100, 400)), explore(), world).action == "dock"
    assert step_of(facts(A, status="DOCKED", fuel=(100, 400)), explore(), world).action == "refuel"
    assert step_of(facts(A, fuel=(300, 400)), explore(), world).action == "navigate"
    # After a flight the server refused, any missing fuel counts.
    assert step_of(facts(A, fuel=(300, 400)), explore(), world, drifting=True).action == "dock"


def test_detours_to_fuel_when_the_flight_would_leave_too_little():
    world = known(wp(A), wp(B, 100, 0, "UNCHARTED"), wp(C, 20, 0, "MARKETPLACE"), markets={C: FUEL})
    # 100 to B and 80 back to the fuel at C.
    assert step_of(facts(A, fuel=(180, 400)), explore(), world).args["waypoint"] == B
    plan = decide(facts(A, fuel=(179, 400)), explore(), ExplorerVisit(), world)
    assert (plan.step.args["waypoint"], plan.step.phase, plan.place) == (C, Phase.GO_TO_FUEL, B)
    # C cannot be reached either: drift.
    step = step_of(facts(A, fuel=(10, 400)), explore(), world)
    assert (step.action, step.args) == ("set_flight_mode", {"mode": "DRIFT"})


def test_last_unit_of_fuel_is_for_reaching_more():
    world = known(wp(A), wp(B, 100, 0, "UNCHARTED"), wp(C, 20, 0, "MARKETPLACE"), markets={C: FUEL})
    assert step_of(facts(A, fuel=(1, 400), flight_mode="DRIFT"), explore(), world).args["waypoint"] == C
    step = step_of(facts(A, fuel=(0, 400)), explore(), world)
    assert step.action == "idle" and "out of fuel" in step.reason


def test_a_ship_without_a_tank_just_flies():
    world = known(wp(A), wp(B, 5000, 0, "UNCHARTED"))
    assert step_of(facts(A, fuel=(0, 0)), explore(), world).action == "navigate"


def test_rests_when_everything_is_seen_and_revisits_only_when_asked():
    world = known(wp(A), wp(B, 5, 0, "MARKETPLACE"), markets={B: MarketSummary(age=7200, sells_fuel=False)})
    step = step_of(facts(A), explore(), world)
    assert (step.action, step.reason) == ("idle", "nothing left to explore in X1-AB12")
    again = explore(currentSystem={"revisitPricesAfterMinutes": 60})
    assert step_of(facts(A), again, world).args["waypoint"] == B
    assert step_of(facts(B), again, world).action == "get_market"
    assert step_of(facts(A), explore(currentSystem={"revisitPricesAfterMinutes": 180}), world).action == "idle"


# -- new systems -----------------------------------------------------------------

ONWARD = {"newSystems": {"maxJumpCost": 5000}}


def at_gate(building=False, there=("UNCHARTED",), **more):
    return known(
        wp(A),
        wp(GATE, 50, 0, kind="JUMP_GATE", building=building),
        other=[wp(OTHER_GATE, 0, 0, *there, kind="JUMP_GATE")],
        links={GATE: [OTHER_GATE], **more.pop("links", {})},
        **more,
    )


def market_with(antimatter):
    good = {"symbol": "ANTIMATTER", "type": "EXCHANGE", "tradeVolume": 10, "supply": "HIGH", "sellPrice": 1}
    goods = [] if antimatter is None else [{**good, "purchasePrice": antimatter}]
    return ExplorerVisit(market=Market.model_validate({"symbol": GATE, "tradeGoods": goods}))


def test_flies_to_the_gate_checks_the_price_and_jumps():
    plan = decide(facts(A), explore(**ONWARD), ExplorerVisit(), at_gate())
    assert (plan.step.args["waypoint"], plan.step.phase, plan.system) == (GATE, Phase.GO_TO_GATE, "X1-ZZ9")
    assert step_of(facts(GATE), explore(**ONWARD), at_gate()).action == "get_market"
    step = step_of(facts(GATE), explore(**ONWARD), at_gate(), market_with(5000))
    assert (step.action, step.args["gate"]) == ("jump", OTHER_GATE)
    assert step_of(facts(GATE, status="DOCKED"), explore(**ONWARD), at_gate(), market_with(5000)).action == "orbit"


@pytest.mark.parametrize("price, reason", [(5001, "over the limit of 5000"), (None, "cannot see what a jump")])
def test_does_not_jump_over_the_limit_or_at_an_unknown_price(price, reason):
    step = step_of(facts(GATE), explore(**ONWARD), at_gate(), market_with(price))
    assert step.action == "idle" and reason in step.reason


def test_waits_for_the_cooldown_before_looking_at_the_price():
    step = step_of(facts(GATE, cooldown_ready_at=80.0), explore(**ONWARD), at_gate())
    assert (step.action, step.not_before) == ("wait", 80.0)


def test_does_not_jump_where_no_ship_is_needed():
    # A charted gate and its links are public, so there is nothing to go there for.
    world = at_gate(there=(), links={OTHER_GATE: [GATE]})
    step = step_of(facts(GATE), explore(**ONWARD), world)
    assert step.action == "idle" and "no unexplored system left within 3 jumps" in step.reason


def test_unfinished_gate_keeps_the_ship_in_its_system():
    step = step_of(facts(A), explore(**ONWARD), at_gate(building=True, links={OTHER_GATE: []}))
    assert step.action == "idle" and "under construction" in step.reason


def test_finishes_the_current_system_before_leaving():
    world = at_gate()
    world.map.record_places([wp(B, -40, 0, "UNCHARTED")], NOW)
    assert step_of(facts(A), explore(currentSystem={}, **ONWARD), world).args["waypoint"] == B
    assert step_of(facts(A), explore(**ONWARD), world).args["waypoint"] == GATE


def test_leaves_systems_that_other_explorers_claimed():
    world = at_gate(claimed_systems=frozenset({"X1-ZZ9"}))
    assert step_of(facts(A), explore(**ONWARD), world).action == "idle"


def test_fills_the_tank_before_a_jump():
    world = at_gate(markets={B: FUEL})
    world.map.record_places([wp(B, 60, 0, "MARKETPLACE")], NOW)
    step = step_of(facts(GATE, fuel=(100, 400)), explore(**ONWARD), world)
    assert (step.action, step.args["waypoint"]) == ("navigate", B)
    assert step_of(facts(GATE, fuel=(390, 400)), explore(**ONWARD), world).action == "get_market"


def test_asks_for_headquarters_when_no_start_system_is_given():
    assert step_of(facts(A), explore(**ONWARD), replace(at_gate(), start_system=None)).action == "get_player"
