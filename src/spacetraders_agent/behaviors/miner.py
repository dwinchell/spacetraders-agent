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

With ``transferToHauler`` the ship never leaves: it hands its cargo to whichever
hauler is loading at the same waypoint (see ``hauler.py``), gathers between
transfers, and rests when its hold is full and no hauler has room.

``decide()`` is pure and holds all the game logic. ``Miner`` adds the
actions and bookkeeping that ``Unloader`` does not already cover.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from spacetraders_agent.api import endpoints
from spacetraders_agent.api.errors import ApiError, AuthError, CooldownError, ErrorCode, SurveyError
from spacetraders_agent.api.models import Contract
from spacetraders_agent.behaviors.base import (
    NEVER_SELL,
    TIME_MARGIN,
    Phase,
    ShipFacts,
    Step,
    VisitState,
    go_to,
    log,
    secs,
)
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
from spacetraders_agent.orders.models import (
    GatherSpec,
    MineSpec,
    ShipOrders,
    ShipOrdersSpec,
    SiphonSpec,
    SurveySpec,
)
from spacetraders_agent.sched.task import Task
from spacetraders_agent.surveys import EXHAUSTED, EXPIRED, REJECTED, describe

SURVEY_ERROR_STATUS = {
    ErrorCode.SURVEY_EXHAUSTED: EXHAUSTED,
    ErrorCode.SURVEY_EXPIRED: EXPIRED,
    ErrorCode.SURVEY_VERIFICATION: REJECTED,
}


# --------------------------------------------------------------------------
# Pure decision logic
# --------------------------------------------------------------------------


def wanted_goods(spec: GatherSpec, contract: Contract | None) -> set[str]:
    wanted = set(spec.keep)
    if contract is not None:
        wanted |= contract.wanted_goods
    return wanted


def _wants_survey(surveying: SurveySpec | None, active_surveys: int) -> bool:
    return surveying is not None and active_surveys < surveying.max_active_surveys


def _transfer_step(facts: ShipFacts, berths: Sequence[Berth]) -> Step | None:
    for berth in berths:
        for item in facts.cargo.inventory:
            if item.symbol not in NEVER_SELL and berth.takes(item.symbol):
                units = min(item.units, berth.room)
                to_hold = f"{berth.cargo.units + units}/{berth.cargo.capacity}"
                args = {"symbol": item.symbol, "units": units, "to": berth.ship, "to_hold": to_hold}
                return Step("transfer", Phase.TRANSFER, args)
    return None


def _wait_for_hauler_step(facts: ShipFacts, spec: GatherSpec, berths: Sequence[Berth]) -> Step:
    hold = f"hold is full ({facts.cargo.units}/{facts.cargo.capacity})"
    if berths:
        goods = ", ".join(i.symbol for i in facts.cargo.inventory if i.symbol not in NEVER_SELL)
        reason = f"{hold} and the hauler here does not take {goods}"
    else:
        reason = f"{hold}; no hauler with room at {spec.waypoint}"
    return Step("await_hauler", Phase.WAIT_FOR_HAULER, reason=reason)


def _field_step(
    facts: ShipFacts,
    spec: GatherSpec,
    surveying: SurveySpec | None,
    survey: dict[str, Any] | None,
    active_surveys: int,
    contract: Contract | None,
    flight_mode: str,
    berths: Sequence[Berth],
) -> Step:
    if spec.keep and spec.jettison_others:
        wanted = wanted_goods(spec, contract)
        for item in facts.cargo.inventory:
            if item.symbol not in wanted and item.symbol not in NEVER_SELL:
                if facts.docked:
                    return Step("orbit", Phase.JETTISON)
                return Step("jettison", Phase.JETTISON, {"symbol": item.symbol, "units": item.units})

    if spec.transfer_to_hauler and gathered_units(facts):
        if facts.docked:
            return Step("orbit", Phase.TRANSFER)  # haulers load in orbit, and both ships must match
        step = _transfer_step(facts, berths)
        if step is not None:
            return step
        if gathered_units(facts) >= unload_threshold(facts, spec) or facts.cargo.units >= facts.cargo.capacity:
            if _wants_survey(surveying, active_surveys):
                return Step("survey", Phase.SURVEY, not_before=facts.cooldown_ready_at)
            return _wait_for_hauler_step(facts, spec, berths)
    elif gathered_units(facts) >= unload_threshold(facts, spec):
        return unload_route(facts, spec, contract, flight_mode)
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


def decide(
    facts: ShipFacts,
    orders: ShipOrdersSpec,
    visit: VisitState,
    survey: dict[str, Any] | None,
    active_surveys: int,
    contract: Contract | None,
    flight_mode: str,
    berths: Sequence[Berth] = (),
) -> Step:
    """Pick the next step from what we know. No I/O.

    ``survey`` is the stored survey to mine with (None for a plain extract),
    and ``active_surveys`` is how many usable surveys the store holds for the
    asteroid; a siphoning ship uses neither. ``berths`` are the haulers ready to
    take cargo at the ship's waypoint.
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

    step = delivery_step(facts, contract)
    if step is not None:
        return step

    at_market = facts.waypoint == spec.sell_market
    at_field = facts.waypoint == spec.waypoint

    def field() -> Step:
        return _field_step(facts, spec, surveying, survey, active_surveys, contract, flight_mode, berths)

    if at_market:
        step = market_step(facts, spec, visit, contract)
        if step is not None:
            return step
        if at_field:
            return field()
        return go_to(facts, spec.waypoint, to_field, flight_mode)

    if at_field:
        return field()

    # Somewhere else: after a delivery, a restart, or new orders.
    if gathered_units(facts) >= unload_threshold(facts, spec) and not spec.transfer_to_hauler:
        return unload_route(facts, spec, contract, flight_mode)
    return go_to(facts, spec.waypoint, to_field, flight_mode)


# --------------------------------------------------------------------------
# Runtime
# --------------------------------------------------------------------------


class Miner(Unloader):
    """Runs one ship's ``survey``, ``mine`` or ``siphon`` orders."""

    def __init__(
        self,
        orders: ShipOrders,
        scheduler: Any,
        store: Any,
        surveys: Any,
        prices: Any = None,
        zone: LoadingZone | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(orders, scheduler, store, prices, unloading=orders.spec.gather, **kwargs)
        self.mine: MineSpec | None = orders.spec.mine
        self.gather: MineSpec | SiphonSpec | None = orders.spec.gather
        self.surveying: SurveySpec | None = orders.spec.survey
        self.surveys = surveys
        self.zone = zone if zone is not None else LoadingZone()
        self.transfer_after = 0.0  # monotonic; pushed back while transfers keep failing
        self.transfer_failures = 0

    @property
    def stays_on_station(self) -> bool:
        return self.gather is not None and self.gather.transfer_to_hauler

    def _berths(self) -> list[Berth]:
        if self.gather is None or not self.stays_on_station or self.clock() < self.transfer_after:
            return []
        return self.zone.berths(self.gather.waypoint)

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
            self._berths(),
        )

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

    async def _perform(self, step: Step) -> None:
        now = self.clock()
        if step.action == "await_hauler":
            await self._wait_for_hauler(self.idle_seconds)
        elif step.action == "transfer":
            a = step.args
            with self.zone.loading(a["to"], a["symbol"], a["units"], self.symbol):
                await super()._perform(step)
        elif self.stays_on_station and step.not_before > now:
            # Cooling down. A hauler can arrive meanwhile, so do not queue the
            # call yet; decide again when one does, or when the cooldown ends.
            await self._wait_for_hauler(step.not_before - now)
        else:
            await super()._perform(step)

    async def _wait_for_hauler(self, timeout: float) -> None:
        pause = self.transfer_after - self.clock()  # above 0 after a refused transfer
        await self.zone.wait(min(timeout, pause) if pause > 0 else timeout)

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
        if step.action == "transfer":
            return endpoints.transfer(s, a["to"], a["symbol"], a["units"], p)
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
        elif action == "transfer":
            self.transfer_failures = 0
            a = step.args
            hold = f"hold {facts.cargo.units}/{facts.cargo.capacity}"
            detail = f"{a['symbol']} {a['units']} to {a['to']}, {hold}; {a['to']} {a['to_hold']}"
            self.store.record_event(self.symbol, "transfer", a)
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

    async def _handle_own_error(self, step: Step, exc: Exception) -> bool:
        if isinstance(exc, SurveyError):
            survey = step.args.get("survey")
            if survey:
                status = SURVEY_ERROR_STATUS.get(exc.code, REJECTED)  # type: ignore[call-overload]
                self.surveys.retire(survey.get("signature", ""), status)
                log.info("%s survey %s is %s", self.symbol, survey.get("signature", "")[:8], status)
            return True
        if step.action == "transfer" and isinstance(exc, ApiError) and not isinstance(exc, AuthError):
            await self._transfer_refused(exc)
            return True
        return await super()._handle_own_error(step, exc)

    async def _transfer_refused(self, exc: ApiError) -> None:
        """Keep gathering, and try again a little later each time it goes wrong in a row."""
        self.transfer_failures += 1
        delay = min(self.error_backoff, 2.0 ** min(self.transfer_failures - 1, 10))
        if isinstance(exc, CooldownError) and exc.remaining_seconds is not None:
            delay = exc.remaining_seconds + TIME_MARGIN
        log.warning("%s transfer refused: %s; trying again in %s", self.symbol, exc.message, secs(delay))
        if exc.code != ErrorCode.RESOURCE_LOCKED:
            await self.resync()  # our hold or our place may not be what we thought
        self.transfer_after = self.clock() + delay
