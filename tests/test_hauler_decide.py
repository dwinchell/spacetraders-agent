import pytest
from helpers import DROP, FIELD, MARKET, contract, facts, haul_spec, market, ship_spec, siphon_spec, spec, survey_spec

from spacetraders_agent.api.models import Cargo
from spacetraders_agent.behaviors import hauler, miner
from spacetraders_agent.behaviors.base import Phase, VisitState
from spacetraders_agent.loading import Berth

# -- the hauler ----------------------------------------------------------------


def d(f, s=None, visit=None, c=None, waited=0.0):
    s = s or haul_spec()
    if c is not None:
        s = haul_spec(**{**s.model_dump(exclude={"contract"}), "contract": {"contract_id": c.id}})
    return hauler.decide(f, s, visit or VisitState(), c, "CRUISE", waited)


def test_loads_in_orbit():
    assert d(facts(status="DOCKED")).action == "orbit"
    assert d(facts()).action == "load"
    assert d(facts(cargo={"IRON_ORE": 26})).action == "load"  # leaves at ceil(30 * 0.9) = 27


@pytest.mark.parametrize(
    ("units", "waited", "action"), [(27, 0, "navigate"), (5, 599, "load"), (5, 600, "navigate"), (0, 9999, "load")]
)
def test_leaves_when_full_or_when_the_wait_is_over(units, waited, action):
    cargo = {"IRON_ORE": units} if units else {}
    step = d(facts(cargo=cargo), haul_spec(max_wait_minutes=10), waited=waited)
    assert step.action == action
    if action == "navigate":
        assert step.args == {"waypoint": MARKET}


def test_contract_goods_go_to_their_destination_first():
    step = d(facts(cargo={"IRON_ORE": 20, "COPPER_ORE": 10}), c=contract())
    assert (step.action, step.args) == ("navigate", {"waypoint": DROP})


def test_leaves_early_with_everything_the_contract_still_needs():
    assert d(facts(cargo={"COPPER_ORE": 4}), c=contract(20, 16)).args == {"waypoint": DROP}
    assert d(facts(cargo={"COPPER_ORE": 3}), c=contract(20, 16)).action == "load"


def test_after_a_delivery_it_sells_what_is_left_or_goes_back():
    done = contract(20, 20, done=True)
    assert d(facts(waypoint=DROP, cargo={"IRON_ORE": 3}), c=done).args == {"waypoint": MARKET}
    assert d(facts(waypoint=DROP), c=done).args == {"waypoint": FIELD}
    assert d(facts(waypoint=DROP, fuel=(100, 400)), c=done).args == {"waypoint": MARKET}  # to refuel


def test_does_not_wait_at_a_market_that_has_no_fuel():
    f = facts(waypoint=MARKET, fuel=(100, 400))
    assert d(f, visit=VisitState(market=market({"IRON_ORE": 10}))).args == {"waypoint": FIELD}


def test_contract_goods_still_aboard_at_the_market_are_delivered_next():
    visit = VisitState(market=market({"COPPER_ORE": 10}))
    assert d(facts(waypoint=MARKET, cargo={"COPPER_ORE": 5}), visit=visit, c=contract()).args == {"waypoint": DROP}


def test_a_ship_without_a_hold_halts():
    assert d(facts(capacity=0)).action == "halt"


# -- the ships that load it ----------------------------------------------------


def station(**overrides):
    return spec(**{"sell_market": None, "transfer_to_hauler": True, **overrides})


def berth(aboard=0, capacity=40, goods=()):
    cargo = Cargo.model_validate(
        {"capacity": capacity, "units": aboard, "inventory": [{"symbol": "IRON_ORE", "units": aboard}]}
    )
    return Berth("SHIP-9", FIELD, cargo, frozenset(goods))


def m(f, berths=(), surveying=None, active=0, **overrides):
    orders = ship_spec(mine=station(**overrides), survey=surveying)
    return miner.decide(f, orders, VisitState(), None, active, None, "CRUISE", berths)


def test_transfers_whatever_it_has_as_soon_as_a_hauler_is_there():
    step = m(facts(cargo={"IRON_ORE": 4}), [berth()])
    assert step.action == "transfer"
    assert step.args == {"symbol": "IRON_ORE", "units": 4, "to": "SHIP-9", "to_hold": "4/40"}


def test_transfers_only_what_fits():
    assert m(facts(cargo={"IRON_ORE": 20}), [berth(aboard=33)]).args["units"] == 7


def test_transfers_only_goods_the_hauler_takes():
    f = facts(cargo={"IRON_ORE": 20, "COPPER_ORE": 5})
    assert m(f, [berth(goods=["COPPER_ORE"])]).args["symbol"] == "COPPER_ORE"
    assert m(facts(cargo={"IRON_ORE": 5}), [berth(goods=["COPPER_ORE"])]).action == "extract"
    step = m(facts(cargo={"IRON_ORE": 27}), [berth(goods=["COPPER_ORE"])])
    assert step.action == "await_hauler" and "does not take IRON_ORE" in step.reason


def test_unwanted_goods_are_dropped_not_transferred():
    assert m(facts(cargo={"QUARTZ_SAND": 4}), [berth()]).action == "jettison"


def test_never_leaves_for_a_market():
    assert m(facts(cargo={"IRON_ORE": 20})).action == "extract"
    step = m(facts(cargo={"IRON_ORE": 27}))
    assert (step.action, step.phase) == ("await_hauler", Phase.WAIT_FOR_HAULER)
    assert m(facts(waypoint=MARKET, cargo={"IRON_ORE": 30})).args == {"waypoint": FIELD}


def test_surveys_while_full_when_ordered_to():
    f = facts(cargo={"IRON_ORE": 27}, mounts=("MOUNT_MINING_LASER_I", "MOUNT_SURVEYOR_I"))
    assert m(f, surveying=survey_spec()).action == "survey"
    assert m(f, surveying=survey_spec(max_active_surveys=2), active=2).action == "await_hauler"


def test_goes_into_orbit_to_transfer():
    assert m(facts(status="DOCKED", cargo={"IRON_ORE": 4}), [berth()]).action == "orbit"


def test_a_ship_that_sells_for_itself_ignores_haulers():
    orders = ship_spec(mine=spec())
    step = miner.decide(facts(cargo={"IRON_ORE": 27}), orders, VisitState(), None, 0, None, "CRUISE", [berth()])
    assert step.args == {"waypoint": MARKET}


def test_siphoners_transfer_too():
    orders = ship_spec(siphon=siphon_spec(waypoint=FIELD, sell_market=None, transfer_to_hauler=True))
    f = facts(cargo={"HYDROCARBON": 6}, mounts=("MOUNT_GAS_SIPHON_I",), modules=("MODULE_GAS_PROCESSOR_I",))
    assert miner.decide(f, orders, VisitState(), None, 0, None, "CRUISE", [berth()]).action == "transfer"
