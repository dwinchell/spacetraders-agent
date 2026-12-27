"""Survey, mine and siphon behavior.

A ShipOrders object can ask a ship to survey, to mine, or both, or to siphon.
A survey-only ship parks at its asteroid and keeps the shared survey store
topped up; a mining ship uses the best stored survey for its asteroid,
whichever ship made it. With both set, the ship surveys whenever the store runs
low and mines in between. A siphoning ship runs the same loop as a mining one,
at a gas giant and without surveys.

The behavior decides its next step from the ship's observed facts (location, nav
status, cargo, fuel, cooldown) rather than a saved "current step", so a
restart or an orders change is just a resync, like a Kubernetes controller.

Loop: go to the asteroid or gas giant -> survey (if ordered) -> extract or
siphon until the hold reaches the unload threshold, dropping unwanted goods as
they come in -> deliver contract goods (if the orders name a contract) -> sell
the rest at the orders' sell market (always, whatever the price) -> refuel ->
repeat.

``decide()`` is pure and holds all the game logic. ``Miner`` turns its steps
into scheduler tasks and applies the responses.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Callable

from spacetraders_agent.api import endpoints
from spacetraders_agent.api.errors import (
    RESYNC_CODES,
    ApiError,
    AuthError,
    CooldownError,
    ErrorCode,
    SurveyError,
    TaskExpired,
    TransportError,
)
from spacetraders_agent.api.models import Cargo, Contract, Cooldown, Fuel, Market, Nav, Ship
from spacetraders_agent.orders.models import (
    GatherSpec,
    MineSpec,
    ShipOrders,
    ShipOrdersSpec,
    SiphonSpec,
    SurveySpec,
)
from spacetraders_agent.sched.task import PRIORITY_BY_CLASS, Priority, Task
from spacetraders_agent.surveys import EXHAUSTED, EXPIRED, REJECTED, describe

log = logging.getLogger(__name__)

NEVER_SELL = frozenset({"FUEL", "ANTIMATTER"})
TIME_MARGIN = 0.5  # seconds added to server-reported waits so we never act early
# Each API call gets a deadline: if it has not started this long after it may
# run, the scheduler drops it and the behavior decides again from fresh facts.
OP_TIMEOUT = 120.0
IDLE_SECONDS = 60.0  # how long a survey-only ship rests when the store is full
SURVEY_ERROR_STATUS = {
    ErrorCode.SURVEY_EXHAUSTED: EXHAUSTED,
    ErrorCode.SURVEY_EXPIRED: EXPIRED,
    ErrorCode.SURVEY_VERIFICATION: REJECTED,
}


class Phase(StrEnum):
    RESYNC = "Resync"
    GO_TO_ASTEROID = "GoingToAsteroid"
    GO_TO_GAS_GIANT = "GoingToGasGiant"
    SURVEY = "Surveying"
    EXTRACT = "Extracting"
    SIPHON = "Siphoning"
    JETTISON = "Jettisoning"
    GO_TO_DELIVERY = "GoingToDelivery"
    DELIVER = "Delivering"
    GO_TO_MARKET = "GoingToMarket"
    SELL = "Selling"
    REFUEL = "Refueling"
    IDLE = "Idle"
    ERROR = "Error"


# --------------------------------------------------------------------------
# Local view of the ship
# --------------------------------------------------------------------------


@dataclass
class ShipFacts:
    symbol: str
    system: str
    waypoint: str
    nav_status: str
    flight_mode: str
    destination: str
    arrival_at: float  # monotonic; 0 when not in transit
    cargo: Cargo
    fuel: Fuel
    cooldown_ready_at: float  # monotonic; 0 when no cooldown
    mounts: frozenset[str]
    modules: frozenset[str] = frozenset()

    @classmethod
    def from_ship(cls, ship: Ship, now: float, wall: datetime) -> ShipFacts:
        facts = cls(
            symbol=ship.symbol,
            system=ship.nav.system_symbol,
            waypoint=ship.nav.waypoint_symbol,
            nav_status=ship.nav.status,
            flight_mode=ship.nav.flight_mode,
            destination=ship.nav.route.destination.symbol,
            arrival_at=0.0,
            cargo=ship.cargo,
            fuel=ship.fuel,
            cooldown_ready_at=0.0,
            mounts=frozenset(m.symbol for m in ship.mounts),
            modules=frozenset(m.symbol for m in ship.modules),
        )
        facts.apply_nav(ship.nav, now, wall, fresh=False)
        if ship.cooldown is not None and ship.cooldown.remaining_seconds > 0:
            facts.cooldown_ready_at = now + ship.cooldown.remaining_seconds + TIME_MARGIN
        return facts

    @property
    def has_surveyor(self) -> bool:
        return any(m.startswith("MOUNT_SURVEYOR") for m in self.mounts)

    @property
    def has_mining_laser(self) -> bool:
        return any(m.startswith("MOUNT_MINING_LASER") for m in self.mounts)

    @property
    def has_gas_siphon(self) -> bool:
        return any(m.startswith("MOUNT_GAS_SIPHON") for m in self.mounts)

    @property
    def has_gas_processor(self) -> bool:
        return any(m.startswith("MODULE_GAS_PROCESSOR") for m in self.modules)

    @property
    def docked(self) -> bool:
        return self.nav_status == "DOCKED"

    def apply_nav(self, nav: Nav, now: float, wall: datetime, fresh: bool) -> None:
        self.system = nav.system_symbol
        self.waypoint = nav.waypoint_symbol
        self.nav_status = nav.status
        self.flight_mode = nav.flight_mode
        self.destination = nav.route.destination.symbol
        if nav.status == "IN_TRANSIT":
            # A fresh navigate response: trust the server's own duration
            # (arrival - departure), not our wall clock, which can drift in WSL.
            if fresh:
                remaining = (nav.route.arrival - nav.route.departure_time).total_seconds()
            else:
                remaining = (nav.route.arrival - wall).total_seconds()
            self.arrival_at = now + max(0.0, remaining) + TIME_MARGIN
        else:
            self.arrival_at = 0.0

    def apply(self, data: Any, now: float, wall: datetime) -> None:
        """Update from any response that carries nav, cargo, fuel or cooldown."""
        if not isinstance(data, dict):
            return
        if isinstance(data.get("nav"), dict):
            self.apply_nav(Nav.model_validate(data["nav"]), now, wall, fresh=True)
        if isinstance(data.get("cargo"), dict):
            self.cargo = Cargo.model_validate(data["cargo"])
        if isinstance(data.get("fuel"), dict):
            self.fuel = Fuel.model_validate(data["fuel"])
        if isinstance(data.get("cooldown"), dict):
            cooldown = Cooldown.model_validate(data["cooldown"])
            if cooldown.remaining_seconds > 0:
                self.cooldown_ready_at = now + cooldown.remaining_seconds + TIME_MARGIN

    def tick(self, now: float) -> None:
        """Arrive without asking the server: the arrival time is known."""
        if self.nav_status == "IN_TRANSIT" and now >= self.arrival_at:
            self.nav_status = "IN_ORBIT"
            self.waypoint = self.destination
            self.arrival_at = 0.0


@dataclass
class VisitState:
    """What we learned during the current stop; reset whenever the ship departs."""

    market: Market | None = None
    unsellable: set[str] = field(default_factory=set)
    fuel_unavailable: bool = False


@dataclass(frozen=True)
class Step:
    action: str
    phase: Phase
    args: dict[str, Any] = field(default_factory=dict)
    not_before: float = 0.0
    reason: str = ""


# --------------------------------------------------------------------------
# Pure decision logic
# --------------------------------------------------------------------------


def active_contract(contract: Contract | None) -> Contract | None:
    if contract is None or not contract.accepted or contract.fulfilled:
        return None
    return contract


def reserved_units(contract: Contract | None, symbol: str, units: int) -> int:
    """Units of ``symbol`` in the hold that the contract still needs."""
    if contract is None:
        return 0
    return min(units, contract.remaining_for(symbol))


def gathered_units(facts: ShipFacts) -> int:
    return sum(i.units for i in facts.cargo.inventory if i.symbol not in NEVER_SELL)


def unload_threshold(facts: ShipFacts, spec: GatherSpec) -> int:
    return max(1, math.ceil(facts.cargo.capacity * spec.unload_at_cargo_fraction))


def needs_fuel(facts: ShipFacts, spec: GatherSpec) -> bool:
    return facts.fuel.capacity > 0 and facts.fuel.current < facts.fuel.capacity * spec.refuel_below_fraction


def wanted_goods(spec: GatherSpec, contract: Contract | None) -> set[str]:
    wanted = set(spec.keep)
    if contract is not None:
        wanted |= contract.wanted_goods
    return wanted


def go_to(facts: ShipFacts, destination: str, phase: Phase, flight_mode: str) -> Step:
    if facts.docked:
        return Step("orbit", phase, reason=f"leaving for {destination}")
    if facts.flight_mode != flight_mode:
        return Step("set_flight_mode", phase, {"mode": flight_mode})
    return Step("navigate", phase, {"waypoint": destination})


def _delivery_step(facts: ShipFacts, contract: Contract | None) -> Step | None:
    if contract is None:
        return None
    for item in facts.cargo.inventory:
        remaining = contract.remaining_for(item.symbol)
        if remaining > 0 and contract.destination_for(item.symbol) == facts.waypoint:
            if not facts.docked:
                return Step("dock", Phase.DELIVER)
            return Step(
                "deliver",
                Phase.DELIVER,
                {"contract_id": contract.id, "symbol": item.symbol, "units": min(item.units, remaining)},
            )
    return None


def _market_step(facts: ShipFacts, spec: GatherSpec, visit: VisitState, contract: Contract | None) -> Step | None:
    """Sell everything the market buys (whatever the price), refuel, drop the rest."""
    sellable = []
    for item in facts.cargo.inventory:
        if item.symbol in NEVER_SELL:
            continue
        spare = item.units - reserved_units(contract, item.symbol, item.units)
        if spare > 0:
            sellable.append((item.symbol, spare))
    wants_fuel = needs_fuel(facts, spec) and not visit.fuel_unavailable
    if not sellable and not wants_fuel:
        return None

    if visit.market is None:
        if not facts.docked:
            return Step("dock", Phase.SELL)
        return Step("get_market", Phase.SELL)

    trade = {g.symbol: g for g in visit.market.trade_goods}
    for symbol, spare in sellable:
        if symbol in trade and symbol not in visit.unsellable:
            if not facts.docked:
                return Step("dock", Phase.SELL)
            return Step("sell", Phase.SELL, {"symbol": symbol, "units": min(spare, trade[symbol].trade_volume)})

    if wants_fuel and "FUEL" in trade:
        if not facts.docked:
            return Step("dock", Phase.REFUEL)
        return Step("refuel", Phase.REFUEL)

    leftovers = [(s, n) for s, n in sellable if s not in trade or s in visit.unsellable]
    if leftovers:
        symbol, units = leftovers[0]
        if facts.docked:
            return Step("orbit", Phase.JETTISON, reason=f"{symbol} is not bought here")
        return Step("jettison", Phase.JETTISON, {"symbol": symbol, "units": units}, reason="market does not buy it")
    return None


def _wants_survey(surveying: SurveySpec | None, active_surveys: int) -> bool:
    return surveying is not None and active_surveys < surveying.max_active_surveys


def _field_step(
    facts: ShipFacts,
    spec: GatherSpec,
    surveying: SurveySpec | None,
    survey: dict[str, Any] | None,
    active_surveys: int,
    contract: Contract | None,
    flight_mode: str,
) -> Step:
    if spec.keep and spec.jettison_others:
        wanted = wanted_goods(spec, contract)
        for item in facts.cargo.inventory:
            if item.symbol not in wanted and item.symbol not in NEVER_SELL:
                if facts.docked:
                    return Step("orbit", Phase.JETTISON)
                return Step("jettison", Phase.JETTISON, {"symbol": item.symbol, "units": item.units})

    if gathered_units(facts) >= unload_threshold(facts, spec):
        return _unload_route(facts, spec, contract, flight_mode)
    if facts.cargo.units >= facts.cargo.capacity:
        return Step("halt", Phase.ERROR, reason="hold is full of goods the ship does not sell (fuel or antimatter)")

    siphoning = isinstance(spec, SiphonSpec)
    if facts.docked:
        return Step("orbit", Phase.SIPHON if siphoning else Phase.EXTRACT)
    wait_until = facts.cooldown_ready_at
    if siphoning:
        return Step("siphon", Phase.SIPHON, not_before=wait_until)
    if survey is not None:
        return Step("extract_survey", Phase.EXTRACT, {"survey": survey}, not_before=wait_until)
    if _wants_survey(surveying, active_surveys):
        return Step("survey", Phase.SURVEY, not_before=wait_until)
    return Step("extract", Phase.EXTRACT, not_before=wait_until)


def _survey_only_step(facts: ShipFacts, surveying: SurveySpec, active_surveys: int, flight_mode: str) -> Step:
    assert surveying.waypoint is not None
    if facts.waypoint != surveying.waypoint:
        return go_to(facts, surveying.waypoint, Phase.GO_TO_ASTEROID, flight_mode)
    if facts.docked:
        return Step("orbit", Phase.SURVEY)
    if not _wants_survey(surveying, active_surveys):
        return Step(
            "idle",
            Phase.IDLE,
            reason=f"{active_surveys} usable surveys on hand (max {surveying.max_active_surveys})",
        )
    return Step("survey", Phase.SURVEY, not_before=facts.cooldown_ready_at)


def _unload_route(facts: ShipFacts, spec: GatherSpec, contract: Contract | None, flight_mode: str) -> Step:
    """Full hold: deliver contract goods first, then sell the rest."""
    if contract is not None:
        for item in facts.cargo.inventory:
            destination = contract.destination_for(item.symbol)
            if destination is not None and destination != facts.waypoint:
                return go_to(facts, destination, Phase.GO_TO_DELIVERY, flight_mode)
    return go_to(facts, spec.sell_market, Phase.GO_TO_MARKET, flight_mode)


def decide(
    facts: ShipFacts,
    orders: ShipOrdersSpec,
    visit: VisitState,
    survey: dict[str, Any] | None,
    active_surveys: int,
    contract: Contract | None,
    flight_mode: str,
) -> Step:
    """Pick the next step from what we know. No I/O.

    ``survey`` is the stored survey to mine with (None for a plain extract),
    and ``active_surveys`` is how many usable surveys the store holds for the
    asteroid; a siphoning ship uses neither.
    """
    spec, surveying = orders.gather, orders.survey
    to_field = Phase.GO_TO_GAS_GIANT if orders.siphon is not None else Phase.GO_TO_ASTEROID
    if orders.siphon is not None:
        if not facts.has_gas_siphon:
            return Step("halt", Phase.ERROR, reason="orders say siphon but the ship has no gas siphon mount")
        if not facts.has_gas_processor:
            return Step("halt", Phase.ERROR, reason="orders say siphon but the ship has no gas processor module")
    if orders.mine is not None and not facts.has_mining_laser:
        return Step("halt", Phase.ERROR, reason="orders say mine but the ship has no mining laser mount")
    if surveying is not None and not facts.has_surveyor:
        return Step("halt", Phase.ERROR, reason="orders say survey but the ship has no surveyor mount")
    if facts.nav_status == "IN_TRANSIT":
        phase = to_field if facts.destination == orders.work_waypoint else Phase.GO_TO_MARKET
        return Step("wait", phase, not_before=facts.arrival_at)

    if spec is None:
        assert surveying is not None
        return _survey_only_step(facts, surveying, active_surveys, flight_mode)

    contract = active_contract(contract)
    fulfill_when_complete = spec.contract.fulfill_when_complete if spec.contract else False
    if contract is not None and contract.deliveries_complete and fulfill_when_complete:
        return Step("fulfill", Phase.DELIVER, {"contract_id": contract.id})

    step = _delivery_step(facts, contract)
    if step is not None:
        return step

    at_market = facts.waypoint == spec.sell_market
    at_field = facts.waypoint == spec.waypoint

    def field() -> Step:
        return _field_step(facts, spec, surveying, survey, active_surveys, contract, flight_mode)

    if at_market:
        step = _market_step(facts, spec, visit, contract)
        if step is not None:
            return step
        if at_field:
            return field()
        return go_to(facts, spec.waypoint, to_field, flight_mode)

    if at_field:
        return field()

    # Somewhere else: after a delivery, a restart, or new orders.
    if gathered_units(facts) >= unload_threshold(facts, spec):
        return _unload_route(facts, spec, contract, flight_mode)
    return go_to(facts, spec.waypoint, to_field, flight_mode)


# --------------------------------------------------------------------------
# Runtime
# --------------------------------------------------------------------------


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Miner:
    """Runs one ship's ``survey``, ``mine`` or ``siphon`` orders."""

    def __init__(
        self,
        orders: ShipOrders,
        scheduler: Any,
        store: Any,
        surveys: Any,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = _utcnow,
        error_backoff: float = 60.0,
        idle_seconds: float = IDLE_SECONDS,
    ) -> None:
        self.orders = orders
        self.spec: ShipOrdersSpec = orders.spec
        self.mine: MineSpec | None = orders.spec.mine
        self.gather: MineSpec | SiphonSpec | None = orders.spec.gather
        self.surveying: SurveySpec | None = orders.spec.survey
        self.symbol = orders.spec.ship_symbol
        self.priority: Priority = PRIORITY_BY_CLASS[orders.spec.priority_class]
        self.generation = orders.spec_hash()
        self.scheduler = scheduler
        self.store = store
        self.surveys = surveys
        self.clock = clock
        self.wall_clock = wall_clock
        self.error_backoff = error_backoff
        self.idle_seconds = idle_seconds

        self.facts: ShipFacts | None = None
        self.visit = VisitState()
        self.contract: Contract | None = None
        self.flight_mode_override: str | None = None
        self.phase: Phase | None = None
        self.message = ""
        # Takings for the current trip, and the fuel cost per unit sold on
        # the last trip, which stands in for the cost of the goods we sell.
        self.cycle_credits = 0
        self.cycle_units_sold = 0
        self.cycle_fuel_cost = 0
        self.cost_per_unit: float | None = None
        status = store.get_status(self.symbol) or {}
        self.cycles = int(status.get("cycles_completed", 0))

    # -- main loop -----------------------------------------------------------

    async def run(self) -> None:
        await self.resync()
        while True:
            await self.step_once()

    async def step_once(self) -> Step:
        assert self.facts is not None
        self.facts.tick(self.clock())
        step = decide(
            self.facts,
            self.spec,
            self.visit,
            self._pick_survey(),
            self._active_surveys(),
            self.contract,
            self.flight_mode_override or self.spec.flight_mode,
        )
        self._set_phase(step.phase, step.reason)

        if step.action == "halt":
            log.error("%s halted: %s", self.symbol, step.reason)
            await asyncio.sleep(self.error_backoff * 5)
            await self.resync()
            return step
        if step.action == "wait":
            await asyncio.sleep(max(0.0, step.not_before - self.clock()))
            return step
        if step.action == "idle":
            await asyncio.sleep(self.idle_seconds)
            return step

        try:
            await self._perform(step)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - every failure is handled below
            await self._handle_error(step, exc)
        return step

    async def resync(self) -> None:
        self._set_phase(Phase.RESYNC)
        while True:
            try:
                data = await self.scheduler.submit(self._with_timeout(endpoints.get_ship(self.symbol, self.priority)))
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._set_phase(Phase.ERROR, f"cannot read ship: {exc}")
                await asyncio.sleep(self.error_backoff)
        self.facts = ShipFacts.from_ship(Ship.model_validate(data), self.clock(), self.wall_clock())
        self.visit = VisitState()
        await self._refresh_contract()

    async def _refresh_contract(self) -> None:
        if self.gather is None or self.gather.contract is None:
            self.contract = None
            return
        try:
            data = await self.scheduler.submit(
                self._with_timeout(endpoints.get_contract(self.symbol, self.gather.contract.contract_id, self.priority))
            )
        except ApiError as exc:
            self.contract = None
            self._set_phase(self.phase or Phase.RESYNC, f"contract unavailable, selling everything: {exc.message}")
            return
        self.contract = Contract.model_validate(data)
        if not self.contract.accepted:
            self.message = "contract is not accepted yet; selling everything until it is"
        elif self.contract.fulfilled:
            self.message = "contract is fulfilled; selling everything"

    # -- steps ---------------------------------------------------------------

    def _pick_survey(self) -> dict[str, Any] | None:
        if self.mine is None or not self.mine.use_surveys:
            return None
        wanted = wanted_goods(self.mine, active_contract(self.contract))
        return self.surveys.best(self.mine.waypoint, wanted, self.mine.min_survey_match, self.wall_clock())

    def _active_surveys(self) -> int:
        if self.surveying is None or self.surveying.waypoint is None:
            return 0
        return self.surveys.active_count(self.surveying.waypoint, self.wall_clock())

    def _with_timeout(self, task: Task) -> Task:
        task.expires = max(self.clock(), task.not_before) + OP_TIMEOUT
        return task

    def _task_for(self, step: Step) -> Task:
        s, p, a = self.symbol, self.priority, step.args
        if step.action == "orbit":
            return endpoints.orbit(s, p)
        if step.action == "dock":
            return endpoints.dock(s, p)
        if step.action == "set_flight_mode":
            return endpoints.set_flight_mode(s, a["mode"], p)
        if step.action == "navigate":
            return endpoints.navigate(s, a["waypoint"], p)
        if step.action == "survey":
            return endpoints.survey(s, p, not_before=step.not_before)
        if step.action == "extract":
            return endpoints.extract(s, p, not_before=step.not_before)
        if step.action == "extract_survey":
            return endpoints.extract_with_survey(s, a["survey"], p, not_before=step.not_before)
        if step.action == "siphon":
            return endpoints.siphon(s, p, not_before=step.not_before)
        if step.action == "jettison":
            return endpoints.jettison(s, a["symbol"], a["units"], p)
        if step.action == "sell":
            return endpoints.sell(s, a["symbol"], a["units"], p)
        if step.action == "refuel":
            # Running dry strands the ship, so refuelling outranks normal work.
            return endpoints.refuel(s, Priority.CRITICAL if self.flight_mode_override else p)
        if step.action == "get_market":
            assert self.facts is not None
            return endpoints.get_market(s, self.facts.waypoint, p)
        if step.action == "deliver":
            return endpoints.deliver_contract(s, a["contract_id"], a["symbol"], a["units"], Priority.CONTRACTS)
        if step.action == "fulfill":
            return endpoints.fulfill_contract(s, a["contract_id"], Priority.CONTRACTS)
        raise ValueError(f"unknown step action {step.action!r}")

    async def _perform(self, step: Step) -> None:
        assert self.facts is not None
        task = self._with_timeout(self._task_for(step))
        timeout = task.expires - self.clock() if task.expires is not None else 0.0
        data = await self.scheduler.submit(task)
        now = self.clock()
        self.facts.apply(data, now, self.wall_clock())
        data = data if isinstance(data, dict) else {}
        action = step.action
        facts = self.facts
        cooldown = f"cooldown {_secs(facts.cooldown_ready_at - now)}"
        detail = ""

        if action == "survey":
            found = data.get("surveys", [])
            self.surveys.add(found, surveyed_by=self.symbol)
            on_hand = self.surveys.active_count(facts.waypoint, self.wall_clock())
            detail = (
                f"at {facts.waypoint}: {len(found)} found [{' | '.join(describe(raw) for raw in found)}], "
                f"{on_hand} on hand; {cooldown}"
            )
            self.store.record_event(
                self.symbol,
                "survey",
                {
                    "waypoint": facts.waypoint,
                    "surveys": [
                        {"signature": raw["signature"], "size": raw.get("size"), "deposits": describe(raw)}
                        for raw in found
                    ],
                },
            )
        elif action in ("extract", "extract_survey"):
            yld = (data.get("extraction") or {}).get("yield") or {}
            symbol, units = yld.get("symbol"), int(yld.get("units", 0))
            signature = step.args["survey"]["signature"] if action == "extract_survey" else None
            if signature:
                self.surveys.record_use(signature, units, self.symbol)
            via = f" with survey {signature[:8]}" if signature else ""
            detail = (
                f"at {facts.waypoint}: {symbol} {units}{via}, hold {facts.cargo.units}/{facts.cargo.capacity}; "
                f"{cooldown}"
            )
            self.store.record_event(self.symbol, "extract", {"symbol": symbol, "units": units, "survey": signature})
        elif action == "siphon":
            yld = (data.get("siphon") or {}).get("yield") or {}
            symbol, units = yld.get("symbol"), int(yld.get("units", 0))
            detail = (
                f"at {facts.waypoint}: {symbol} {units}, hold {facts.cargo.units}/{facts.cargo.capacity}; {cooldown}"
            )
            self.store.record_event(self.symbol, "siphon", {"symbol": symbol, "units": units})
        elif action == "sell":
            tx = data.get("transaction") or {}
            units, total = int(tx.get("units", 0)), int(tx.get("totalPrice", 0))
            cost = round(units * self.cost_per_unit) if self.cost_per_unit is not None else None
            self.cycle_credits += total
            self.cycle_units_sold += units
            profit = f"profit {total - cost} (fuel cost {cost})" if cost is not None else "profit ? (no fuel cost yet)"
            credits = (data.get("agent") or {}).get("credits")
            detail = (
                f"{tx.get('tradeSymbol')} {units} @ {tx.get('pricePerUnit')} = {total} cr, {profit}"
                + (f"; credits {credits}" if credits is not None else "")
            )
            self.store.record_event(
                self.symbol, "sell", {**tx, "cost": cost, "profit": None if cost is None else total - cost}
            )
        elif action == "get_market":
            self.visit.market = Market.model_validate(data)
            detail = f"at {facts.waypoint}: {len(self.visit.market.trade_goods)} goods listed"
        elif action == "deliver":
            if isinstance(data.get("contract"), dict):
                self.contract = Contract.model_validate(data["contract"])
            symbol = step.args["symbol"]
            progress = ""
            if self.contract is not None:
                for term in self.contract.terms.deliver:
                    if term.trade_symbol == symbol:
                        progress = f": {term.units_fulfilled}/{term.units_required}"
            detail = f"{symbol} {step.args['units']} for contract {step.args['contract_id']}{progress}"
            self.store.record_event(self.symbol, "deliver", step.args)
        elif action == "fulfill":
            if isinstance(data.get("contract"), dict):
                self.contract = Contract.model_validate(data["contract"])
            self.message = "contract fulfilled; update the orders to drop or replace it"
            detail = f"contract {step.args['contract_id']}"
            self.store.record_event(self.symbol, "fulfill", {"contract_id": step.args["contract_id"]})
        elif action == "refuel":
            self.flight_mode_override = None
            tx = data.get("transaction") or {}
            self.cycle_fuel_cost += int(tx.get("totalPrice", 0))
            detail = (
                f"{tx.get('units')} fuel @ {tx.get('pricePerUnit')} = {tx.get('totalPrice')} cr, "
                f"tank {facts.fuel.current}/{facts.fuel.capacity}"
            )
            self.store.record_event(self.symbol, "refuel", tx)
        elif action == "jettison":
            detail = f"{step.args['symbol']} {step.args['units']}"
            self.store.record_event(self.symbol, "jettison", step.args)
        elif action == "navigate":
            self.visit = VisitState()
            detail = (
                f"to {step.args['waypoint']} {facts.flight_mode}: arrives in {_secs(facts.arrival_at - now)}, "
                f"fuel {facts.fuel.current}/{facts.fuel.capacity}"
            )
            if self.gather is not None and step.args["waypoint"] == self.gather.waypoint and self.cycle_credits:
                self._finish_cycle()
        elif action in ("orbit", "dock"):
            detail = f"at {facts.waypoint}"
        elif action == "set_flight_mode":
            detail = step.args["mode"]

        log.info("%s %s %s (timeout %s)", self.symbol, action, detail, _secs(timeout), extra={"ship": self.symbol})

    def _finish_cycle(self) -> None:
        self.cycles += 1
        profit = self.cycle_credits - self.cycle_fuel_cost
        log.info(
            "%s cycle %d: sold %d units for %d cr, fuel %d cr, profit %d cr",
            self.symbol,
            self.cycles,
            self.cycle_units_sold,
            self.cycle_credits,
            self.cycle_fuel_cost,
            profit,
            extra={"ship": self.symbol},
        )
        self.store.set_status(self.symbol, cycles_completed=self.cycles, last_cycle_credits=self.cycle_credits)
        self.store.record_event(
            self.symbol,
            "cycle",
            {
                "credits": self.cycle_credits,
                "units_sold": self.cycle_units_sold,
                "fuel_cost": self.cycle_fuel_cost,
                "profit": profit,
            },
        )
        if self.cycle_units_sold:
            self.cost_per_unit = self.cycle_fuel_cost / self.cycle_units_sold
        self.cycle_credits = self.cycle_units_sold = self.cycle_fuel_cost = 0

    async def _handle_error(self, step: Step, exc: Exception) -> None:
        assert self.facts is not None
        code = getattr(exc, "code", None)
        if isinstance(exc, TaskExpired):
            log.warning("%s %s timed out before it could run; deciding again", self.symbol, step.action)
        elif isinstance(exc, CooldownError):
            remaining = exc.remaining_seconds
            if remaining is None:
                await self.resync()
            else:
                self.facts.cooldown_ready_at = self.clock() + remaining + TIME_MARGIN
        elif isinstance(exc, SurveyError):
            survey = step.args.get("survey")
            if survey:
                status = SURVEY_ERROR_STATUS.get(code, REJECTED)  # type: ignore[call-overload]
                self.surveys.retire(survey.get("signature", ""), status)
                log.info("%s survey %s is %s", self.symbol, survey.get("signature", "")[:8], status)
        elif isinstance(exc, AuthError):
            self._set_phase(Phase.ERROR, f"authentication failed ({exc.message}); check the token or a server reset")
            await asyncio.sleep(self.error_backoff * 5)
            await self.resync()
        elif code == ErrorCode.NAVIGATE_INSUFFICIENT_FUEL and self.flight_mode_override != "DRIFT":
            self.flight_mode_override = "DRIFT"
            self.message = "not enough fuel; drifting until the next refuel"
        elif code == ErrorCode.MARKET_NOT_SOLD and step.action == "sell":
            self.visit.unsellable.add(step.args["symbol"])
        elif code == ErrorCode.MARKET_UNIT_LIMIT:
            self.visit.market = None
        elif step.action == "refuel" and isinstance(exc, ApiError):
            self.visit.fuel_unavailable = True
            self.message = f"could not refuel: {exc.message}"
        elif step.action in ("deliver", "fulfill") and isinstance(exc, ApiError):
            self.message = f"contract step failed: {exc.message}"
            await self._refresh_contract()
            if step.action == "fulfill" and self.contract is not None and not self.contract.fulfilled:
                # Avoid retrying a fulfil that keeps failing.
                self.contract = None
        elif isinstance(exc, TransportError) or code in RESYNC_CODES:
            log.info("%s: %s; refetching ship", self.symbol, exc)
            await self.resync()
        else:
            log.exception("%s: %s failed", self.symbol, step.action, exc_info=exc)
            self._set_phase(Phase.ERROR, f"{step.action} failed: {exc}")
            await asyncio.sleep(self.error_backoff)
            await self.resync()

    # -- status --------------------------------------------------------------

    def _set_phase(self, phase: Phase, reason: str = "") -> None:
        message = reason or self.message
        if phase == self.phase and message == getattr(self, "_last_message", None):
            return
        self.phase = phase
        self._last_message = message
        log.info("%s -> %s %s", self.symbol, phase.value, message, extra={"ship": self.symbol})
        self.store.set_status(self.symbol, phase=phase.value, message=message, observed_generation=self.generation)


def _secs(value: float) -> str:
    return f"{max(0.0, value):.0f}s"
