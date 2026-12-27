"""Hauler behavior: carry what mining and siphoning ships gather.

Loop: go to the pickup waypoint -> wait in orbit while the ships there fill the
hold -> leave when it is full enough, holds all that the contract still needs,
or has waited long enough -> deliver contract goods -> sell the rest at the
orders' sell market (always, whatever the price) -> refuel -> repeat.

The gathering ships make the transfer calls (see ``miner.py``); the hauler only
opens a berth in the shared ``LoadingZone`` and spends no requests while it
waits. It closes the berth before it does anything else, so it never leaves in
the middle of a transfer.

``decide()`` is pure and holds all the game logic.
"""

from __future__ import annotations

from typing import Any

from spacetraders_agent.api.models import Contract
from spacetraders_agent.behaviors.base import Phase, ShipFacts, Step, VisitState, go_to, log, needs_fuel, secs
from spacetraders_agent.behaviors.unload import (
    Unloader,
    active_contract,
    delivery_step,
    gathered_units,
    market_step,
    unload_route,
    unload_threshold,
)
from spacetraders_agent.loading import Berth, LoadingZone
from spacetraders_agent.orders.models import HaulSpec, ShipOrders

# --------------------------------------------------------------------------
# Pure decision logic
# --------------------------------------------------------------------------


def completes_contract(facts: ShipFacts, contract: Contract | None) -> bool:
    """True when the hold has everything the contract still needs."""
    if contract is None or contract.deliveries_complete:
        return False
    return all(facts.cargo.units_of(good) >= contract.remaining_for(good) for good in contract.wanted_goods)


def reason_to_leave(facts: ShipFacts, spec: HaulSpec, contract: Contract | None, waited: float) -> str | None:
    """Why the ship should stop loading now, or None to keep waiting."""
    if not gathered_units(facts):
        return None
    hold = f"{facts.cargo.units}/{facts.cargo.capacity} aboard"
    if gathered_units(facts) >= unload_threshold(facts, spec) or facts.cargo.units >= facts.cargo.capacity:
        return hold
    if completes_contract(facts, contract):
        return f"{hold}, enough to complete the contract"
    if spec.max_wait_minutes is not None and waited >= spec.max_wait_minutes * 60:
        return f"{hold} after waiting {spec.max_wait_minutes:g} min"
    return None


def decide(
    facts: ShipFacts,
    spec: HaulSpec,
    visit: VisitState,
    contract: Contract | None,
    flight_mode: str,
    waited: float,
) -> Step:
    """Pick the next step from what we know. No I/O.

    ``waited`` is how many seconds the ship has been loading at its waypoint.
    """
    if facts.cargo.capacity <= 0:
        return Step("halt", Phase.ERROR, reason="orders say haul but the ship has no cargo hold")
    if facts.nav_status == "IN_TRANSIT":
        phase = Phase.GO_TO_PICKUP if facts.destination == spec.waypoint else Phase.GO_TO_MARKET
        return Step("wait", phase, not_before=facts.arrival_at)

    contract = active_contract(contract)
    if contract is not None and contract.deliveries_complete and spec.contract and spec.contract.fulfill_when_complete:
        return Step("fulfill", Phase.DELIVER, {"contract_id": contract.id})
    step = delivery_step(facts, contract)
    if step is not None:
        return step

    if facts.waypoint == spec.waypoint:
        reason = reason_to_leave(facts, spec, contract, waited)
        if reason is not None:
            return unload_route(facts, spec, contract, flight_mode, reason)
        if facts.cargo.units >= facts.cargo.capacity:
            return Step("halt", Phase.ERROR, reason="hold is full of goods the ship does not sell (fuel or antimatter)")
        if facts.docked:
            return Step("orbit", Phase.LOAD)  # the ships that load us are in orbit, and both must match
        leave_at = min(facts.cargo.capacity, unload_threshold(facts, spec))
        return Step("load", Phase.LOAD, reason=f"at {spec.waypoint}, leaves at {leave_at}/{facts.cargo.capacity}")

    if facts.waypoint == spec.sell_market:
        step = market_step(facts, spec, visit, contract)
        if step is not None:
            return step
        low_fuel = False  # it could not be bought here, so do not come back for it
    else:
        low_fuel = needs_fuel(facts, spec.refuel_below_fraction)

    # After a sale, a delivery, a restart or new orders: empty the hold first.
    if gathered_units(facts) or low_fuel:
        return unload_route(facts, spec, contract, flight_mode)
    return go_to(facts, spec.waypoint, Phase.GO_TO_PICKUP, flight_mode)


# --------------------------------------------------------------------------
# Runtime
# --------------------------------------------------------------------------


class Hauler(Unloader):
    """Runs one ship's ``haul`` orders."""

    def __init__(
        self,
        orders: ShipOrders,
        scheduler: Any,
        store: Any,
        prices: Any = None,
        zone: LoadingZone | None = None,
        **kwargs: Any,
    ) -> None:
        assert orders.spec.haul is not None
        super().__init__(orders, scheduler, store, prices, unloading=orders.spec.haul, **kwargs)
        self.haul: HaulSpec = orders.spec.haul
        self.zone = zone if zone is not None else LoadingZone()
        self.berth: Berth | None = None
        self.loading_since: float | None = None  # monotonic; None when not at the pickup waypoint
        self.loaded_by: set[str] = set()

    def _waited(self) -> float:
        return 0.0 if self.loading_since is None else self.clock() - self.loading_since

    def _decide(self) -> Step:
        assert self.facts is not None
        return decide(
            self.facts,
            self.haul,
            self.visit,
            self.contract,
            self.flight_mode_override or self.spec.flight_mode,
            self._waited(),
        )

    async def run(self) -> None:
        try:
            await super().run()
        finally:
            if self.berth is not None:
                self.zone.drop(self.berth)

    # -- steps ---------------------------------------------------------------

    async def _perform(self, step: Step) -> None:
        if step.action == "load":
            await self._load()
            return
        if self.berth is not None and not await self._stop_loading():
            return
        await super()._perform(step)

    async def _load(self) -> None:
        """Keep a berth open until cargo comes in, or it is time to look again."""
        assert self.facts is not None
        if self.loading_since is None:
            self.loading_since = self.clock()
        if self.berth is None:
            # The berth shares our cargo object, so transfers show up in the facts.
            goods = set(self.haul.goods)
            contract = active_contract(self.contract)
            if goods and contract is not None:
                goods |= contract.wanted_goods
            self.berth = self.zone.open(self.symbol, self.haul.waypoint, self.facts.cargo, goods)
        timeout = self.idle_seconds
        if self.haul.max_wait_minutes is not None:
            left = self.haul.max_wait_minutes * 60 - self._waited()
            timeout = min(timeout, left) if left > 0 else timeout
        await self.zone.wait(timeout)
        if self.berth.stale:
            await self._stop_loading()

    async def _stop_loading(self) -> bool:
        """Close the berth. False when the hold had to be read again, so the next step must be decided again."""
        berth, self.berth = self.berth, None
        assert berth is not None
        try:
            await self.zone.close(berth)
        finally:
            self.loaded_by |= berth.givers
        if berth.stale:
            log.info("%s: a transfer ended in doubt; refetching ship", self.symbol)
            await self.resync()
            return False
        return True

    def _applied(self, step: Step, data: dict[str, Any], now: float) -> str:
        assert self.facts is not None
        detail = super()._applied(step, data, now)
        if step.action == "deliver":
            self.cycle_units_delivered += int(step.args["units"])
        elif step.action == "navigate":
            if self.loading_since is not None:
                self._log_load()
            if step.args["waypoint"] == self.haul.waypoint and (self.cycle_units_sold or self.cycle_units_delivered):
                self._finish_cycle()
        return detail

    def _log_load(self) -> None:
        assert self.facts is not None
        cargo, waited = self.facts.cargo, self._waited()
        goods = ", ".join(f"{i.symbol} {i.units}" for i in cargo.inventory)
        log.info(
            "%s loaded %d/%d in %s from %s: %s",
            self.symbol,
            cargo.units,
            cargo.capacity,
            secs(waited),
            ", ".join(sorted(self.loaded_by)) or "earlier transfers",
            goods,
            extra={"ship": self.symbol},
        )
        self.store.record_event(
            self.symbol,
            "load",
            {"units": cargo.units, "waited": round(waited), "from": sorted(self.loaded_by), "goods": goods},
        )
        self.loading_since = None
        self.loaded_by = set()
