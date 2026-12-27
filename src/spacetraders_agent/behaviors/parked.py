"""Park behavior: fly to one waypoint and stay there.

What the ship does there depends on what the place has. At a market or a
shipyard it reads the prices on arrival and again every ``checkPricesMinutes``,
because the game shows them only while one of our ships is there. Anywhere else
it just waits, without using any requests.

It never buys or sells anything. The only credits it can spend are for fuel, at
the place it leaves from, when the tank is too low for the trip.

``decide()`` is pure and holds all the game logic, as in ``miner.py``.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from typing import Any

from spacetraders_agent.api.endpoints import system_of
from spacetraders_agent.api.errors import ApiError, AuthError, CooldownError, ErrorCode
from spacetraders_agent.api.models import Market, Waypoint
from spacetraders_agent.behaviors.base import Phase, ShipBehavior, ShipFacts, Step, VisitState, go_to, log, needs_fuel
from spacetraders_agent.orders.models import ParkSpec, ShipOrders

LOCK_RETRY_SECONDS = 1.0
# What the ship reads at a place, and the trait that says the place has it.
READINGS = {"get_market": "MARKETPLACE", "get_shipyard": "SHIPYARD"}


@dataclass
class ParkVisit(VisitState):
    """A parked ship's notes on the current stop; reset whenever the ship departs.

    The times are monotonic and say when each thing was last looked at.
    """

    place: Waypoint | None = None
    place_at: float = -math.inf
    market_at: float = -math.inf
    shipyard_at: float = -math.inf
    top_up: bool = False  # the tank is too low for the trip

    def read_at(self, action: str) -> float:
        return self.market_at if action == "get_market" else self.shipyard_at

    def mark_read(self, action: str, now: float) -> None:
        if action == "get_market":
            self.market_at = now
        elif action == "get_shipyard":
            self.shipyard_at = now


# --------------------------------------------------------------------------
# Pure decision logic
# --------------------------------------------------------------------------


def describe(place: Waypoint, park: ParkSpec) -> str:
    """One line on what the ship is doing here, for the log and the status command."""
    if place.has_trait("UNCHARTED"):
        return f"at {place.symbol}, which is uncharted: any market or shipyard is hidden until a ship charts it"
    found = [name for trait, name in (("MARKETPLACE", "market"), ("SHIPYARD", "shipyard")) if place.has_trait(trait)]
    if not found:
        return f"at {place.symbol}, waiting for new orders; no market or shipyard here"
    every = f"every {park.check_prices_minutes:g} min" if park.check_prices_minutes else "once, on arrival"
    return f"at {place.symbol}, reading {' and '.join(found)} prices {every}"


def decide(facts: ShipFacts, park: ParkSpec, visit: ParkVisit, flight_mode: str, now: float) -> Step:
    """Pick the next step from what we know. No I/O."""
    if facts.nav_status == "IN_TRANSIT":
        return Step("wait", Phase.GO_TO_WAYPOINT, not_before=facts.arrival_at)

    if facts.waypoint != park.waypoint:
        if facts.system != system_of(park.waypoint):
            why = f"{park.waypoint} is in another system; the ship is in {facts.system} and this order cannot jump"
            return Step("halt", Phase.ERROR, reason=why)
        if visit.top_up and not visit.fuel_unavailable and needs_fuel(facts, 1.0):
            return Step("refuel" if facts.docked else "dock", Phase.REFUEL, reason=f"for the trip to {park.waypoint}")
        return go_to(facts, park.waypoint, Phase.GO_TO_WAYPOINT, flight_mode)

    interval = park.check_prices_minutes * 60 or math.inf
    if visit.place is None:
        return Step("get_waypoint", Phase.PARKED, reason=f"arrived at {park.waypoint}")
    reason = describe(visit.place, park)

    def look(action: str, last: float) -> Step | None:
        return Step(action, Phase.PARKED, reason=reason) if now >= last + interval or last == -math.inf else None

    if visit.place.has_trait("UNCHARTED"):
        times = [visit.place_at]
        step = look("get_waypoint", visit.place_at)
    else:
        readings = [action for action, trait in READINGS.items() if visit.place.has_trait(trait)]
        times = [visit.read_at(action) for action in readings]
        step = next((s for action in readings if (s := look(action, visit.read_at(action))) is not None), None)
    if step is not None:
        return step
    due = min(times, default=math.inf) + interval
    if due == math.inf:
        return Step("idle", Phase.PARKED, reason=reason)
    return Step("wait", Phase.PARKED, not_before=due, reason=reason)


# --------------------------------------------------------------------------
# Runtime
# --------------------------------------------------------------------------


class ParkedShip(ShipBehavior):
    """Runs one ship's ``park`` orders."""

    visit: ParkVisit

    def __init__(self, orders: ShipOrders, scheduler: Any, store: Any, prices: Any = None, **kwargs: Any) -> None:
        super().__init__(orders, scheduler, store, prices, **kwargs)
        assert orders.spec.park is not None
        self.park: ParkSpec = orders.spec.park
        self._saw_prices = True  # did the last market or shipyard reading show any

    def _new_visit(self) -> ParkVisit:
        return ParkVisit()

    def _decide(self) -> Step:
        assert self.facts is not None
        return decide(
            self.facts, self.park, self.visit, self.flight_mode_override or self.spec.flight_mode, self.clock()
        )

    # -- steps ---------------------------------------------------------------

    async def _perform(self, step: Step) -> None:
        assert self.facts is not None
        await super()._perform(step)
        if step.action in READINGS and not self._saw_prices:
            # The game hides prices from a ship that is not there, so ours may
            # have been moved by hand. If it has not, keep the notes: this
            # place simply has nothing to show, and the next look can wait.
            log.warning("%s sees no prices at %s; checking where the ship is", self.symbol, self.facts.waypoint)
            visit = self.visit
            await self.resync()
            if self.facts.waypoint == self.park.waypoint and self.facts.nav_status != "IN_TRANSIT":
                self.visit = visit

    def _applied(self, step: Step, data: dict[str, Any], now: float) -> str:
        assert self.facts is not None
        if step.action == "get_waypoint":
            self.visit.place = Waypoint.model_validate(data)
            self.visit.place_at = now
            traits = ", ".join(t.symbol for t in self.visit.place.traits)
            return f"{self.facts.waypoint}: {self.visit.place.type}; {traits or 'no traits'}"
        if step.action not in READINGS:
            return super()._applied(step, data, now)

        self.visit.mark_read(step.action, now)
        if step.action == "get_shipyard":
            self._saw_prices = bool(data.get("ships"))
            return super()._applied(step, data, now)
        before = self.prices.view(self.facts.waypoint, self.wall_clock())
        super()._applied(step, data, now)
        goods = Market.model_validate(data).trade_goods
        self._saw_prices = bool(goods)
        if not goods:
            return f"at {self.facts.waypoint}: no prices"
        old = before.prices if before is not None else {}
        old_prices = {symbol: (p.purchase_price, p.sell_price) for symbol, p in old.items()}
        changed = sum(old_prices.get(g.symbol) != (g.purchase_price, g.sell_price) for g in goods)
        return f"at {self.facts.waypoint}: {len(goods)} goods priced, {changed} new or changed"

    # -- errors --------------------------------------------------------------

    async def _handle_own_error(self, step: Step, exc: Exception) -> bool:
        assert self.facts is not None
        if not isinstance(exc, ApiError) or isinstance(exc, (AuthError, CooldownError)):
            return False
        if exc.code == ErrorCode.RESOURCE_LOCKED:
            await asyncio.sleep(min(LOCK_RETRY_SECONDS, self.error_backoff))
            return True
        if step.action in READINGS and exc.status < 500:
            log.warning("%s %s refused: %s; trying again at the next check", self.symbol, step.action, exc)
            self.visit.mark_read(step.action, self.clock())
            return True
        if (
            step.action == "navigate"
            and exc.code == ErrorCode.NAVIGATE_INSUFFICIENT_FUEL
            and not self.visit.top_up
            and needs_fuel(self.facts, 1.0)
        ):
            self.visit.top_up = True  # fill the tank here, if this place sells fuel, before drifting
            return True
        return False
