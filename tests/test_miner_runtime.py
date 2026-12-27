"""Drive the Miner against a scripted scheduler to check task wiring and error handling."""

from datetime import datetime, timezone

from helpers import FIELD, GAS_GIANT, MARKET, REFINERY, orders

from spacetraders_agent.api.errors import ApiError, CooldownError, ErrorCode, SurveyError, TaskExpired
from spacetraders_agent.behaviors.miner import Miner, Phase
from spacetraders_agent.state.store import Store
from spacetraders_agent.surveys import SurveyStore

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)


def nav(waypoint, status="IN_ORBIT"):
    return {
        "systemSymbol": "X1-AB12",
        "waypointSymbol": waypoint,
        "status": status,
        "flightMode": "CRUISE",
        "route": {
            "destination": {"symbol": waypoint},
            "origin": {"symbol": waypoint},
            "departureTime": "2026-12-24T11:00:00Z",
            "arrival": "2026-12-24T11:00:00Z",
        },
    }


def ship(waypoint=FIELD, status="IN_ORBIT", cargo=None):
    inv = [{"symbol": s, "units": u} for s, u in (cargo or {}).items()]
    return {
        "symbol": "SHIP-1",
        "nav": nav(waypoint, status),
        "cargo": {"capacity": 30, "units": sum(i["units"] for i in inv), "inventory": inv},
        "fuel": {"current": 400, "capacity": 400},
        "cooldown": {"shipSymbol": "SHIP-1", "totalSeconds": 0, "remainingSeconds": 0},
        "mounts": [{"symbol": "MOUNT_MINING_LASER_I"}],
    }


class ScriptedScheduler:
    def __init__(self, script):
        self.script = list(script)
        self.tasks = []

    async def submit(self, task):
        self.tasks.append(task)
        op, result = self.script.pop(0)
        assert task.op == op, f"expected {op}, got {task.op}"
        if isinstance(result, Exception):
            raise result
        return result


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make_miner(script, store=None, mine=True, survey=None, siphon=None, **mine_overrides):
    clock = FakeClock()
    store = store or Store(":memory:")
    sched = ScriptedScheduler(script)
    miner = Miner(
        orders(mine=mine, survey=survey, siphon=siphon, **mine_overrides),
        sched,
        store,
        SurveyStore(store.connection),
        clock=clock,
        wall_clock=lambda: NOW,
        error_backoff=0,
        idle_seconds=0,
    )
    return miner, sched, store, clock


async def test_extract_applies_cargo_and_cooldown():
    extract_resp = {
        "cooldown": {"shipSymbol": "SHIP-1", "totalSeconds": 70, "remainingSeconds": 70},
        "extraction": {"shipSymbol": "SHIP-1", "yield": {"symbol": "IRON_ORE", "units": 6}},
        "cargo": {"capacity": 30, "units": 6, "inventory": [{"symbol": "IRON_ORE", "units": 6}]},
        "events": [],
    }
    miner, sched, store, clock = make_miner([("get_ship", ship()), ("extract", extract_resp)])
    await miner.resync()
    step = await miner.step_once()
    assert step.action == "extract"
    assert miner.facts.cargo.units == 6
    assert miner.facts.cooldown_ready_at == clock.t + 70.5
    assert store.events(kind="extract")[0]["data"] == {"symbol": "IRON_ORE", "units": 6, "survey": None}
    assert store.get_status("SHIP-1")["phase"] == Phase.EXTRACT.value


async def test_next_extract_is_submitted_with_not_before():
    extract_resp = {
        "cooldown": {"shipSymbol": "SHIP-1", "totalSeconds": 70, "remainingSeconds": 70},
        "extraction": {"shipSymbol": "SHIP-1", "yield": {"symbol": "IRON_ORE", "units": 6}},
        "cargo": {"capacity": 30, "units": 6, "inventory": [{"symbol": "IRON_ORE", "units": 6}]},
        "events": [],
    }
    miner, sched, _, clock = make_miner([("get_ship", ship()), ("extract", extract_resp), ("extract", extract_resp)])
    await miner.resync()
    await miner.step_once()
    await miner.step_once()
    assert sched.tasks[2].not_before == clock.t + 70.5


async def test_cooldown_error_reschedules_without_resync():
    err = CooldownError(409, 4000, "cooldown", {"cooldown": {"remainingSeconds": 30}})
    miner, sched, _, clock = make_miner([("get_ship", ship()), ("extract", err)])
    await miner.resync()
    await miner.step_once()
    assert miner.facts.cooldown_ready_at == clock.t + 30.5
    assert len(sched.tasks) == 2


async def test_not_sold_marks_good_unsellable():
    market = {
        "symbol": MARKET,
        "tradeGoods": [
            {"symbol": "IRON_ORE", "type": "IMPORT", "tradeVolume": 50, "supply": "HIGH", "purchasePrice": 9, "sellPrice": 7}
        ],
    }
    err = ApiError(400, ErrorCode.MARKET_NOT_SOLD, "not sold")
    miner, sched, _, _ = make_miner(
        [("get_ship", ship(waypoint=MARKET, status="DOCKED", cargo={"IRON_ORE": 27})), ("get_market", market), ("sell", err)]
    )
    await miner.resync()
    await miner.step_once()  # get_market
    await miner.step_once()  # sell fails
    assert "IRON_ORE" in miner.visit.unsellable


async def test_contract_is_loaded_and_delivery_updates_it():
    contract = {
        "id": "c-1",
        "factionSymbol": "COSMIC",
        "type": "PROCUREMENT",
        "accepted": True,
        "fulfilled": False,
        "terms": {
            "deadline": "2030-01-01T00:00:00Z",
            "deliver": [
                {"tradeSymbol": "IRON_ORE", "destinationSymbol": MARKET, "unitsRequired": 20, "unitsFulfilled": 0}
            ],
        },
    }
    delivered = {**contract, "terms": {**contract["terms"], "deliver": [{**contract["terms"]["deliver"][0], "unitsFulfilled": 20}]}}
    miner, sched, store, _ = make_miner(
        [
            ("get_ship", ship(waypoint=MARKET, status="DOCKED", cargo={"IRON_ORE": 27})),
            ("get_contract", contract),
            ("deliver_contract", {"contract": delivered, "cargo": {"capacity": 30, "units": 7, "inventory": [{"symbol": "IRON_ORE", "units": 7}]}}),
            ("fulfill_contract", {"contract": {**delivered, "fulfilled": True}, "agent": {}}),
        ],
        contract={"contractId": "c-1"},
    )
    await miner.resync()
    step = await miner.step_once()
    assert step.action == "deliver"
    assert sched.tasks[-1].body == {"shipSymbol": "SHIP-1", "tradeSymbol": "IRON_ORE", "units": 20}
    assert miner.facts.cargo.units == 7
    step = await miner.step_once()
    assert step.action == "fulfill"
    assert miner.contract.fulfilled
    assert store.events(kind="fulfill")


# -- surveys shared between ships ----------------------------------------------

SURVEY = {
    "signature": "SIG-ABCDEF12",
    "symbol": FIELD,
    "deposits": [{"symbol": "IRON_ORE"}, {"symbol": "IRON_ORE"}, {"symbol": "QUARTZ_SAND"}],
    "expiration": "2026-12-24T13:00:00Z",
    "size": "MODERATE",
}
SURVEYOR_SHIP = {**ship(), "symbol": "SHIP-1", "mounts": [{"symbol": "MOUNT_SURVEYOR_I"}]}
COOLDOWN = {"shipSymbol": "SHIP-1", "totalSeconds": 70, "remainingSeconds": 70}


async def test_survey_only_ship_stores_surveys_and_logs_what_it_found(caplog):
    caplog.set_level("INFO")
    miner, sched, store, _ = make_miner(
        [("get_ship", SURVEYOR_SHIP), ("survey", {"cooldown": COOLDOWN, "surveys": [SURVEY]})],
        mine=False,
        survey={"waypoint": FIELD},
    )
    await miner.resync()
    step = await miner.step_once()
    assert step.action == "survey"
    stored = SurveyStore(store.connection).entries(FIELD)
    assert [s.signature for s in stored] == ["SIG-ABCDEF12"]
    assert stored[0].surveyed_by == "SHIP-1"
    line = next(r.getMessage() for r in caplog.records if " survey at " in r.getMessage())
    assert "1 found [MODERATE IRON_ORE 2, QUARTZ_SAND 1]" in line
    assert "cooldown 70s" in line and "(timeout 120s)" in line


async def test_survey_only_ship_rests_when_the_store_is_full():
    store = Store(":memory:")
    SurveyStore(store.connection).add([SURVEY], surveyed_by="SHIP-9")
    miner, sched, _, _ = make_miner(
        [("get_ship", SURVEYOR_SHIP)], store=store, mine=False, survey={"waypoint": FIELD, "maxActiveSurveys": 1}
    )
    await miner.resync()
    step = await miner.step_once()
    assert step.action == "idle"
    assert len(sched.tasks) == 1


async def test_miner_uses_another_ships_survey_and_records_the_yield(caplog):
    caplog.set_level("INFO")
    store = Store(":memory:")
    SurveyStore(store.connection).add([SURVEY], surveyed_by="SHIP-2")
    resp = {
        "cooldown": COOLDOWN,
        "extraction": {"shipSymbol": "SHIP-1", "yield": {"symbol": "IRON_ORE", "units": 9}},
        "cargo": {"capacity": 30, "units": 9, "inventory": [{"symbol": "IRON_ORE", "units": 9}]},
    }
    miner, sched, _, _ = make_miner([("get_ship", ship()), ("extract_survey", resp)], store=store)
    await miner.resync()
    step = await miner.step_once()
    assert step.action == "extract_survey"
    assert sched.tasks[-1].body == SURVEY
    stored = SurveyStore(store.connection).entries(FIELD)[0]
    assert (stored.uses, stored.units_mined) == (1, 9)
    line = next(r.getMessage() for r in caplog.records if " extract_survey " in r.getMessage())
    assert "IRON_ORE 9 with survey SIG-ABCD, hold 9/30; cooldown 70s" in line


async def test_exhausted_survey_is_retired():
    store = Store(":memory:")
    SurveyStore(store.connection).add([SURVEY])
    err = SurveyError(409, ErrorCode.SURVEY_EXHAUSTED, "exhausted")
    miner, _, _, _ = make_miner([("get_ship", ship()), ("extract_survey", err)], store=store)
    await miner.resync()
    await miner.step_once()
    stored = SurveyStore(store.connection).entries(FIELD, include_retired=True)[0]
    assert stored.status == "exhausted"


async def test_timed_out_task_is_decided_again_without_resync():
    miner, sched, _, _ = make_miner([("get_ship", ship()), ("extract", TaskExpired("late"))])
    await miner.resync()
    await miner.step_once()
    assert len(sched.tasks) == 2
    assert sched.tasks[-1].expires == 1000.0 + 120


# -- sell logging and profit -----------------------------------------------------


def sell_resp(units, price, credits):
    return {
        "agent": {"credits": credits},
        "cargo": {"capacity": 30, "units": 0, "inventory": []},
        "transaction": {"tradeSymbol": "IRON_ORE", "units": units, "pricePerUnit": price, "totalPrice": units * price},
    }


async def test_sell_logs_price_and_profit_using_last_trips_fuel_cost(caplog):
    caplog.set_level("INFO")
    m = {
        "symbol": MARKET,
        "tradeGoods": [
            {"symbol": "IRON_ORE", "type": "IMPORT", "tradeVolume": 50, "supply": "HIGH", "purchasePrice": 9, "sellPrice": 45}
        ],
    }
    miner, _, store, _ = make_miner(
        [
            ("get_ship", ship(waypoint=MARKET, status="DOCKED", cargo={"IRON_ORE": 10})),
            ("get_market", m),
            ("sell", sell_resp(10, 45, 5450)),
        ]
    )
    miner.cost_per_unit = 6.0
    await miner.resync()
    await miner.step_once()
    await miner.step_once()
    line = next(r.getMessage() for r in caplog.records if " sell " in r.getMessage())
    assert "IRON_ORE 10 @ 45 = 450 cr, profit 390 (fuel cost 60); credits 5450" in line
    assert store.events(kind="sell")[0]["data"]["profit"] == 390


async def test_cycle_summary_sets_next_trips_cost_per_unit(caplog):
    caplog.set_level("INFO")
    miner, _, store, _ = make_miner([("get_ship", ship(waypoint=MARKET))])
    await miner.resync()
    miner.cycle_credits, miner.cycle_units_sold, miner.cycle_fuel_cost = 900, 20, 120
    miner._finish_cycle()
    assert miner.cost_per_unit == 6.0
    assert "cycle 1: sold 20 units for 900 cr, fuel 120 cr, profit 780 cr" in caplog.text
    assert store.events(kind="cycle")[0]["data"]["profit"] == 780


# -- siphoning -------------------------------------------------------------------


async def test_siphon_trip_from_gas_giant_to_refinery_and_back(caplog):
    """A whole trip: siphon, drop the unwanted gas, sell the rest at the refinery, refuel, return."""
    caplog.set_level("INFO")

    def cargo(**goods):
        inv = [{"symbol": s, "units": u} for s, u in goods.items()]
        return {"capacity": 30, "units": sum(goods.values()), "inventory": inv}

    def siphoned(symbol, units, hold):
        return {
            "cooldown": COOLDOWN,
            "siphon": {"shipSymbol": "SHIP-1", "yield": {"symbol": symbol, "units": units}},
            "cargo": hold,
            "events": [],
        }

    def arrive(waypoint, fuel):
        return {"nav": nav(waypoint), "fuel": {"current": fuel, "capacity": 400}}

    refinery = {
        "symbol": REFINERY,
        "tradeGoods": [
            {"symbol": "HYDROCARBON", "type": "IMPORT", "tradeVolume": 60, "supply": "SCARCE", "purchasePrice": 60, "sellPrice": 30},
            {"symbol": "FUEL", "type": "EXPORT", "tradeVolume": 180, "supply": "HIGH", "purchasePrice": 70, "sellPrice": 60},
        ],
    }
    sale = {
        "agent": {"credits": 5810},
        "cargo": cargo(),
        "transaction": {"tradeSymbol": "HYDROCARBON", "units": 27, "pricePerUnit": 30, "totalPrice": 810},
    }
    fueled = {
        "fuel": {"current": 400, "capacity": 400},
        "transaction": {"tradeSymbol": "FUEL", "units": 3, "pricePerUnit": 70, "totalPrice": 210},
    }
    start = {
        **ship(waypoint=GAS_GIANT),
        "mounts": [{"symbol": "MOUNT_GAS_SIPHON_I"}],
        "modules": [{"symbol": "MODULE_GAS_PROCESSOR_I"}, {"symbol": "MODULE_CARGO_HOLD_I"}],
    }
    miner, sched, store, clock = make_miner(
        [
            ("get_ship", start),
            ("siphon", siphoned("LIQUID_NITROGEN", 4, cargo(LIQUID_NITROGEN=4))),
            ("jettison", {"cargo": cargo()}),
            ("siphon", siphoned("HYDROCARBON", 27, cargo(HYDROCARBON=27))),
            ("navigate", arrive(REFINERY, 150)),
            ("dock", {"nav": nav(REFINERY, "DOCKED")}),
            ("get_market", refinery),
            ("sell", sale),
            ("refuel", fueled),
            ("orbit", {"nav": nav(REFINERY)}),
            ("navigate", arrive(GAS_GIANT, 300)),
        ],
        mine=False,
        siphon={"waypoint": GAS_GIANT, "sellMarket": REFINERY, "keep": ["HYDROCARBON"]},
    )
    await miner.resync()
    while sched.script:
        await miner.step_once()

    first, second = [t for t in sched.tasks if t.op == "siphon"]
    assert (first.method, first.path, first.body) == ("POST", "/my/ships/SHIP-1/siphon", None)
    assert second.not_before == clock.t + 70.5
    sold = next(t for t in sched.tasks if t.op == "sell")
    assert sold.body == {"symbol": "HYDROCARBON", "units": 27}
    assert [e["data"]["units"] for e in store.events(kind="siphon")] == [27, 4]  # newest first
    lines = [r.getMessage() for r in caplog.records]
    assert any(
        f"siphon at {GAS_GIANT}: HYDROCARBON 27, hold 27/30; cooldown 70s (timeout 190s)" in line for line in lines
    )
    assert any("sell HYDROCARBON 27 @ 30 = 810 cr" in line for line in lines)
    assert any("cycle 1: sold 27 units for 810 cr, fuel 210 cr, profit 600 cr" in line for line in lines)


async def test_siphon_at_a_waypoint_without_gas_reports_the_games_error():
    start = {
        **ship(waypoint=GAS_GIANT),
        "mounts": [{"symbol": "MOUNT_GAS_SIPHON_I"}],
        "modules": [{"symbol": "MODULE_GAS_PROCESSOR_I"}],
    }
    err = ApiError(400, ErrorCode.SIPHON_INVALID_WAYPOINT, "not a gas giant")
    miner, _, store, _ = make_miner(
        [("get_ship", start), ("siphon", err), ("get_ship", start)],
        mine=False,
        siphon={"waypoint": GAS_GIANT, "sellMarket": REFINERY},
    )
    phases = []
    record = store.set_status
    store.set_status = lambda ship, **f: (phases.append((f.get("phase"), f.get("message"))), record(ship, **f))
    await miner.resync()
    await miner.step_once()
    assert any(phase == "Error" and "not a gas giant" in message for phase, message in phases)
