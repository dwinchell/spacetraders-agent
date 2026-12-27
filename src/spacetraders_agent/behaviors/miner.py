"""Survey, mine and siphon behavior.

A ShipOrders object can ask a ship to survey, to mine, or both, or to siphon.
A survey-only ship parks at its asteroid and keeps the shared survey store
topped up; a mining ship uses the best stored survey for its asteroid,
whichever ship made it. With both set, the ship surveys whenever the store runs
low and mines in between. A siphoning ship runs the same loop as a mining one,
at a gas giant and without surveys.

Loop: go to the asteroid or gas giant -> survey (if ordered) -> extract or
siphon until the hold reaches the unload threshold, dropping unwanted goods as
they come in -> deliver contract goods (if the orders name a contract) -> sell
the rest at the orders' sell market (always, whatever the price) -> refuel ->
repeat.

``decide()`` is pure and holds all the game logic. ``Miner`` adds the
actions and bookkeeping that ``ShipBehavior`` does not already cover.
"""

from __future__ import annotations

import math
from typing import Any

from spacetraders_agent.api import endpoints
from spacetraders_agent.api.errors import ApiError, AuthError, ErrorCode, SurveyError
from spacetraders_agent.api.models import Contract
from spacetraders_agent.behaviors.base import (
    NEVER_SELL,
    Phase,
    ShipBehavior,
    ShipFacts,
    Step,
    VisitState,
    go_to,
    log,
    needs_fuel,
    secs,
)
from spacetraders_agent.orders.models import (
    GatherSpec,
    MineSpec,
    ShipOrders,
    ShipOrdersSpec,
    SiphonSpec,
    SurveySpec,
)
from spacetraders_agent.sched.task import Priority, Task
from spacetraders_agent.surveys import EXHAUSTED, EXPIRED, REJECTED, describe

SURVEY_ERROR_STATUS = {
    ErrorCode.SURVEY_EXHAUSTED: EXHAUSTED,
    ErrorCode.SURVEY_EXPIRED: EXPIRED,
    ErrorCode.SURVEY_VERIFICATION: REJECTED,
}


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


def wanted_goods(spec: GatherSpec, contract: Contract | None) -> set[str]:
    wanted = set(spec.keep)
    if contract is not None:
        wanted |= contract.wanted_goods
    return wanted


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


class Miner(ShipBehavior):
    """Runs one ship's ``survey``, ``mine`` or ``siphon`` orders."""

    def __init__(
        self, orders: ShipOrders, scheduler: Any, store: Any, surveys: Any, prices: Any = None, **kwargs: Any
    ) -> None:
        super().__init__(orders, scheduler, store, prices, **kwargs)
        self.mine: MineSpec | None = orders.spec.mine
        self.gather: MineSpec | SiphonSpec | None = orders.spec.gather
        self.surveying: SurveySpec | None = orders.spec.survey
        self.surveys = surveys
        self.contract: Contract | None = None
        # Takings for the current trip, and the fuel cost per unit sold on
        # the last trip, which stands in for the cost of the goods we sell.
        self.cycle_credits = 0
        self.cycle_units_sold = 0
        self.cost_per_unit: float | None = None

    def _decide(self) -> Step:
        assert self.facts is not None
        return decide(
            self.facts,
            self.spec,
            self.visit,
            self._pick_survey(),
            self._active_surveys(),
            self.contract,
            self.flight_mode_override or self.spec.flight_mode,
        )

    async def _after_resync(self) -> None:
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

    def _task_for(self, step: Step) -> Task:
        s, p, a = self.symbol, self.priority, step.args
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
        if step.action == "deliver":
            return endpoints.deliver_contract(s, a["contract_id"], a["symbol"], a["units"], Priority.CONTRACTS)
        if step.action == "fulfill":
            return endpoints.fulfill_contract(s, a["contract_id"], Priority.CONTRACTS)
        return super()._task_for(step)

    def _applied(self, step: Step, data: dict[str, Any], now: float) -> str:
        assert self.facts is not None
        facts, action = self.facts, step.action
        cooldown = f"cooldown {secs(facts.cooldown_ready_at - now)}"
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
            if (
                action == "navigate"
                and self.gather is not None
                and step.args["waypoint"] == self.gather.waypoint
                and self.cycle_credits
            ):
                self._finish_cycle()
        return detail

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

    async def _handle_own_error(self, step: Step, exc: Exception) -> bool:
        if isinstance(exc, SurveyError):
            survey = step.args.get("survey")
            if survey:
                status = SURVEY_ERROR_STATUS.get(exc.code, REJECTED)  # type: ignore[call-overload]
                self.surveys.retire(survey.get("signature", ""), status)
                log.info("%s survey %s is %s", self.symbol, survey.get("signature", "")[:8], status)
            return True
        if step.action in ("deliver", "fulfill") and isinstance(exc, ApiError) and not isinstance(exc, AuthError):
            self.message = f"contract step failed: {exc.message}"
            await self._refresh_contract()
            if step.action == "fulfill" and self.contract is not None and not self.contract.fulfilled:
                # Avoid retrying a fulfil that keeps failing.
                self.contract = None
            return True
        return False
