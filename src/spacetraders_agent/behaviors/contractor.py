"""Contract behavior: buy the goods a contract asks for, deliver them, complete it.

The ship goes to the cheapest market it knows for the goods, buys until its hold
is full or the contract is covered, delivers, and goes back for more. When every
delivery is done it completes the contract, which pays out.

Before each purchase it adds up what the whole contract would cost: what our
ships have spent on it so far, plus every unit still to be bought at today's
price and a little more. If that breaks ``maxSpend`` or leaves less than
``minProfit``, it buys nothing and waits for a better price. So it does not
start a contract that it can already see it should not finish.

It also stops when the deadline is too close for the trips that are left. A
missed deadline pays nothing, and the game takes the first payment back.

A contract that is left half bought is the worst outcome, so the first purchase
asks for more: enough credits for all the goods, and time to spare.

Accepting a contract is not done here. That stays the player's own decision.

``decide()`` is pure and holds all the game logic, as in ``miner.py``.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping

from spacetraders_agent.api import endpoints
from spacetraders_agent.api.endpoints import system_of
from spacetraders_agent.api.errors import RESYNC_CODES, ApiError, AuthError, ErrorCode, TaskExpired
from spacetraders_agent.api.models import Contract, Market, Player, Waypoint
from spacetraders_agent.behaviors.base import (
    Phase,
    ShipBehavior,
    ShipFacts,
    Step,
    VisitState,
    go_to,
    log,
    needs_fuel,
)
from spacetraders_agent.contracts import ContractBook, Load, Team
from spacetraders_agent.costs import CostBook
from spacetraders_agent.orders.models import BuyForContractSpec, ShipOrders
from spacetraders_agent.prices import MarketView, view_of
from spacetraders_agent.sched.task import Priority, Task

# Other ships and players move prices too: never buy on a reading older than this.
READING_MAX_AGE = 60.0
LOCK_RETRY_SECONDS = 1.0
# Prices rise as we buy, and can rise between reading one and paying it. Without
# something to spare, a ship could run into its limit a few units short.
PRICE_SPARE = 1.05
# The flying time leaves out waiting for prices, docking and refuelling, so do
# not start buying without this much more time than the flights take.
START_TIME_SPARE = 1.5
# Fly past an acceptable market for another only when that one was this much cheaper.
WORTH_THE_TRIP = 0.9

# Flight time in seconds is about 15 + distance * factor / engine speed. This is
# what players have measured, not an official formula, so it only decides
# whether a deadline is out of reach.
FLIGHT_FACTOR = {"CRUISE": 25.0, "BURN": 12.5, "DRIFT": 250.0, "STEALTH": 30.0}
FLIGHT_BASE_SECONDS = 15.0

Places = Mapping[str, "tuple[int, int] | None"]  # coordinates; None = the game would not say


@dataclass
class ContractVisit(VisitState):
    """A ship's notes on the current stop; reset whenever the ship departs."""

    read_at: float = -math.inf  # when ``market`` was read, monotonic
    traded: set[str] = field(default_factory=set)  # bought since the market was last read
    unbuyable: set[str] = field(default_factory=set)
    asked: set[str] = field(default_factory=set)  # markets whose prices we asked for from here
    asked_credits: bool = False
    out_of_credits: bool = False
    top_up: bool = False  # the tank is too low for the next leg, whatever the orders say


# --------------------------------------------------------------------------
# Pure decision logic
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Outlook:
    """What is left to do on a contract, from one ship's point of view."""

    contract: Contract
    spec: BuyForContractSpec
    team: Team
    views: Mapping[str, MarketView | None]  # the markets we may buy at; None = never looked up
    aboard: dict[str, int]  # contract goods in our hold that are still wanted
    to_buy: dict[str, int]  # units nobody carries or has set out to fetch
    unbought: dict[str, int]  # units nobody has bought yet: what is still to be paid for

    @property
    def started(self) -> bool:
        """Whether credits have gone into it, so that stopping now would waste them."""
        return self.team.goods_cost > 0

    @classmethod
    def of(
        cls,
        facts: ShipFacts,
        contract: Contract,
        spec: BuyForContractSpec,
        team: Team,
        views: Mapping[str, MarketView | None],
    ) -> Outlook:
        aboard, to_buy, unbought = {}, {}, {}
        for symbol in sorted(contract.wanted_goods):
            wanted, ours = contract.remaining_for(symbol), facts.cargo.units_of(symbol)
            if ours:
                aboard[symbol] = min(ours, wanted)
            to_buy[symbol] = max(0, wanted - ours - team.others_planned.get(symbol, 0))
            unbought[symbol] = max(0, wanted - ours - team.others_aboard.get(symbol, 0))
        return cls(
            contract,
            spec,
            team,
            views,
            aboard,
            {s: n for s, n in to_buy.items() if n},
            {s: n for s, n in unbought.items() if n},
        )

    def sellers(self, symbol: str) -> list[str]:
        """Markets that may sell a good: cheapest first, those with no known price last."""

        def rank(waypoint: str) -> tuple[float, str]:
            view = self.views[waypoint]
            price = view.prices.get(symbol) if view is not None else None
            return (price.purchase_price if price is not None else math.inf, waypoint)

        found = [w for w, view in self.views.items() if view is None or symbol in view.goods]
        return sorted(found, key=rank)

    def best_price(self, symbol: str) -> int | None:
        known = [v.prices[symbol].purchase_price for v in self.views.values() if v is not None and symbol in v.prices]
        return min(known, default=None)

    def cheaper_elsewhere(self, symbol: str, waypoint: str, price: int) -> str | None:
        """Another market whose recent price makes it worth not buying here."""
        for other in self.sellers(symbol):
            view = self.views[other]
            if other == waypoint or view is None or symbol not in view.prices:
                continue
            fresh = view.is_fresh(self.spec.max_price_age_minutes * 60)
            if fresh and view.prices[symbol].purchase_price < price * WORTH_THE_TRIP:
                return other
        return None

    def objection(self, symbol: str, price: int, credits: int | None = None) -> str | None:
        """Why the orders or our balance do not let us buy at this price, or None if they do."""
        limit = self.spec.max_buy_price
        if limit is not None and price > limit:
            return f"{symbol} costs {price}, over maxBuyPrice {limit}"
        total = self.team.goods_cost
        for other, units in self.unbought.items():
            best = price if other == symbol else self.best_price(other)
            if best is None:
                return f"the price of {other} is not known yet"
            total += math.ceil(units * best * PRICE_SPARE)
        cost = (
            f"with {symbol} at {price} all goods would cost {total} "
            f"({self.team.goods_cost} spent, the rest with 5% to spare)"
        )
        if total > self.spec.max_spend:
            return f"{cost}, over maxSpend {self.spec.max_spend}"
        profit = self.contract.terms.payment.total - total
        if profit < self.spec.min_profit:
            return (
                f"{cost} and the contract pays {self.contract.terms.payment.total}, a profit of {profit}; "
                f"minProfit is {self.spec.min_profit}"
            )
        if credits is not None and not self.started and total > credits:
            return f"{cost} and we have {credits} credits; starting once they cover it"
        return None


def flight_seconds(places: Places, start: str, end: str, flight_mode: str, speed: int) -> float:
    """Roughly how long a flight takes, or 0 when we cannot tell."""
    a, b = places.get(start), places.get(end)
    if start == end or a is None or b is None or speed <= 0:
        return 0.0
    distance = max(1, round(math.dist(a, b)))
    return FLIGHT_BASE_SECONDS + distance * FLIGHT_FACTOR.get(flight_mode, FLIGHT_FACTOR["CRUISE"]) / speed


def seconds_needed(
    facts: ShipFacts, outlook: Outlook, market: str | None, destination: str, places: Places, flight_mode: str
) -> float:
    """The least flying time that could still finish the contract, with every ship on it helping."""

    def leg(start: str, end: str | None) -> float:
        return flight_seconds(places, start, end, flight_mode, facts.speed) if end is not None else 0.0

    haul = leg(market, destination) if market is not None else 0.0
    ours, left = sum(outlook.aboard.values()), sum(outlook.unbought.values())
    foreign = facts.cargo.units - ours
    load = max(1, facts.cargo.capacity - foreign)
    all_ships = load * outlook.team.ships
    if facts.waypoint == market:
        first, left = haul, left - (all_ships - ours)
    elif ours:
        first, left = leg(facts.waypoint, destination), left - (all_ships - load)
    else:
        first, left = leg(facts.waypoint, market) + haul, left - all_ships
    return first + math.ceil(max(0, left) / all_ships) * 2 * haul


def _hours(seconds: float) -> str:
    return f"{seconds / 3600:.1f} h" if seconds >= 3600 else f"{max(0.0, seconds) / 60:.0f} min"


def _goods(units: Mapping[str, int]) -> str:
    return ", ".join(f"{symbol} {n}" for symbol, n in units.items())


def _delivery_step(facts: ShipFacts, contract: Contract, aboard: Mapping[str, int]) -> Step | None:
    for term in contract.terms.deliver:
        units = min(aboard.get(term.trade_symbol, 0), term.units_remaining)
        if units > 0 and term.destination_symbol == facts.waypoint:
            if not facts.docked:
                return Step("dock", Phase.DELIVER)
            args = {"contract_id": contract.id, "symbol": term.trade_symbol, "units": units}
            return Step("deliver", Phase.DELIVER, args)
    return None


def _standing(facts: ShipFacts, contract: Contract, spec: BuyForContractSpec, wall: datetime) -> Step | None:
    """What to do when the contract is not simply open for deliveries."""
    held = {d.trade_symbol: n for d in contract.terms.deliver if (n := facts.cargo.units_of(d.trade_symbol))}

    def rest(reason: str) -> Step:
        extra = f"; {_goods(held)} still in the hold" if held else ""
        return Step("idle", Phase.IDLE, reason=f"contract {contract.id} {reason}{extra}")

    pay = contract.terms.payment
    if contract.type != "PROCUREMENT":
        return rest(f"is of type {contract.type}; these orders only handle PROCUREMENT")
    if contract.fulfilled:
        return rest("is complete; give this ship new orders")
    if not contract.accepted:
        until = contract.deadline_to_accept
        if until is not None and until <= wall:
            return rest("was not accepted in time and is gone")
        terms = contract.terms.deliver
        wants = ", ".join(f"{d.trade_symbol} {d.units_required} to {d.destination_symbol}" for d in terms)
        by = f" by {until:%b %d %H:%M} UTC" if until is not None else ""
        return rest(
            f"is not accepted yet: {wants}, pays {pay.on_accepted} now and {pay.on_fulfilled} at the end. "
            f"Accept it yourself{by}; nothing is bought until then"
        )
    if contract.deliveries_complete:
        if spec.fulfill_when_complete:
            return Step("fulfill", Phase.DELIVER, {"contract_id": contract.id})
        return rest("has all its goods; complete it yourself to be paid, or set fulfillWhenComplete: true")
    if contract.terms.deadline <= wall:
        return rest(f"missed its deadline of {contract.terms.deadline:%b %d %H:%M} UTC; nothing more is bought for it")
    return None


def _other_market(
    facts: ShipFacts, outlook: Outlook, visit: ContractVisit, credits: int | None, flight_mode: str
) -> Step | str:
    """Where to buy, or to look at prices, when nothing can be bought here; or why nowhere."""
    problem = ""
    offers = []
    for symbol in outlook.to_buy:
        for waypoint in outlook.sellers(symbol):
            view = outlook.views[waypoint]
            if waypoint == facts.waypoint or view is None or symbol not in view.prices:
                continue
            price = view.prices[symbol].purchase_price
            objection = outlook.objection(symbol, price, credits)
            if objection is None:
                offers.append((price, waypoint, symbol))
            else:
                problem = problem or objection
    if offers:
        price, waypoint, symbol = min(offers)
        return go_to(facts, waypoint, Phase.GO_TO_MARKET, flight_mode, f"to buy {symbol}, last seen at {price}")

    max_age = outlook.spec.max_price_age_minutes * 60
    for symbol in sorted(outlook.unbought, key=lambda s: outlook.best_price(s) is not None):
        if not outlook.sellers(symbol):
            hint = "none of buyAt lists it" if outlook.spec.buy_at else "set buyAt, or let a ship look at more markets"
            return f"no known market sells {symbol}: {hint}"
        for waypoint in outlook.sellers(symbol):
            view = outlook.views[waypoint]
            if waypoint == facts.waypoint or (view is not None and symbol in view.prices and view.is_fresh(max_age)):
                continue
            if waypoint not in visit.asked:
                return Step("check_market", Phase.CHECK_PRICES, {"waypoint": waypoint})
            return go_to(facts, waypoint, Phase.CHECK_PRICES, flight_mode, f"to see what {waypoint} asks for {symbol}")
    return problem


def decide(
    facts: ShipFacts,
    spec: BuyForContractSpec,
    contract: Contract | None,
    team: Team,
    views: Mapping[str, MarketView | None],
    visit: ContractVisit,
    credits: int | None,
    places: Places,
    flight_mode: str,
    now: float,
    wall: datetime,
    usual_mode: str | None = None,
) -> Step:
    """Pick the next step from what we know. No I/O.

    ``contract`` is None when the game would not show it. ``team`` is what our
    ships have spent on it and carry for it, ``views`` the price cache for the
    markets we may buy at, ``credits`` our balance if known, and ``places`` the
    coordinates looked up so far. ``usual_mode`` is how the ship flies once it
    has fuel, when ``flight_mode`` is DRIFT only for lack of it.
    """
    destinations = {d.destination_symbol for d in contract.terms.deliver} if contract is not None else set()
    if facts.nav_status == "IN_TRANSIT":
        phase = Phase.GO_TO_DELIVERY if facts.destination in destinations else Phase.GO_TO_MARKET
        return Step("wait", phase, not_before=facts.arrival_at)
    if facts.cargo.capacity <= 0:
        return Step("halt", Phase.ERROR, reason="orders name a contract but the ship has no cargo hold")
    if contract is None:
        return Step("idle", Phase.IDLE, reason=f"the game does not show contract {spec.contract_id}: wrong id or expired")

    step = _standing(facts, contract, spec, wall)
    if step is not None:
        return step
    for waypoint in sorted(destinations | set(spec.buy_at)):
        if system_of(waypoint) != facts.system:
            why = f"{waypoint} is in another system; the ship is in {facts.system} and this order cannot jump"
            return Step("halt", Phase.ERROR, reason=why)

    outlook = Outlook.of(facts, contract, spec, team, views)
    aboard, to_buy = outlook.aboard, outlook.to_buy

    # 1. Hand over what this place is waiting for.
    step = _delivery_step(facts, contract, aboard)
    if step is not None:
        return step
    if not aboard and not to_buy:
        return Step("idle", Phase.IDLE, reason="other ships are bringing everything the contract still needs")
    room = facts.cargo.capacity - facts.cargo.units
    if not aboard and room <= 0:
        held = _goods({i.symbol: i.units for i in facts.cargo.inventory})
        return Step("idle", Phase.IDLE, reason=f"the hold is full of goods the contract does not need: {held}")

    # 2. Refuel, if this place sells fuel.
    low = needs_fuel(facts, spec.refuel_below_fraction) or (visit.top_up and needs_fuel(facts, 1.0))
    if low and not visit.fuel_unavailable:
        if visit.market is None:
            return Step("get_market", Phase.REFUEL)
        if "FUEL" in view_of(visit.market).prices:
            return Step("refuel" if facts.docked else "dock", Phase.REFUEL)

    # 3. Stop when the time left cannot be enough.
    good = next(iter(to_buy or aboard))
    sellers = outlook.sellers(good) if to_buy else []
    market = facts.waypoint if facts.waypoint in sellers else (sellers[0] if sellers else None)
    destination: str = contract.destination_for(good) or ""  # never empty: the good is still wanted
    for place in (destination, market):
        if place and place not in places:
            return Step("look_up", Phase.CHECK_PRICES, {"waypoint": place})
    left = (contract.terms.deadline - wall).total_seconds()
    needed = seconds_needed(facts, outlook, market, destination, places, usual_mode or flight_mode)
    if to_buy and not aboard and not outlook.started:
        needed *= START_TIME_SPARE
    if needed > left:
        held = f"; keeping {_goods(aboard)} in the hold" if aboard else ""
        why = f"the contract needs about {_hours(needed)} and its deadline is in {_hours(left)}{held}"
        return Step("idle", Phase.IDLE, reason=f"too late to finish: {why}")

    # 4. Buy here what the limits allow.
    problem = ""
    here = [s for s in to_buy if facts.waypoint in outlook.sellers(s)] if room > 0 else []
    if here:
        if visit.market is None or now - visit.read_at > READING_MAX_AGE:
            return Step("get_market", Phase.CHECK_PRICES)
        prices = view_of(visit.market).prices
        for symbol in here:
            price = prices.get(symbol)
            if price is None or symbol in visit.unbuyable:
                continue
            objection = outlook.objection(symbol, price.purchase_price, credits)
            if objection is None and symbol in visit.traded:
                return Step("get_market", Phase.BUY)  # our last purchase moved the price
            if objection is None and not aboard:
                other = outlook.cheaper_elsewhere(symbol, facts.waypoint, price.purchase_price)
                objection = f"{symbol} is cheaper at {other}" if other is not None else None
            affordable = to_buy[symbol] if credits is None else credits // max(1, price.purchase_price)
            if objection is None and (visit.out_of_credits or affordable <= 0):
                objection = f"not enough credits for {symbol} at {price.purchase_price}"
            if objection is not None:
                problem = problem or objection
                continue
            if not facts.docked:
                return Step("dock", Phase.BUY)
            units = min(room, to_buy[symbol], price.trade_volume, affordable)
            return Step("buy", Phase.BUY, {"symbol": symbol, "units": units, "price": price.purchase_price})
    if visit.traded:
        return Step("get_market", Phase.CHECK_PRICES)  # leave the cache with the price we left behind

    # 5. Deliver what we have, or find a market.
    if aboard:
        destination = contract.destination_for(next(iter(aboard))) or ""
        return go_to(facts, destination, Phase.GO_TO_DELIVERY, flight_mode, f"delivering {_goods(aboard)}")
    found = _other_market(facts, outlook, visit, credits, flight_mode)
    if isinstance(found, Step):
        return found
    return Step("idle", Phase.IDLE, reason=f"not buying: {problem or found or 'no market has the goods'}")


# --------------------------------------------------------------------------
# Runtime
# --------------------------------------------------------------------------

FETCHING = frozenset({Phase.GO_TO_MARKET, Phase.CHECK_PRICES, Phase.BUY})


class Contractor(ShipBehavior):
    """Runs one ship's ``contract`` orders."""

    visit: ContractVisit

    def __init__(self, orders: ShipOrders, scheduler: Any, store: Any, prices: Any = None, **kwargs: Any) -> None:
        super().__init__(orders, scheduler, store, prices, **kwargs)
        assert orders.spec.contract is not None
        self.buying: BuyForContractSpec = orders.spec.contract
        self.contract_id = self.buying.contract_id
        self.contracts = ContractBook(store.connection)
        self.costs = CostBook(store.connection)
        self.credits: int | None = None
        self.places: dict[str, tuple[int, int] | None] = {}
        self._refreshed_at = -math.inf
        self._gone = False  # the game says it has no such contract for us
        self._not_markets: set[str] = set()

    def _new_visit(self) -> ContractVisit:
        return ContractVisit()

    # -- what we know ----------------------------------------------------------

    def _views(self) -> dict[str, MarketView | None]:
        wall = self.wall_clock()
        views: dict[str, MarketView | None]
        if self.buying.buy_at:
            views = {w: self.prices.view(w, wall) for w in self.buying.buy_at}
        else:
            assert self.facts is not None
            views = {v.waypoint: v for v in self.prices.views(wall) if system_of(v.waypoint) == self.facts.system}
        return {w: view for w, view in views.items() if w not in self._not_markets}

    def _decide(self) -> Step:
        assert self.facts is not None
        contract = self.contracts.get(self.contract_id)
        if self._gone and contract is not None and contract.terms.deadline > self.wall_clock():
            contract = None  # gone for another reason than its deadline, which has its own message
        team = self.contracts.team(self.contract_id, self.symbol)
        views = self._views()
        step = decide(
            self.facts,
            self.buying,
            contract,
            team,
            views,
            self.visit,
            self.credits,
            self.places,
            self.flight_mode_override or self.spec.flight_mode,
            self.clock(),
            self.wall_clock(),
            self.spec.flight_mode,
        )
        self._plan(step, contract, team, views)
        return step

    def _plan(self, step: Step, contract: Contract | None, team: Team, views: Mapping[str, MarketView | None]) -> None:
        """Tell the other ships what we carry and what we are about to fetch.

        This runs right after the decision, with no other ship in between, so
        two ships never set out for the same units.
        """
        assert self.facts is not None
        before = self.contracts.loads(self.contract_id, self.symbol)
        loads: dict[str, Load] = {}
        if contract is not None:
            outlook = Outlook.of(self.facts, contract, self.buying, team, views)
            room = max(0, self.facts.cargo.capacity - self.facts.cargo.units)
            for symbol in sorted(contract.wanted_goods):
                aboard = planned = outlook.aboard.get(symbol, 0)
                if step.phase in FETCHING:
                    extra = min(room, outlook.to_buy.get(symbol, 0))
                    room -= extra
                    planned += extra
                elif step.phase == Phase.REFUEL and symbol in before:
                    planned = max(aboard, before[symbol].planned)
                if planned:
                    loads[symbol] = Load(aboard, planned)
        if loads != before:
            self.contracts.set_loads(self.contract_id, self.symbol, loads)

    def _update_aboard(self, symbol: str) -> None:
        """Tell the other ships at once what a purchase or delivery changed."""
        assert self.facts is not None
        aboard, loads = self.facts.cargo.units_of(symbol), self.contracts.loads(self.contract_id, self.symbol)
        bought = aboard > loads.get(symbol, Load()).aboard
        loads[symbol] = Load(aboard, max(aboard, loads.get(symbol, Load()).planned) if bought else aboard)
        self.contracts.set_loads(self.contract_id, self.symbol, loads)

    async def _after_resync(self) -> None:
        assert self.facts is not None
        self.contracts.join(self.contract_id, self.symbol)
        recovered = self.costs.reconcile(self.symbol, self.facts.cargo)
        if recovered:
            self.contracts.add_cost(self.contract_id, self.symbol, goods=recovered)
        await self._refresh()

    async def _refresh(self) -> None:
        """Read the contract and our balance again: other ships change both."""
        self._refreshed_at = self.clock()
        try:
            raw = await self.scheduler.submit(
                self._with_timeout(endpoints.get_contract(self.symbol, self.contract_id, self.priority))
            )
            self.contracts.save(raw)
            self._gone = False
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - go by the copy we have, if any
            if isinstance(exc, ApiError) and not isinstance(exc, AuthError):
                gone, self._gone = self._gone, exc.status in (400, 403, 404)
                if gone and self._gone:
                    return  # no news
            log.warning("%s cannot read contract %s: %s", self.symbol, self.contract_id, exc)
        try:
            player = await self.scheduler.submit(self._with_timeout(endpoints.get_player()))
            self.credits = Player.model_validate(player).credits
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - buying works without it; the server checks too
            self.credits = None
            log.warning("%s cannot read our credits: %s", self.symbol, exc)

    async def step_once(self) -> Step:
        step = await super().step_once()
        if step.action == "idle":
            await self._refresh()  # it may be accepted, delivered to or completed by now
        return step

    # -- steps -----------------------------------------------------------------

    def _task_for(self, step: Step) -> Task:
        s, p, a = self.symbol, self.priority, step.args
        if step.action == "buy":
            return endpoints.buy(s, a["symbol"], a["units"], p)
        if step.action == "check_market":
            return endpoints.get_market(s, a["waypoint"], p)
        if step.action == "look_up":
            return endpoints.get_waypoint(s, a["waypoint"], p)
        if step.action == "deliver":
            return endpoints.deliver_contract(s, a["contract_id"], a["symbol"], a["units"], Priority.CONTRACTS)
        if step.action == "fulfill":
            return endpoints.fulfill_contract(s, a["contract_id"], Priority.CONTRACTS)
        return super()._task_for(step)

    async def _perform(self, step: Step) -> None:
        assert self.facts is not None
        if step.action == "buy":
            a = step.args
            self.costs.begin_purchase(self.symbol, a["symbol"], a["units"], a["price"], self.facts.waypoint)
        if step.action == "get_market" and self.clock() - self.visit.read_at > READING_MAX_AGE:
            # Just arrived, or rested here a while: start the visit over.
            self.visit = self._new_visit()
            if self.clock() - self._refreshed_at > READING_MAX_AGE:
                await self._refresh()
        await super()._perform(step)

    def _applied(self, step: Step, data: dict[str, Any], now: float) -> str:
        assert self.facts is not None
        action, args = step.action, step.args
        player = data.get("agent")  # the API's name for our account
        if isinstance(player, dict) and player.get("credits") is not None:
            self.credits = int(player["credits"])
        tx = data.get("transaction") or {}

        if action == "buy":
            units, total = int(tx.get("units", 0)), int(tx.get("totalPrice", 0))
            self.visit.traded.add(args["symbol"])
            self.costs.finish_purchase(self.symbol, args["symbol"], units, total)
            self.contracts.add_cost(self.contract_id, self.symbol, goods=total)
            self._update_aboard(args["symbol"])
            spent = self.contracts.team(self.contract_id, self.symbol).goods_cost
            self.store.record_event(self.symbol, "buy", {**tx, "contract": self.contract_id})
            return (
                f"{args['symbol']} {units} @ {tx.get('pricePerUnit')} = {total} cr for contract {self.contract_id}; "
                f"spent {spent} of {self.buying.max_spend}, credits {self.credits}"
            )

        if action == "deliver":
            contract = self.contracts.save(data["contract"])
            self._update_aboard(args["symbol"])
            self.costs.reconcile(self.symbol, self.facts.cargo)
            self.store.record_event(self.symbol, "deliver", args)
            done = next(
                (f": {d.units_fulfilled}/{d.units_required}" for d in contract.terms.deliver
                 if (d.trade_symbol, d.destination_symbol) == (args["symbol"], self.facts.waypoint)),
                "",
            )  # fmt: skip
            return f"{args['symbol']} {args['units']} for contract {self.contract_id}{done}"

        if action == "fulfill":
            contract = self.contracts.save(data["contract"])
            pay, team = contract.terms.payment, self.contracts.team(self.contract_id, self.symbol)
            profit = pay.total - team.goods_cost - team.fuel_cost
            self.cycles += 1
            self.store.set_status(self.symbol, cycles_completed=self.cycles, last_cycle_credits=pay.on_fulfilled)
            figures = {"paid": pay.total, "goods_cost": team.goods_cost, "fuel_cost": team.fuel_cost, "profit": profit}
            self.store.record_event(self.symbol, "fulfill", {"contract_id": self.contract_id, **figures})
            return (
                f"contract {self.contract_id}: paid {pay.on_accepted} + {pay.on_fulfilled} cr, goods {team.goods_cost} "
                f"cr, fuel {team.fuel_cost} cr, profit {profit} cr; credits {self.credits}"
            )

        if action == "look_up":
            place = Waypoint.model_validate(data)
            self.places[args["waypoint"]] = (place.x, place.y)
            return f"{args['waypoint']}: at {place.x}, {place.y}"

        if action == "check_market":
            self.visit.asked.add(args["waypoint"])
            market = Market.model_validate(data)
            self.prices.record(market, self.wall_clock(), self.symbol)
            count = len(market.trade_goods)
            seen = f"{count} prices" if count else "no prices, none of our ships is there"
            return f"{args['waypoint']} from here: {seen}"

        detail = super()._applied(step, data, now)
        if action == "get_market":
            self.visit.read_at = now
            self.visit.traded.clear()
        elif action == "refuel":
            self.visit.top_up = False
            self.contracts.add_cost(self.contract_id, self.symbol, fuel=int(tx.get("totalPrice", 0)))
        return detail

    def _set_phase(self, phase: Phase, reason: str = "") -> None:
        # A resting ship reads the market every minute: still resting, no news.
        if self.phase == Phase.IDLE and phase == Phase.CHECK_PRICES and not reason:
            return
        super()._set_phase(phase, reason)

    # -- errors ----------------------------------------------------------------

    async def _handle_own_error(self, step: Step, exc: Exception) -> bool:
        assert self.facts is not None
        action = step.action
        refused = isinstance(exc, ApiError) and exc.status < 500
        if action == "buy" and (refused or isinstance(exc, TaskExpired)):
            # Nothing was bought. After any other error it is unknown, and the
            # resync compares the books with the hold.
            self.costs.finish_purchase(self.symbol, step.args["symbol"], 0, 0)
        if not isinstance(exc, ApiError) or isinstance(exc, AuthError):
            return False
        if exc.code == ErrorCode.RESOURCE_LOCKED:
            # Another ship was still using our credits or this contract.
            self.visit.market = None
            await asyncio.sleep(min(LOCK_RETRY_SECONDS, self.error_backoff))
            return True
        if not refused or exc.code in RESYNC_CODES:
            return False
        if action == "buy" and exc.code == ErrorCode.MARKET_INSUFFICIENT_CREDITS:
            if self.visit.asked_credits:
                self.visit.out_of_credits = True
            else:
                self.visit.asked_credits = True
                await self._refresh()
            return True
        if action == "buy" and exc.code in (ErrorCode.MARKET_NO_PURCHASE, ErrorCode.MARKET_NOT_SOLD):
            self.visit.unbuyable.add(step.args["symbol"])
            return True
        if action == "look_up":
            self.places[step.args["waypoint"]] = None  # go without a time estimate
            return True
        if action in ("get_market", "check_market"):
            waypoint = step.args.get("waypoint", self.facts.waypoint)
            if waypoint in self.buying.buy_at:
                log.warning("%s: buyAt names %s, but it is not a market we can read: %s", self.symbol, waypoint, exc)
            self._not_markets.add(waypoint)
            self.visit.fuel_unavailable |= waypoint == self.facts.waypoint
            return True
        if action in ("deliver", "fulfill"):
            before = self.contracts.get(self.contract_id)
            log.warning("%s %s refused: %s", self.symbol, action, exc)
            await self._refresh()
            if not self._gone and self.contracts.get(self.contract_id) == before:
                self._set_phase(Phase.ERROR, f"{action} refused: {exc.message}")
                await asyncio.sleep(self.error_backoff)  # nothing changed, so do not hammer on it
            return True
        if (
            action == "navigate"
            and exc.code == ErrorCode.NAVIGATE_INSUFFICIENT_FUEL
            and not self.visit.top_up
            and not self.visit.fuel_unavailable
            and needs_fuel(self.facts, 1.0)
        ):
            self.visit.top_up = True  # fill the tank here, if this place sells fuel, before drifting
            return True
        return False
