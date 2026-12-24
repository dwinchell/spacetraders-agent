"""Drive the Miner against a scripted scheduler to check task wiring and error handling."""

from datetime import datetime, timezone

from helpers import FIELD, MARKET, orders

from spacetraders_agent.api.errors import ApiError, CooldownError, ErrorCode
from spacetraders_agent.behaviors.miner import Miner, Phase
from spacetraders_agent.state.store import Store
from spacetraders_agent.surveys import SurveyCache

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
        "symbol": "AGENT-1",
        "nav": nav(waypoint, status),
        "cargo": {"capacity": 30, "units": sum(i["units"] for i in inv), "inventory": inv},
        "fuel": {"current": 400, "capacity": 400},
        "cooldown": {"shipSymbol": "AGENT-1", "totalSeconds": 0, "remainingSeconds": 0},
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


def make_miner(script, **miner_overrides):
    clock = FakeClock()
    store = Store(":memory:")
    sched = ScriptedScheduler(script)
    miner = Miner(
        orders(**miner_overrides), sched, store, SurveyCache(), clock=clock, wall_clock=lambda: NOW, error_backoff=0
    )
    return miner, sched, store, clock


async def test_extract_applies_cargo_and_cooldown():
    extract_resp = {
        "cooldown": {"shipSymbol": "AGENT-1", "totalSeconds": 70, "remainingSeconds": 70},
        "extraction": {"shipSymbol": "AGENT-1", "yield": {"symbol": "IRON_ORE", "units": 6}},
        "cargo": {"capacity": 30, "units": 6, "inventory": [{"symbol": "IRON_ORE", "units": 6}]},
        "events": [],
    }
    miner, sched, store, clock = make_miner([("get_ship", ship()), ("extract", extract_resp)])
    await miner.resync()
    step = await miner.step_once()
    assert step.action == "extract"
    assert miner.facts.cargo.units == 6
    assert miner.facts.cooldown_ready_at == clock.t + 70.5
    assert store.events(kind="extract")[0]["data"] == {"symbol": "IRON_ORE", "units": 6}
    assert store.get_status("AGENT-1")["phase"] == Phase.EXTRACT.value


async def test_next_extract_is_submitted_with_not_before():
    extract_resp = {
        "cooldown": {"shipSymbol": "AGENT-1", "totalSeconds": 70, "remainingSeconds": 70},
        "extraction": {"shipSymbol": "AGENT-1", "yield": {"symbol": "IRON_ORE", "units": 6}},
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
    assert sched.tasks[-1].body == {"shipSymbol": "AGENT-1", "tradeSymbol": "IRON_ORE", "units": 20}
    assert miner.facts.cargo.units == 7
    step = await miner.step_once()
    assert step.action == "fulfill"
    assert miner.contract.fulfilled
    assert store.events(kind="fulfill")
