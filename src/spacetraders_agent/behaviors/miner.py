"""Miner behavior.

The miner decides its next step from the ship's observed facts (location, nav
status, cargo, fuel, cooldown) rather than a saved "current step", so a
restart or an orders change is just a resync, like a Kubernetes controller.

Loop: go to the asteroid -> survey (optional) -> extract until the hold
reaches the unload threshold, dropping unwanted goods as they come in ->
deliver contract goods (if the orders name a contract) -> sell the rest at the
orders' sell market (always, whatever the price) -> refuel -> repeat.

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
    TransportError,
)
from spacetraders_agent.api.models import Cargo, Contract, Cooldown, Fuel, Market, Nav, Ship
from spacetraders_agent.orders.models import MinerSpec, ShipOrders
from spacetraders_agent.sched.task import PRIORITY_BY_CLASS, Priority, Task

log = logging.getLogger(__name__)

NEVER_SELL = frozenset({"FUEL", "ANTIMATTER"})
TIME_MARGIN = 0.5  # seconds added to server-reported waits so we never act early


class Phase(StrEnum):
    RESYNC = "Resync"
    GO_TO_ASTEROID = "GoingToAsteroid"
    SURVEY = "Surveying"
    EXTRACT = "Extracting"
    JETTISON = "Jettisoning"
    GO_TO_DELIVERY = "GoingToDelivery"
    DELIVER = "Delivering"
    GO_TO_MARKET = "GoingToMarket"
    SELL = "Selling"
    REFUEL = "Refueling"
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


def mined_units(facts: ShipFacts) -> int:
    return sum(i.units for i in facts.cargo.inventory if i.symbol not in NEVER_SELL)


def unload_threshold(facts: ShipFacts, spec: MinerSpec) -> int:
    return max(1, math.ceil(facts.cargo.capacity * spec.unload_at_cargo_fraction))


def needs_fuel(facts: ShipFacts, spec: MinerSpec) -> bool:
    return facts.fuel.capacity > 0 and facts.fuel.current < facts.fuel.capacity * spec.refuel_below_fraction


def wanted_goods(spec: MinerSpec, contract: Contract | None) -> set[str]:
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


def _market_step(facts: ShipFacts, spec: MinerSpec, visit: VisitState, contract: Contract | None) -> Step | None:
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


def _field_step(
    facts: ShipFacts,
    spec: MinerSpec,
    survey: dict[str, Any] | None,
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

    if mined_units(facts) >= unload_threshold(facts, spec):
        return _unload_route(facts, spec, contract, flight_mode)
    if facts.cargo.units >= facts.cargo.capacity:
        return Step("halt", Phase.ERROR, reason="hold is full of goods the miner does not sell (fuel or antimatter)")

    if facts.docked:
        return Step("orbit", Phase.EXTRACT)
    wait_until = facts.cooldown_ready_at
    if survey is not None:
        return Step("extract_survey", Phase.EXTRACT, {"survey": survey}, not_before=wait_until)
    if spec.survey.mode == "auto" and facts.has_surveyor:
        return Step("survey", Phase.SURVEY, not_before=wait_until)
    return Step("extract", Phase.EXTRACT, not_before=wait_until)


def _unload_route(facts: ShipFacts, spec: MinerSpec, contract: Contract | None, flight_mode: str) -> Step:
    """Full hold: deliver contract goods first, then sell the rest."""
    if contract is not None:
        for item in facts.cargo.inventory:
            destination = contract.destination_for(item.symbol)
            if destination is not None and destination != facts.waypoint:
                return go_to(facts, destination, Phase.GO_TO_DELIVERY, flight_mode)
    return go_to(facts, spec.sell_market, Phase.GO_TO_MARKET, flight_mode)


def decide(
    facts: ShipFacts,
    spec: MinerSpec,
    visit: VisitState,
    survey: dict[str, Any] | None,
    contract: Contract | None,
    fulfill_when_complete: bool,
    flight_mode: str,
) -> Step:
    """Pick the next step from what we know. No I/O."""
    if not facts.has_mining_laser:
        return Step("halt", Phase.ERROR, reason="ship has no mining laser mount")
    if facts.nav_status == "IN_TRANSIT":
        phase = Phase.GO_TO_ASTEROID if facts.destination == spec.extract_waypoint else Phase.GO_TO_MARKET
        return Step("wait", phase, not_before=facts.arrival_at)

    contract = active_contract(contract)
    if contract is not None and contract.deliveries_complete and fulfill_when_complete:
        return Step("fulfill", Phase.DELIVER, {"contract_id": contract.id})

    step = _delivery_step(facts, contract)
    if step is not None:
        return step

    at_market = facts.waypoint == spec.sell_market
    at_field = facts.waypoint == spec.extract_waypoint

    if at_market:
        step = _market_step(facts, spec, visit, contract)
        if step is not None:
            return step
        if at_field:
            return _field_step(facts, spec, survey, contract, flight_mode)
        return go_to(facts, spec.extract_waypoint, Phase.GO_TO_ASTEROID, flight_mode)

    if at_field:
        return _field_step(facts, spec, survey, contract, flight_mode)

    # Somewhere else: after a delivery, a restart, or new orders.
    if mined_units(facts) >= unload_threshold(facts, spec):
        return _unload_route(facts, spec, contract, flight_mode)
    return go_to(facts, spec.extract_waypoint, Phase.GO_TO_ASTEROID, flight_mode)


# --------------------------------------------------------------------------
# Runtime
# --------------------------------------------------------------------------


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Miner:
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
    ) -> None:
        assert orders.spec.miner is not None
        self.orders = orders
        self.spec: MinerSpec = orders.spec.miner
        self.symbol = orders.spec.ship_symbol
        self.priority: Priority = PRIORITY_BY_CLASS[orders.spec.priority_class]
        self.generation = orders.spec_hash()
        self.scheduler = scheduler
        self.store = store
        self.surveys = surveys
        self.clock = clock
        self.wall_clock = wall_clock
        self.error_backoff = error_backoff

        self.facts: ShipFacts | None = None
        self.visit = VisitState()
        self.contract: Contract | None = None
        self.flight_mode_override: str | None = None
        self.phase: Phase | None = None
        self.message = ""
        self.cycle_credits = 0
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
            self.contract,
            self.spec.contract.fulfill_when_complete if self.spec.contract else False,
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
                data = await self.scheduler.submit(endpoints.get_ship(self.symbol, self.priority))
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
        if self.spec.contract is None:
            self.contract = None
            return
        try:
            data = await self.scheduler.submit(
                endpoints.get_contract(self.symbol, self.spec.contract.contract_id, self.priority)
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
        if self.spec.survey.mode == "off":
            return None
        wanted = wanted_goods(self.spec, active_contract(self.contract))
        return self.surveys.best(
            self.spec.extract_waypoint, wanted, self.spec.survey.min_wanted_fraction, self.wall_clock()
        )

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
        data = await self.scheduler.submit(self._task_for(step))
        self.facts.apply(data, self.clock(), self.wall_clock())
        data = data if isinstance(data, dict) else {}
        action = step.action

        if action == "survey":
            self.surveys.add(data.get("surveys", []))
            self.store.record_event(self.symbol, "survey", {"count": len(data.get("surveys", []))})
        elif action in ("extract", "extract_survey"):
            yld = (data.get("extraction") or {}).get("yield") or {}
            self.store.record_event(self.symbol, "extract", {"symbol": yld.get("symbol"), "units": yld.get("units")})
        elif action == "sell":
            tx = data.get("transaction") or {}
            self.cycle_credits += int(tx.get("totalPrice", 0))
            self.store.record_event(self.symbol, "sell", tx)
        elif action == "get_market":
            self.visit.market = Market.model_validate(data)
        elif action == "deliver":
            if isinstance(data.get("contract"), dict):
                self.contract = Contract.model_validate(data["contract"])
            self.store.record_event(self.symbol, "deliver", step.args)
        elif action == "fulfill":
            if isinstance(data.get("contract"), dict):
                self.contract = Contract.model_validate(data["contract"])
            self.message = "contract fulfilled; update the orders to drop or replace it"
            self.store.record_event(self.symbol, "fulfill", {"contract_id": step.args["contract_id"]})
        elif action == "refuel":
            self.flight_mode_override = None
            self.store.record_event(self.symbol, "refuel", data.get("transaction") or {})
        elif action == "jettison":
            self.store.record_event(self.symbol, "jettison", step.args)
        elif action == "navigate":
            self.visit = VisitState()
            if step.args["waypoint"] == self.spec.extract_waypoint and self.cycle_credits:
                self.cycles += 1
                self.store.set_status(
                    self.symbol, cycles_completed=self.cycles, last_cycle_credits=self.cycle_credits
                )
                self.store.record_event(self.symbol, "cycle", {"credits": self.cycle_credits})
                self.cycle_credits = 0

    async def _handle_error(self, step: Step, exc: Exception) -> None:
        assert self.facts is not None
        code = getattr(exc, "code", None)
        if isinstance(exc, CooldownError):
            remaining = exc.remaining_seconds
            if remaining is None:
                await self.resync()
            else:
                self.facts.cooldown_ready_at = self.clock() + remaining + TIME_MARGIN
        elif isinstance(exc, SurveyError):
            survey = step.args.get("survey")
            if survey:
                self.surveys.discard(survey.get("signature", ""))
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
