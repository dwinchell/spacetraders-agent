"""Explorer behavior: chart places, read markets and shipyards, and jump to new systems.

``decide()`` looks at the ship and at the shared ``StarMap`` and returns the
next step. What is public is read from wherever the ship is, so the ship only
flies or jumps to a place where it has to be present to learn something.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
from typing import Any

from spacetraders_agent.api import endpoints
from spacetraders_agent.api.endpoints import system_of
from spacetraders_agent.api.errors import RESYNC_CODES, ApiError, AuthError, CooldownError, ErrorCode
from spacetraders_agent.api.models import Market, Shipyard, Waypoint
from spacetraders_agent.behaviors.base import Phase, ShipBehavior, ShipFacts, Step, VisitState, go_to, needs_fuel, secs
from spacetraders_agent.orders.models import ExploreSpec, ShipOrders
from spacetraders_agent.prices import MarketSummary, PriceCache
from spacetraders_agent.sched.task import Task
from spacetraders_agent.starmap import JUMP_GATE, MARKETPLACE, SHIPYARD, UNCHARTED, Place, StarMap, SystemMap

log = logging.getLogger(__name__)

REST_SECONDS = 600.0  # how long to rest before looking for new work
CLAIM_WAIT_SECONDS = 2.0  # how long to wait for another ship that is reading what we need
GATE_RECHECK_SECONDS = 1800.0  # how often to see whether an unfinished gate is built
LOCK_RETRY_SECONDS = 1.0  # another ship's request holds our credits

# What a ship learns by being at a place, and the action that reads it.
READS = {MARKETPLACE: "get_market", SHIPYARD: "get_shipyard", JUMP_GATE: "get_jump_gate"}
# The same from afar. A market's goods, but not its prices, are public.
PUBLIC_READS = {MARKETPLACE: "read_market", SHIPYARD: "read_shipyard", JUMP_GATE: "read_jump_gate"}


@dataclass
class ExplorerVisit(VisitState):
    chart_is_stale: bool = False  # someone else charted this place first: read it again
    cannot_jump: str = ""  # why the last jump from here was refused


@dataclass(frozen=True)
class Known:
    """What decide() may look at besides the ship and its orders. All of it is in memory."""

    map: StarMap
    markets: Mapping[str, MarketSummary]
    shipyards: Mapping[str, float | None]  # how old the prices are, in seconds; None = never seen
    now: float  # monotonic
    wall_ts: float
    start_system: str | None = None  # where hops are counted from; None = not looked up yet
    own_place: str | None = None  # the place this ship already chose
    own_system: str | None = None  # and the system, which can be the one it is leaving for
    # What other explorers are working on.
    claimed: AbstractSet[str] = frozenset()  # places they are at or flying to
    claimed_systems: AbstractSet[str] = frozenset()
    being_read: AbstractSet[str] = frozenset()  # systems and places they are asking the server for
    refused: AbstractSet[tuple[str, str]] = frozenset()  # (action, symbol) not to ask for again

    def price_age(self, waypoint: str) -> float | None:
        market = self.markets.get(waypoint)
        return market.age if market is not None else None


@dataclass(frozen=True)
class Plan:
    """A step, and what other explorers should leave to this ship."""

    step: Step
    place: str | None = None
    system: str | None = None
    reading: str | None = None


# --------------------------------------------------------------------------
# What there is to learn
# --------------------------------------------------------------------------


def lessons(place: Place, explore: ExploreSpec, known: Known, revisit: bool = False) -> list[str]:
    """Actions that teach us something new, but only with the ship at ``place``; in the order to do them.

    ``revisit`` also counts prices that have grown older than the orders allow.
    """
    current = explore.current_system
    wanted: list[str] = list(current.visit) if current is not None else []
    if explore.new_systems is not None and JUMP_GATE not in wanted:
        wanted.append(JUMP_GATE)  # without the gate's links there is no way on
    max_age = current.revisit_prices_after_minutes if current is not None and revisit else None

    found = []
    for kind in wanted:
        if kind == MARKETPLACE and MARKETPLACE in place.traits:
            age = known.price_age(place.symbol)
        elif kind == SHIPYARD and SHIPYARD in place.traits:
            age = known.shipyards.get(place.symbol)
        elif kind == JUMP_GATE and place.is_gate:
            age = 0.0 if place.symbol in known.map.links else None
        else:
            continue
        if age is None or (max_age is not None and age > max_age * 60):
            found.append(READS[kind])
    found = [action for action in found if (action, place.symbol) not in known.refused]

    chart = current.chart if current is not None else True
    can_chart = chart and not place.charted and ("chart", place.symbol) not in known.refused
    if can_chart and (found or UNCHARTED in wanted):
        found.insert(0, "chart")  # first, because it can reveal a market or shipyard
    return found


def _rank(actions: list[str], explore: ExploreSpec) -> int:
    """Where a place comes in the ``visit`` order, to settle ties."""
    visit: list[str] = list(explore.current_system.visit) if explore.current_system is not None else []
    kinds = {"chart": UNCHARTED, **{action: kind for kind, action in READS.items()}}
    return min((visit.index(kinds[a]) for a in actions if kinds[a] in visit), default=len(visit))


def _public_reads(info: SystemMap, known: Known, gate_only: bool = False) -> Iterator[Step]:
    """Reads of a system that need no ship there and that nobody has done yet."""
    for place in [info.gate] if gate_only else info.places.values():
        if place is None or not place.charted:
            continue
        if place.is_gate:
            if place.symbol not in known.map.links:
                yield _public_read(JUMP_GATE, place)
            elif place.under_construction and known.wall_ts - place.seen_ts > GATE_RECHECK_SECONDS:
                yield Step("get_waypoint", Phase.READ_MAP, {"waypoint": place.symbol})
        if gate_only:
            continue
        if MARKETPLACE in place.traits and place.symbol not in known.markets:
            yield _public_read(MARKETPLACE, place)
        if SHIPYARD in place.traits and place.symbol not in known.shipyards:
            yield _public_read(SHIPYARD, place)


def _public_read(kind: str, place: Place) -> Step:
    return Step(PUBLIC_READS[kind], Phase.READ_MAP, {"waypoint": place.symbol})


def _read_target(step: Step) -> str:
    return step.args.get("waypoint") or step.args["system"]


def _read_system(system: str, known: Known, gate_only: bool = False) -> Step | None:
    """The next read, from afar, that adds to the map of ``system``; None when there is nothing to read.

    While other explorers are doing the last ones, that is a short wait.
    """
    info = known.map.systems.get(system)
    if info is None:
        steps = iter([Step("list_system", Phase.READ_MAP, {"system": system})])
    else:
        steps = _public_reads(info, known, gate_only)
    waiting = False
    for step in steps:
        target = _read_target(step)
        if (step.action, target) in known.refused:
            continue
        if target not in known.being_read:
            return step
        waiting = True
    return Step("wait", Phase.READ_MAP, not_before=known.now + CLAIM_WAIT_SECONDS) if waiting else None


def is_explored(info: SystemMap, explore: ExploreSpec, known: Known) -> bool:
    return not any(lessons(place, explore, known) for place in info.places.values())


# --------------------------------------------------------------------------
# Getting there
# --------------------------------------------------------------------------


def fuel_cost(distance: float, mode: str) -> int:
    if mode == "DRIFT":
        return 1
    return max(1, round(distance)) * (2 if mode == "BURN" else 1)


def _stations(info: SystemMap, known: Known) -> list[Place]:
    """Places known to sell fuel, apart from those that just refused to."""
    return [
        p
        for p in info.places.values()
        if p.symbol in known.markets
        and known.markets[p.symbol].sells_fuel
        and ("refuel", p.symbol) not in known.refused
    ]


def travel(facts: ShipFacts, info: SystemMap, target: Place, phase: Phase, mode: str, known: Known) -> Step:
    """Fly to ``target``, refuelling first when needed so that the ship can also get away from it."""
    if facts.fuel.capacity == 0:  # probes fly without fuel
        return go_to(facts, target.symbol, phase, mode)
    here, fuel, capacity = info.places[facts.waypoint], facts.fuel.current, facts.fuel.capacity
    stations = _stations(info, known)
    # What must be left on arrival: enough to reach fuel again, or at least to drift.
    reserve = min((fuel_cost(target.distance_to(s), "CRUISE") for s in stations if s != target), default=1)
    if target in stations:
        reserve = 0

    if mode != "DRIFT":
        for m in dict.fromkeys((mode, "STEALTH" if mode == "STEALTH" else "CRUISE")):
            if fuel_cost(here.distance_to(target), m) + reserve <= fuel:
                return go_to(facts, target.symbol, phase, m)
        if here in stations and fuel < capacity:
            return _refuel(facts, f"for the flight to {target.symbol}")
        # Detour only where a full tank is then enough, or the ship could go from station to station forever.
        useful = [
            s
            for s in stations
            if s != here
            and fuel_cost(here.distance_to(s), "CRUISE") <= fuel
            and fuel_cost(s.distance_to(target), "CRUISE") + reserve <= capacity
        ]
        if useful:
            station = min(useful, key=lambda s: (here.distance_to(s), s.symbol))
            return go_to(facts, station.symbol, Phase.GO_TO_FUEL, "CRUISE", f"refuelling before {target.symbol}")
    if fuel <= 1 and here in stations:
        return _refuel(facts)
    if fuel == 0:
        return Step("idle", Phase.IDLE, reason=f"out of fuel at {here.symbol}")
    if fuel == 1 and target not in stations and stations:
        # The last unit is for reaching fuel.
        station = min(stations, key=lambda s: (here.distance_to(s), s.symbol))
        return go_to(facts, station.symbol, Phase.GO_TO_FUEL, "DRIFT", "drifting to the nearest fuel")
    return go_to(facts, target.symbol, phase, "DRIFT", f"drifting to {target.symbol} to save fuel")


def _refuel(facts: ShipFacts, reason: str = "") -> Step:
    return Step("refuel" if facts.docked else "dock", Phase.REFUEL, reason=reason)


# --------------------------------------------------------------------------
# The decision
# --------------------------------------------------------------------------


def decide(
    facts: ShipFacts,
    explore: ExploreSpec,
    visit: ExplorerVisit,
    known: Known,
    flight_mode: str = "CRUISE",
    drifting: bool = False,  # the server said there is too little fuel to fly normally
) -> Plan:
    """The next step. Pure: everything it needs is in the arguments."""
    here_system = facts.system if explore.new_systems is not None else None

    def plan(step: Step, place: str | None = known.own_place) -> Plan:
        return Plan(step, place, here_system)

    def read(step: Step) -> Plan:
        # Reading claims no system: a ship that only looks around from here should not keep others away.
        return Plan(step, known.own_place, known.own_system, _read_target(step) if step.action != "wait" else None)

    if facts.nav_status == "IN_TRANSIT":
        wait = Step("wait", Phase.GO_TO_PLACE, not_before=facts.arrival_at)
        return Plan(wait, known.own_place or facts.destination, known.own_system or here_system)
    if explore.new_systems is not None and known.start_system is None:
        return plan(Step("get_player", Phase.READ_MAP))

    # Know the system the ship is in before going anywhere.
    info = known.map.systems.get(facts.system)
    here = info.places.get(facts.waypoint) if info is not None else None
    if info is None or here is None:
        # No list yet, or one so old that this place is not in it.
        if ("list_system", facts.system) in known.refused:
            return plan(Step("idle", Phase.IDLE, reason=f"cannot list the places in {facts.system}"), None)
        if facts.system in known.being_read:
            return read(Step("wait", Phase.READ_MAP, not_before=known.now + CLAIM_WAIT_SECONDS))
        return read(Step("list_system", Phase.READ_MAP, {"system": facts.system}))
    if visit.chart_is_stale:
        return plan(Step("get_waypoint", Phase.VISIT, {"waypoint": here.symbol}), here.symbol)

    # What only a ship at this place can learn.
    mode = "DRIFT" if drifting else flight_mode
    if here.symbol not in known.claimed:
        for action in lessons(here, explore, known):
            return plan(_lesson(action, here), here.symbol)
    unread = _read_system(facts.system, known)
    if unread is not None:
        return read(unread)

    if here in _stations(info, known) and needs_fuel(facts, 1.0 if drifting else explore.refuel_below_fraction):
        return plan(_refuel(facts))

    todo = {p.symbol: found for p in info.places.values() if (found := lessons(p, explore, known))}
    free = [info.places[s] for s in todo if s not in known.claimed]

    current = explore.current_system
    if (
        current is not None
        and current.scan
        and facts.has_sensor_array
        and facts.cooldown_ready_at <= known.now
        and ("scan_waypoints", here.symbol) not in known.refused
        and any(p.unknown for p in info.places.values())
    ):
        if facts.docked:
            return plan(Step("orbit", Phase.SCAN))
        return plan(Step("scan_waypoints", Phase.SCAN))

    if free:
        target = _nearest(free, here, todo, explore, known.own_place)
        phase = Phase.GO_TO_GATE if target.is_gate else Phase.GO_TO_PLACE
        return plan(travel(facts, info, target, phase, mode, known), target.symbol)

    blocked = ""
    if explore.new_systems is not None:
        onward, blocked = _leave(facts, info, explore, visit, known, mode)
        if isinstance(onward, Step):
            return read(onward)
        if onward is not None:
            return onward

    if current is not None and current.revisit_prices_after_minutes is not None:
        stale = {p.symbol: found for p in info.places.values() if (found := lessons(p, explore, known, revisit=True))}
        places = [info.places[s] for s in stale if s not in known.claimed]
        if places:
            target = _nearest(places, here, stale, explore, known.own_place)
            if target == here:
                return plan(_lesson(stale[here.symbol][0], here), here.symbol)
            return plan(travel(facts, info, target, Phase.GO_TO_PLACE, mode, known), target.symbol)

    if todo:
        reason = f"other ships are on their way to the last {len(todo)} places in {info.symbol}"
    else:
        reason = blocked or f"nothing left to explore in {info.symbol}"
    return plan(Step("idle", Phase.IDLE, reason=reason), None)


def _lesson(action: str, here: Place) -> Step:
    return Step(action, Phase.VISIT, {"waypoint": here.symbol})


def _nearest(
    places: list[Place], here: Place, actions: dict[str, list[str]], explore: ExploreSpec, chosen: str | None
) -> Place:
    # Stay with the place already chosen: after a detour for fuel another one
    # can be nearer, and switching could send the ship back and forth.
    for place in places:
        if place.symbol == chosen:
            return place
    return min(places, key=lambda p: (here.distance_to(p), _rank(actions[p.symbol], explore), p.symbol))


# --------------------------------------------------------------------------
# Leaving for another system
# --------------------------------------------------------------------------


def _leave(
    facts: ShipFacts, info: SystemMap, explore: ExploreSpec, visit: ExplorerVisit, known: Known, mode: str
) -> tuple[Plan | Step | None, str]:
    """The way to a system that needs a ship, a read that is needed first, or why there is neither."""
    assert explore.new_systems is not None and known.start_system is not None
    limits = explore.new_systems
    reach = known.map.hops_from(known.start_system, limits.max_hops)
    gate = info.gate
    blocked = ""
    if gate is None:
        blocked = f"{info.symbol} has no jump gate"
    elif gate.under_construction:
        blocked = f"the jump gate {gate.symbol} is still under construction"
    elif gate.symbol not in known.map.links:
        blocked = f"the connections of {gate.symbol} are not known"
    else:
        found = _next_system(info.symbol, reach, explore, known)
        if isinstance(found, Step):
            return found, ""
        if found is not None:
            target, first_gate = found
            step = _to_gate(facts, info, gate, explore.refuel_below_fraction, mode, known)
            if step is None:
                step = _jump(facts, gate, first_gate, limits.max_jump_cost, visit, known)
            return Plan(step, None, target), ""

    # Nowhere to go. The rest of the neighbourhood is public, so read it from here.
    for system in reach:
        step = _read_system(system, known)
        if step is not None:
            return step, ""
    return None, blocked or f"no unexplored system left within {limits.max_hops} jumps of {known.start_system}"


def _next_system(
    start: str, reach: Mapping[str, int], explore: ExploreSpec, known: Known
) -> Step | tuple[str, str] | None:
    """The nearest system where a ship has something to learn, with the first gate to jump to.

    Works outward one jump at a time. Returns a read instead while the systems
    at the current distance are not on the map yet.
    """
    first: dict[str, str] = {start: ""}  # system -> first gate on the way there
    level = [start]
    while level:
        following: list[str] = []
        for system in level:
            for gate in known.map.linked_gates(system):
                neighbour = system_of(gate)
                if neighbour in first or neighbour not in reach or ("jump", gate) in known.refused:
                    continue
                first[neighbour] = first[system] or gate
                following.append(neighbour)
        open_systems = []
        for system in following:
            step = _read_system(system, known, gate_only=True)
            if step is not None:
                return step
            info = known.map.systems.get(system)
            if info is not None and info.gate is not None and not info.gate.under_construction:
                open_systems.append(info)
        free = [i for i in open_systems if i.symbol not in known.claimed_systems]
        choices = [i for i in free if not is_explored(i, explore, known)]
        if choices:
            best = min(choices, key=lambda i: (-sum(not p.charted for p in i.places.values()), i.symbol))
            return best.symbol, first[best.symbol]
        level = [i.symbol for i in open_systems]
    return None


def _to_gate(facts: ShipFacts, info: SystemMap, gate: Place, fraction: float, mode: str, known: Known) -> Step | None:
    """Fly to the gate with a tank that is fit for a jump, because the next system may sell no fuel.

    None once the ship is there and ready.
    """
    here, fuel, capacity = info.places[facts.waypoint], facts.fuel.current, facts.fuel.capacity

    def left(start: Place, tank: int) -> int:
        """Fuel left at the gate after flying there from ``start``."""
        if start == gate:
            return tank
        cost = fuel_cost(start.distance_to(gate), "CRUISE")
        return tank - cost if cost <= tank else tank - 1

    def fly(target: Place, phase: Phase, reason: str = "") -> Step:
        distance = here.distance_to(target)
        if mode == "BURN" and fuel - fuel_cost(distance, mode) >= capacity * fraction:
            return go_to(facts, target.symbol, phase, mode, reason)
        fits = mode != "DRIFT" and fuel_cost(distance, "CRUISE") <= fuel
        slow = "STEALTH" if mode == "STEALTH" else "CRUISE"
        return go_to(facts, target.symbol, phase, slow if fits else "DRIFT", reason)

    stations = _stations(info, known)
    if capacity > 0 and left(here, fuel) < capacity * fraction and stations:
        if here in stations and fuel < capacity:
            return _refuel(facts, "before a jump")
        best = max(stations, key=lambda s: (left(s, capacity), -here.distance_to(s), s.symbol))
        # Going there must leave the ship better off, or it would go back and forth.
        if left(best, capacity) > left(here, fuel) and best != here and fuel > 0:
            return fly(best, Phase.GO_TO_FUEL, "refuelling before a jump")
    if here == gate:
        return None
    if capacity > 0 and fuel == 0:
        return Step("idle", Phase.IDLE, reason=f"out of fuel at {here.symbol}")
    return fly(gate, Phase.GO_TO_GATE)


def _jump(facts: ShipFacts, gate: Place, to_gate: str, max_cost: int, visit: ExplorerVisit, known: Known) -> Step:
    """Jump from the gate the ship is at, if the price allows it."""
    if facts.cooldown_ready_at > known.now:
        return Step("wait", Phase.JUMP, not_before=facts.cooldown_ready_at, reason="waiting for the cooldown")
    if visit.cannot_jump:
        return Step("idle", Phase.IDLE, reason=visit.cannot_jump)
    if ("get_market", gate.symbol) in known.refused:
        return Step("idle", Phase.IDLE, reason=f"cannot see what a jump from {gate.symbol} costs")
    if visit.market is None:
        return Step("get_market", Phase.JUMP, {"waypoint": gate.symbol})
    price = next((g.purchase_price for g in visit.market.trade_goods if g.symbol == "ANTIMATTER"), None)
    if price is None:
        return Step("idle", Phase.IDLE, reason=f"cannot see what a jump from {gate.symbol} costs")
    if price > max_cost:
        return Step("idle", Phase.IDLE, reason=f"a jump costs {price} cr, over the limit of {max_cost}")
    if facts.docked:
        return Step("orbit", Phase.JUMP)
    return Step("jump", Phase.JUMP, {"gate": to_gate, "price": price}, reason=f"to {system_of(to_gate)}")


# --------------------------------------------------------------------------
# Running it
# --------------------------------------------------------------------------


class Explorer(ShipBehavior):
    """Runs one exploring ship and fills in the shared map."""

    visit: ExplorerVisit

    def __init__(
        self,
        orders: ShipOrders,
        scheduler: Any,
        store: Any,
        prices: PriceCache | None = None,
        starmap: StarMap | None = None,
        *,
        idle_seconds: float = REST_SECONDS,
        **options: Any,
    ) -> None:
        if orders.spec.explore is None:
            raise ValueError(f"{orders.metadata.name}: an Explorer needs spec.explore")
        self.explore: ExploreSpec = orders.spec.explore
        self.map = starmap if starmap is not None else StarMap(store.connection)
        new_systems = self.explore.new_systems
        self.start_system = new_systems.start_system if new_systems is not None else None
        self.refused: set[tuple[str, str]] = set()
        super().__init__(orders, scheduler, store, prices, idle_seconds=idle_seconds, **options)

    def _new_visit(self) -> ExplorerVisit:
        return ExplorerVisit()

    async def run(self) -> None:
        try:
            await super().run()
        finally:
            self.map.release(self.symbol)

    def _known(self) -> Known:
        return Known(
            map=self.map,
            markets=self.prices.summaries(self.wall_clock()),
            shipyards=self.shipyards.ages(self.wall_clock()),
            now=self.clock(),
            wall_ts=self.wall_clock().timestamp(),
            start_system=self.start_system,
            own_place=self.map.claimed_by(self.symbol, "place"),
            own_system=self.map.claimed_by(self.symbol, "system"),
            claimed=self.map.claimed_by_others(self.symbol, "place"),
            claimed_systems=self.map.claimed_by_others(self.symbol, "system"),
            being_read=self.map.claimed_by_others(self.symbol, "reading"),
            refused=self.refused,
        )

    def _decide(self) -> Step:
        assert self.facts is not None
        known = self._known()
        self._note_explored(known)
        drifting = self.flight_mode_override == "DRIFT"
        plan = decide(self.facts, self.explore, self.visit, known, self.spec.flight_mode, drifting)
        # Claimed before anything is awaited, so no other explorer can pick the same place in between.
        # A resting ship claims nothing: whoever can go on should.
        if plan.step.action == "idle":
            self.map.release(self.symbol)
        else:
            self.map.claim(self.symbol, place=plan.place, system=plan.system, reading=plan.reading)
        if self.facts.nav_status == "IN_TRANSIT" and self.phase in _FLYING:
            return replace(plan.step, phase=self.phase)
        return plan.step

    def _note_explored(self, known: Known) -> None:
        assert self.facts is not None
        info = self.map.systems.get(self.facts.system)
        if self.explore.current_system is None or info is None or info.explored_ts is not None:
            return
        if _read_system(info.symbol, known) is not None or not is_explored(info, self.explore, known):
            return
        self.map.mark_explored(info.symbol, self.wall_clock())
        places = info.places.values()
        summary: dict[str, Any] = {
            "system": info.symbol,
            "places": len(places),
            "markets": sum(MARKETPLACE in p.traits for p in places),
            "shipyards": sum(SHIPYARD in p.traits for p in places),
            "uncharted": sum(not p.charted for p in places),
        }
        log.info(
            "%s explored %s: %s places, %s markets, %s shipyards, %s still uncharted",
            self.symbol,
            *summary.values(),
            extra={"ship": self.symbol},
        )
        self.store.record_event(self.symbol, "explored", summary)

    async def step_once(self) -> Step:
        step = await super().step_once()
        if step.action == "idle":
            # Look again with fresh eyes: prices move, gates get built, ships leave.
            self.visit = self._new_visit()
            self.refused = {(action, symbol) for action, symbol in self.refused if action in _NEEDS_A_SHIP}
        return step

    # -- steps ---------------------------------------------------------------

    def _task_for(self, step: Step) -> Task:
        s, p, a = self.symbol, self.priority, step.args
        if step.action == "read_market":
            return endpoints.get_market(s, a["waypoint"], p)
        if step.action == "read_shipyard":
            return endpoints.get_shipyard(s, a["waypoint"], p)
        if step.action in ("get_jump_gate", "read_jump_gate"):
            return endpoints.get_jump_gate(s, a["waypoint"], p)
        if step.action == "get_waypoint":
            return endpoints.get_waypoint(s, a["waypoint"], p)
        if step.action == "chart":
            return endpoints.chart(s, p)
        if step.action == "scan_waypoints":
            return endpoints.scan_waypoints(s, p)
        if step.action == "jump":
            return endpoints.jump(s, a["gate"], p)
        if step.action == "get_player":
            return endpoints.get_player()
        return super()._task_for(step)

    async def _perform(self, step: Step) -> None:
        if step.action == "list_system":
            await self._list_system(step.args["system"])
        else:
            await super()._perform(step)

    async def _list_system(self, symbol: str) -> None:
        """Read every page of a system's places, and store them only when all of them are in."""
        s, p = self.symbol, self.priority
        system = await self.scheduler.submit(self._with_timeout(endpoints.get_system(s, symbol, p)))
        places: list[Waypoint] = []
        page = 1
        while True:
            rows = await self.scheduler.submit(self._with_timeout(endpoints.list_waypoints(s, symbol, page, p)))
            places += [Waypoint.model_validate(row) for row in rows]
            if len(rows) < endpoints.PAGE_SIZE:
                break
            page += 1
        if self.facts is not None and symbol == self.facts.system:
            if self.facts.waypoint not in {place.symbol for place in places}:
                self.refused.add(("list_system", symbol))  # rest before asking again
        info = self.map.record_system(
            symbol, system["type"], system["x"], system["y"], places, self.wall_clock(), self.symbol
        )
        uncharted = sum(not place.charted for place in info.places.values())
        log.info(
            "%s list_system %s: %d places, %d uncharted (%d pages)",
            self.symbol,
            symbol,
            len(info.places),
            uncharted,
            page,
            extra={"ship": self.symbol},
        )

    def _applied(self, step: Step, data: dict[str, Any], now: float) -> str:
        assert self.facts is not None
        action, wall = step.action, self.wall_clock()
        waypoint = step.args.get("waypoint", self.facts.waypoint)
        if action == "read_market":
            view = self.prices.record(Market.model_validate(data), wall, self.symbol)
            return f"{waypoint} from afar: {len(view.goods)} goods"
        if action == "read_shipyard":
            yard = Shipyard.model_validate(data)
            self.shipyards.record(yard, wall, self.symbol)
            return f"{waypoint} from afar: sells {', '.join(t.type for t in yard.ship_types) or 'nothing'}"
        if action in ("get_jump_gate", "read_jump_gate"):
            links = [str(link) for link in data.get("connections", [])]
            self.map.record_gate(waypoint, links, wall, self.symbol)
            return f"{waypoint}{'' if action == 'get_jump_gate' else ' from afar'}: {len(links)} connections"
        if action == "get_waypoint":
            self.visit.chart_is_stale = False
            return self._record_place(Waypoint.model_validate(data))
        if action == "chart":
            detail = self._record_place(Waypoint.model_validate(data["waypoint"]))
            info = self.map.systems[self.facts.system]
            left = sum(not p.charted for p in info.places.values())
            self.store.record_event(self.symbol, "chart", {"waypoint": waypoint})
            return f"{detail}; {left} uncharted left; credits {(data.get('agent') or {}).get('credits')}"
        if action == "scan_waypoints":
            self.refused.add((action, self.facts.waypoint))  # another scan from here would show the same
            found = [Waypoint.model_validate(row) for row in data.get("waypoints", [])]
            # The scan can reach past what we have listed; a listing has more detail anyway.
            places = self.map.record_places(
                [w for w in found if self.map.place(w.symbol) is not None], wall, self.symbol, scanned=True
            )
            uncharted = sum(not p.charted for p in places)
            cooldown = secs(self.facts.cooldown_ready_at - now)
            return f"at {self.facts.waypoint}: {len(places)} places, {uncharted} uncharted; cooldown {cooldown}"
        if action == "jump":
            self.visit = self._new_visit()
            tx = data.get("transaction") or {}
            self.store.record_event(self.symbol, "jump", {"to": step.args["gate"], **tx})
            return (
                f"to {step.args['gate']} for {tx.get('totalPrice')} cr; cooldown "
                f"{secs(self.facts.cooldown_ready_at - now)}; credits {(data.get('agent') or {}).get('credits')}"
            )
        if action == "get_player":
            self.start_system = system_of(data["headquarters"])
            return f"headquarters are in {self.start_system}"
        detail = super()._applied(step, data, now)
        prices = {"get_market": "tradeGoods", "get_shipyard": "ships"}.get(action)
        if prices is not None and not data.get(prices):
            self.refused.add((action, waypoint))  # no prices though the ship is there: do not ask forever
        return detail

    def _record_place(self, waypoint: Waypoint) -> str:
        place = self.map.record_places([waypoint], self.wall_clock(), self.symbol)[0]
        return f"{place.symbol}: {', '.join(sorted(place.traits)) or 'no traits'}"

    # -- errors --------------------------------------------------------------

    async def _handle_own_error(self, step: Step, exc: Exception) -> bool:
        assert self.facts is not None
        if not isinstance(exc, ApiError) or isinstance(exc, (AuthError, CooldownError)) or exc.status >= 500:
            return False
        code = exc.code
        if code == ErrorCode.RESOURCE_LOCKED:
            await asyncio.sleep(min(LOCK_RETRY_SECONDS, self.error_backoff))
            return True
        if code in RESYNC_CODES or exc.status == 429:
            return False
        if step.action == "chart" and code == ErrorCode.WAYPOINT_CHARTED:
            self.visit.chart_is_stale = True
            self.refused.add(("chart", self.facts.waypoint))
            return True
        if step.action == "jump":
            if code == ErrorCode.JUMP_ORIGIN_UNDER_CONSTRUCTION:
                self.map.set_under_construction(self.facts.waypoint, True, self.wall_clock())
            elif code == ErrorCode.JUMP_DESTINATION_UNDER_CONSTRUCTION:
                self.map.set_under_construction(step.args["gate"], True, self.wall_clock())
            elif code in (ErrorCode.MARKET_INSUFFICIENT_CREDITS, ErrorCode.JUMP_MISSING_ANTIMATTER):
                self.visit.cannot_jump = f"cannot buy the antimatter for a jump: {exc.message}"
            else:
                self.refused.add(("jump", step.args["gate"]))
            log.warning("%s cannot jump to %s: %s", self.symbol, step.args["gate"], exc, extra={"ship": self.symbol})
            return True
        if step.action == "refuel":
            self.refused.add(("refuel", self.facts.waypoint))
            return False
        if step.action in _REFUSABLE:
            symbol = step.args.get("waypoint") or step.args.get("system") or self.facts.waypoint
            self.refused.add((step.action, symbol))
            self.visit.chart_is_stale = False
            log.warning("%s %s %s refused: %s", self.symbol, step.action, symbol, exc, extra={"ship": self.symbol})
            return True
        return False


_FLYING = frozenset({Phase.GO_TO_PLACE, Phase.GO_TO_FUEL, Phase.GO_TO_GATE})
# What the server says to these does not change with time, so they are not tried again after a rest.
_NEEDS_A_SHIP = frozenset({"chart", "scan_waypoints", *READS.values()})
_REFUSABLE = _NEEDS_A_SHIP | {"list_system", "get_waypoint", *PUBLIC_READS.values()}
