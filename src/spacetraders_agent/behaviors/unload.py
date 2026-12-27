"""Emptying a hold: what gathering ships and haulers share.

Deliver what the orders' contract needs, sell the rest at the orders' market
whatever the price, refuel, and drop what the market does not buy. The pure
functions pick the step; ``Unloader`` adds the API calls and the bookkeeping,
including the profit of each sale and each trip.
"""

from __future__ import annotations

import asyncio
import math
from typing import Any

from spacetraders_agent.api import endpoints
from spacetraders_agent.api.errors import ApiError, AuthError, ErrorCode
from spacetraders_agent.api.models import Contract
from spacetraders_agent.behaviors.base import (
    LOCK_RETRY_SECONDS,
    NEVER_SELL,
    Phase,
    ShipBehavior,
    ShipFacts,
    Step,
    VisitState,
    go_to,
    log,
    needs_fuel,
)
from spacetraders_agent.orders.models import GatherSpec, HaulSpec, ShipOrders
from spacetraders_agent.sched.task import Priority, Task

UnloadSpec = GatherSpec | HaulSpec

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


def unload_threshold(facts: ShipFacts, spec: UnloadSpec) -> int:
    return max(1, math.ceil(facts.cargo.capacity * spec.unload_at_cargo_fraction))


def delivery_step(facts: ShipFacts, contract: Contract | None) -> Step | None:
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


def market_step(facts: ShipFacts, spec: UnloadSpec, visit: VisitState, contract: Contract | None) -> Step | None:
    """Sell everything the market buys (whatever the price), refuel, drop the rest."""
    sellable = []
    for item in facts.cargo.inventory:
        if item.symbol in NEVER_SELL:
            continue
        spare = item.units - reserved_units(contract, item.symbol, item.units)
        if spare > 0:
            sellable.append((item.symbol, spare))
    wants_fuel = needs_fuel(facts, spec.refuel_below_fraction) and not visit.fuel_unavailable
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


def unload_route(
    facts: ShipFacts, spec: UnloadSpec, contract: Contract | None, flight_mode: str, reason: str = ""
) -> Step:
    """Full hold: deliver contract goods first, then sell the rest."""
    if contract is not None:
        for item in facts.cargo.inventory:
            destination = contract.destination_for(item.symbol)
            if destination is not None and destination != facts.waypoint:
                return go_to(facts, destination, Phase.GO_TO_DELIVERY, flight_mode, reason)
    assert spec.sell_market is not None
    return go_to(facts, spec.sell_market, Phase.GO_TO_MARKET, flight_mode, reason)


# --------------------------------------------------------------------------
# Runtime
# --------------------------------------------------------------------------


class Unloader(ShipBehavior):
    """A ship that sells and delivers what is in its hold."""

    def __init__(
        self,
        orders: ShipOrders,
        scheduler: Any,
        store: Any,
        prices: Any = None,
        *,
        unloading: UnloadSpec | None,
        **kwargs: Any,
    ) -> None:
        super().__init__(orders, scheduler, store, prices, **kwargs)
        self.unloading = unloading
        self.contract: Contract | None = None
        # Takings for the current trip, and the fuel cost per unit moved on
        # the last trip, which stands in for the cost of the goods we sell.
        self.cycle_credits = 0
        self.cycle_units_sold = 0
        self.cycle_units_delivered = 0  # counted for haulers only
        self.cost_per_unit: float | None = None

    async def _after_resync(self) -> None:
        await self._refresh_contract()

    async def _refresh_contract(self) -> None:
        if self.unloading is None or self.unloading.contract is None:
            self.contract = None
            return
        contract_id = self.unloading.contract.contract_id
        try:
            task = endpoints.get_contract(self.symbol, contract_id, self.priority)
            data = await self.scheduler.submit(self._with_timeout(task))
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

    def _task_for(self, step: Step) -> Task:
        s, a = self.symbol, step.args
        if step.action == "jettison":
            return endpoints.jettison(s, a["symbol"], a["units"], self.priority)
        if step.action == "deliver":
            return endpoints.deliver_contract(s, a["contract_id"], a["symbol"], a["units"], Priority.CONTRACTS)
        if step.action == "fulfill":
            return endpoints.fulfill_contract(s, a["contract_id"], Priority.CONTRACTS)
        return super()._task_for(step)

    def _applied(self, step: Step, data: dict[str, Any], now: float) -> str:
        action = step.action
        detail = ""
        if action == "sell":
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
        elif action == "jettison":
            detail = f"{step.args['symbol']} {step.args['units']}"
            self.store.record_event(self.symbol, "jettison", step.args)
        else:
            detail = super()._applied(step, data, now)
        return detail

    def _finish_cycle(self) -> None:
        self.cycles += 1
        profit = self.cycle_credits - self.cycle_fuel_cost
        log.info(
            "%s cycle %d: sold %d units for %d cr%s, fuel %d cr, profit %d cr",
            self.symbol,
            self.cycles,
            self.cycle_units_sold,
            self.cycle_credits,
            f", delivered {self.cycle_units_delivered} units" if self.cycle_units_delivered else "",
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
                "units_delivered": self.cycle_units_delivered,
                "fuel_cost": self.cycle_fuel_cost,
                "profit": profit,
            },
        )
        units = self.cycle_units_sold + self.cycle_units_delivered
        if units:
            self.cost_per_unit = self.cycle_fuel_cost / units
        self.cycle_credits = self.cycle_units_sold = self.cycle_units_delivered = self.cycle_fuel_cost = 0

    async def _handle_own_error(self, step: Step, exc: Exception) -> bool:
        if not isinstance(exc, ApiError) or isinstance(exc, AuthError):
            return False
        if exc.code == ErrorCode.RESOURCE_LOCKED:
            # Another ship's request was still using our credits, the contract
            # or this ship. Nothing happened, so ask again.
            await asyncio.sleep(min(LOCK_RETRY_SECONDS, self.error_backoff))
            return True
        if step.action in ("deliver", "fulfill"):
            self.message = f"contract step failed: {exc.message}"
            await self._refresh_contract()
            if step.action == "fulfill" and self.contract is not None and not self.contract.fulfilled:
                # Avoid retrying a fulfil that keeps failing.
                self.contract = None
            return True
        return False
