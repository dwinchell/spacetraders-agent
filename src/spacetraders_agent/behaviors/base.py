"""What every ship behavior shares: the ship's local state and the step loop.

A behavior decides its next step from the ship's observed facts (location, nav
status, cargo, fuel, cooldown) rather than a saved "current step", so a
restart or an orders change is just a resync, like a Kubernetes controller.
``ShipBehavior`` turns steps into scheduler tasks and applies the responses;
each subclass brings its own pure decision function.
"""

from __future__ import annotations

import asyncio
import logging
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
    TaskExpired,
    TransportError,
)
from spacetraders_agent.api.models import Cargo, Cooldown, Fuel, Market, Nav, Ship, Shipyard
from spacetraders_agent.orders.models import ShipOrders, ShipOrdersSpec
from spacetraders_agent.prices import PriceCache
from spacetraders_agent.sched.task import PRIORITY_BY_CLASS, Priority, Task
from spacetraders_agent.shipyards import ShipyardCache

log = logging.getLogger(__name__)

NEVER_SELL = frozenset({"FUEL", "ANTIMATTER"})
TIME_MARGIN = 0.5  # seconds added to server-reported waits so we never act early
# Each API call gets a deadline: if it has not started this long after it may
# run, the scheduler drops it and the behavior decides again from fresh facts.
OP_TIMEOUT = 120.0
LOCK_RETRY_SECONDS = 1.0  # after error 4002: another request was using the same ship, credits or contract
IDLE_SECONDS = 60.0  # how long a ship with nothing to do rests before it looks again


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
    CHECK_PRICES = "CheckingPrices"
    BUY = "Buying"
    GO_TO_WAYPOINT = "GoingToWaypoint"
    PARKED = "Parked"
    READ_MAP = "ReadingMap"
    GO_TO_PLACE = "GoingToPlace"
    VISIT = "Visiting"
    SCAN = "Scanning"
    GO_TO_FUEL = "GoingToFuel"
    GO_TO_GATE = "GoingToGate"
    JUMP = "Jumping"
    TRANSFER = "TransferringCargo"
    WAIT_FOR_HAULER = "WaitingForHauler"
    GO_TO_PICKUP = "GoingToPickup"
    LOAD = "Loading"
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
    speed: int = 0  # 0 = unknown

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
            speed=ship.engine.speed if ship.engine is not None else 0,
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
    def has_sensor_array(self) -> bool:
        return any(m.startswith("MOUNT_SENSOR_ARRAY") for m in self.mounts)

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


def needs_fuel(facts: ShipFacts, below_fraction: float) -> bool:
    return facts.fuel.capacity > 0 and facts.fuel.current < facts.fuel.capacity * below_fraction


def go_to(facts: ShipFacts, destination: str, phase: Phase, flight_mode: str, reason: str = "") -> Step:
    if facts.docked:
        return Step("orbit", phase, reason=reason or f"leaving for {destination}")
    if facts.flight_mode != flight_mode:
        return Step("set_flight_mode", phase, {"mode": flight_mode}, reason=reason)
    return Step("navigate", phase, {"waypoint": destination}, reason=reason)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ShipBehavior:
    """Runs one ship: decide, submit one API call, apply the response, repeat.

    Subclasses implement ``_decide()`` and extend ``_task_for()``,
    ``_applied()`` and ``_handle_own_error()`` for the actions they add.
    """

    def __init__(
        self,
        orders: ShipOrders,
        scheduler: Any,
        store: Any,
        prices: PriceCache | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = _utcnow,
        error_backoff: float = 60.0,
        idle_seconds: float = IDLE_SECONDS,
    ) -> None:
        self.orders = orders
        self.spec: ShipOrdersSpec = orders.spec
        self.symbol = orders.spec.ship_symbol
        self.priority: Priority = PRIORITY_BY_CLASS[orders.spec.priority_class]
        self.generation = orders.spec_hash()
        self.scheduler = scheduler
        self.store = store
        # Shared by every ship: whoever is at a market fills in its prices.
        self.prices = prices if prices is not None else PriceCache(store.connection)
        self.shipyards = ShipyardCache(store.connection)
        self.clock = clock
        self.wall_clock = wall_clock
        self.error_backoff = error_backoff
        self.idle_seconds = idle_seconds

        self.facts: ShipFacts | None = None
        self.visit = self._new_visit()
        self.flight_mode_override: str | None = None
        self.phase: Phase | None = None
        self.message = ""
        self._last_message: str | None = None
        self.cycle_fuel_cost = 0
        status = store.get_status(self.symbol) or {}
        self.cycles = int(status.get("cycles_completed", 0))

    # -- for subclasses ------------------------------------------------------

    def _decide(self) -> Step:
        raise NotImplementedError

    def _new_visit(self) -> Any:
        return VisitState()

    async def _after_resync(self) -> None:
        """Refresh anything else the decision needs once the ship is read."""

    async def _handle_own_error(self, step: Step, exc: Exception) -> bool:
        """Handle an error only this behavior knows about; True when done."""
        return False

    # -- main loop -----------------------------------------------------------

    async def run(self) -> None:
        await self.resync()
        while True:
            await self.step_once()

    async def step_once(self) -> Step:
        assert self.facts is not None
        self.facts.tick(self.clock())
        step = self._decide()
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
        self.visit = self._new_visit()
        await self._after_resync()

    # -- steps ---------------------------------------------------------------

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
        if step.action == "sell":
            return endpoints.sell(s, a["symbol"], a["units"], p)
        if step.action == "refuel":
            # Running dry strands the ship, so refuelling outranks normal work.
            return endpoints.refuel(s, Priority.CRITICAL if self.flight_mode_override else p)
        if step.action == "get_market":
            assert self.facts is not None
            return endpoints.get_market(s, self.facts.waypoint, p)
        if step.action == "get_shipyard":
            assert self.facts is not None
            return endpoints.get_shipyard(s, self.facts.waypoint, p)
        if step.action == "get_waypoint":
            assert self.facts is not None
            return endpoints.get_waypoint(s, self.facts.waypoint, p)
        raise ValueError(f"unknown step action {step.action!r}")

    async def _perform(self, step: Step) -> None:
        assert self.facts is not None
        task = self._with_timeout(self._task_for(step))
        timeout = task.expires - self.clock() if task.expires is not None else 0.0
        data = await self.scheduler.submit(task)
        now = self.clock()
        self.facts.apply(data, now, self.wall_clock())
        data = data if isinstance(data, dict) else {}
        if isinstance(data.get("transaction"), dict):
            # A jump buys at the gate it leaves, so go by the transaction's own waypoint.
            waypoint = data["transaction"].get("waypointSymbol") or self.facts.waypoint
            self.prices.record_trade(waypoint, data["transaction"])
        detail = self._applied(step, data, now)
        log.info("%s %s %s (timeout %s)", self.symbol, step.action, detail, secs(timeout), extra={"ship": self.symbol})

    def _applied(self, step: Step, data: dict[str, Any], now: float) -> str:
        """Record what a finished step changed; returns the details for its log line."""
        assert self.facts is not None
        facts, action = self.facts, step.action
        if action == "get_market":
            market = Market.model_validate(data)
            self.visit.market = market
            self.prices.record(market, self.wall_clock(), self.symbol)
            return f"at {facts.waypoint}: {len(market.trade_goods)} goods listed"
        if action == "get_shipyard":
            yard = Shipyard.model_validate(data)
            self.shipyards.record(yard, self.wall_clock(), self.symbol)
            cheapest_first = sorted(yard.ships, key=lambda s: s.purchase_price)
            prices = ", ".join(f"{s.type} {s.purchase_price}" for s in cheapest_first)
            return f"at {facts.waypoint}: {prices or 'no prices'}"
        if action == "get_waypoint":
            return f"at {facts.waypoint}"
        if action == "refuel":
            self.flight_mode_override = None
            tx = data.get("transaction") or {}
            self.cycle_fuel_cost += int(tx.get("totalPrice", 0))
            self.store.record_event(self.symbol, "refuel", tx)
            return (
                f"{tx.get('units')} fuel @ {tx.get('pricePerUnit')} = {tx.get('totalPrice')} cr, "
                f"tank {facts.fuel.current}/{facts.fuel.capacity}"
            )
        if action == "navigate":
            self.visit = self._new_visit()
            return (
                f"to {step.args['waypoint']} {facts.flight_mode}: arrives in {secs(facts.arrival_at - now)}, "
                f"fuel {facts.fuel.current}/{facts.fuel.capacity}"
            )
        if action in ("orbit", "dock"):
            return f"at {facts.waypoint}"
        if action == "set_flight_mode":
            return str(step.args["mode"])
        return ""

    async def _handle_error(self, step: Step, exc: Exception) -> None:
        assert self.facts is not None
        code = getattr(exc, "code", None)
        if await self._handle_own_error(step, exc):
            return
        if isinstance(exc, TaskExpired):
            log.warning("%s %s timed out before it could run; deciding again", self.symbol, step.action)
        elif isinstance(exc, CooldownError):
            remaining = exc.remaining_seconds
            if remaining is None:
                await self.resync()
            else:
                self.facts.cooldown_ready_at = self.clock() + remaining + TIME_MARGIN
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
        if phase == self.phase and message == self._last_message:
            return
        self.phase = phase
        self._last_message = message
        log.info("%s -> %s %s", self.symbol, phase.value, message, extra={"ship": self.symbol})
        self.store.set_status(self.symbol, phase=phase.value, message=message, observed_generation=self.generation)

def secs(value: float) -> str:
    return f"{max(0.0, value):.0f}s"
