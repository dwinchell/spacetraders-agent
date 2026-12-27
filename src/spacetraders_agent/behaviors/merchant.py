"""Merchant behavior: buy at one market, sell at the next, and loop.

At each stop the ship reads the market, sells what it can within the orders'
limits, refuels, and buys goods that the next stop is known to pay enough for.
Then it moves on; after the last stop it returns to the first.

It only buys on a recent price. When the next stop's prices are unknown or too
old it first asks the game for them, which works if another of our ships is
there. Otherwise it flies on without buying, and that visit fills the shared
price cache. So a first lap may only collect prices.

It never has more than ``maxSpend`` credits tied up in the goods in its hold.
At the cap it stops buying, and starts again once a sale frees the credits.

Every trade moves the market's price, so the ship reads the market again
before it trades the same good twice, and once more before it leaves.

``decide()`` is pure and holds all the game logic, as in ``miner.py``.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field
from typing import Any, Mapping

from spacetraders_agent.api import endpoints
from spacetraders_agent.api.errors import ApiError, AuthError, ErrorCode, TaskExpired
from spacetraders_agent.api.models import Market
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
)
from spacetraders_agent.costs import Cost, CostBook
from spacetraders_agent.orders.models import ShipOrders, TradeSpec
from spacetraders_agent.prices import MarketView, view_of
from spacetraders_agent.sched.task import Task

# Other ships and players move prices too: never trade on a reading older than this.
READING_MAX_AGE = 60.0
LOCK_RETRY_SECONDS = 1.0


@dataclass
class TradeVisit(VisitState):
    """A merchant's notes on the current stop; reset whenever the ship departs."""

    read_at: float = -math.inf  # when ``market`` was read, monotonic
    traded: set[str] = field(default_factory=set)  # traded since the market was last read
    unbuyable: set[str] = field(default_factory=set)
    asked_next: bool = False  # asked for the next stop's prices from here
    asked_credits: bool = False
    out_of_credits: bool = False
    top_up: bool = False  # the tank is too low for the next leg, whatever the orders say


@dataclass(frozen=True)
class Offer:
    """A good one market sells and another buys, within the orders' limits."""

    symbol: str
    buy_price: int
    sell_price: int
    buy_volume: int
    sell_volume: int

    @property
    def margin(self) -> int:
        return self.sell_price - self.buy_price


# --------------------------------------------------------------------------
# Pure decision logic
# --------------------------------------------------------------------------


def required_margin(margin: int | str | None, buy_price: int) -> float:
    if isinstance(margin, str):
        return buy_price * float(margin.rstrip("%")) / 100
    return margin or 0


def sell_floor(symbol: str, trade: TradeSpec, costs: Mapping[str, Cost]) -> int:
    """The lowest price per unit the orders let us accept for a good in the hold."""
    floor = trade.limits_for(symbol).min_sell_price or 1
    if symbol in costs and not trade.sell_at_loss:
        floor = max(floor, math.ceil(costs[symbol].unit_cost))
    return floor


def spent_on_cargo(facts: ShipFacts, costs: Mapping[str, Cost]) -> int:
    """What we paid for the goods still in the hold; goods with no known cost count as free."""
    return math.ceil(sum(cost.unit_cost * facts.cargo.units_of(symbol) for symbol, cost in costs.items()))


def leg_goods(trade: TradeSpec, seller: MarketView, buyer: MarketView) -> set[str]:
    """Goods the orders let us carry from ``seller`` to ``buyer``, before looking at prices."""
    if trade.goods:
        return set(trade.goods) & seller.goods & buyer.goods
    return set((seller.exports & buyer.imports) - NEVER_SELL)


def offers(trade: TradeSpec, seller: MarketView, buyer: MarketView) -> list[Offer]:
    """What is worth buying at ``seller`` for ``buyer``, best margin per unit first."""
    found = []
    for symbol in leg_goods(trade, seller, buyer):
        source, target = seller.prices.get(symbol), buyer.prices.get(symbol)
        if source is None or target is None:
            continue
        offer = Offer(symbol, source.purchase_price, target.sell_price, source.trade_volume, target.trade_volume)
        limits = trade.limits_for(symbol)
        if limits.max_buy_price is not None and offer.buy_price > limits.max_buy_price:
            continue
        if limits.min_sell_price is not None and offer.sell_price < limits.min_sell_price:
            continue
        if offer.margin >= required_margin(limits.min_margin, offer.buy_price):
            found.append(offer)
    return sorted(found, key=lambda o: (-o.margin, o.symbol))


def sellable_cargo(facts: ShipFacts, trade: TradeSpec) -> list[str]:
    return [i.symbol for i in facts.cargo.inventory if i.symbol not in NEVER_SELL or i.symbol in trade.goods]


def _reason_to_move_on(
    here: str,
    trade: TradeSpec,
    views: Mapping[str, MarketView],
    cargo: list[str],
    costs: Mapping[str, Cost],
    room: int,
    spendable: int,
) -> str | None:
    """Why flying on could pay off, or None when every price on the route says no."""
    max_age = trade.max_price_age_minutes * 60
    others = [stop for stop in trade.route if stop != here]
    unread = [stop for stop in others if stop not in views or not views[stop].is_fresh(max_age)]
    for symbol in cargo:
        floor = sell_floor(symbol, trade, costs)
        for stop in others:
            if symbol in costs and costs[symbol].bought_at == stop:
                continue
            if stop in unread:
                if stop not in views or symbol in views[stop].goods:
                    return f"checking what {stop} pays for {symbol}"
            elif symbol in views[stop].prices and views[stop].prices[symbol].sell_price >= floor:
                return f"{stop} buys {symbol}"
    if room <= 0 or spendable <= 0:
        return None
    for seller in trade.route:
        buyer = trade.next_stop(seller)
        if seller not in views or buyer not in views:
            return f"checking {seller if seller not in views else buyer}"
        if not leg_goods(trade, views[seller], views[buyer]):
            continue
        if seller == here:
            continue  # already judged: there is nothing more to buy here now
        if seller in unread or buyer in unread:
            return f"checking prices at {seller if seller in unread else buyer}"
        if any(o.buy_price <= spendable for o in offers(trade, views[seller], views[buyer])):
            return f"{seller} has goods to buy for {buyer}"
    return None


def decide(
    facts: ShipFacts,
    trade: TradeSpec,
    visit: TradeVisit,
    views: Mapping[str, MarketView],
    costs: Mapping[str, Cost],
    credits: int | None,
    flight_mode: str,
    now: float,
) -> Step:
    """Pick the next step from what we know. No I/O.

    ``views`` is the price cache for the stops on the route, ``costs`` what we
    paid for the goods in the hold, and ``credits`` our balance if known.
    """
    if facts.nav_status == "IN_TRANSIT":
        return Step("wait", Phase.GO_TO_MARKET, not_before=facts.arrival_at)
    if facts.cargo.capacity <= 0:
        return Step("halt", Phase.ERROR, reason="orders say trade but the ship has no cargo hold")
    if facts.waypoint not in trade.route:
        return go_to(facts, trade.route[0], Phase.GO_TO_MARKET, flight_mode)

    if visit.market is None or now - visit.read_at > READING_MAX_AGE:
        return Step("get_market", Phase.CHECK_PRICES)
    here = view_of(visit.market)
    next_stop = trade.next_stop(facts.waypoint)
    cargo = sellable_cargo(facts, trade)

    def trade_step(action: str, phase: Phase, args: dict[str, Any], reason: str = "") -> Step:
        if args["symbol"] in visit.traded:
            return Step("get_market", phase, reason=reason)  # our last trade moved the price
        if not facts.docked:
            return Step("dock", phase, reason=reason)
        return Step(action, phase, args, reason=reason)

    # 1. Sell what this market pays enough for.
    for symbol in cargo:
        price = here.prices.get(symbol)
        if price is None or symbol in visit.unsellable:
            continue
        if symbol in costs and costs[symbol].bought_at == facts.waypoint:
            continue  # bought here to sell elsewhere
        if price.sell_price >= sell_floor(symbol, trade, costs):
            units = min(facts.cargo.units_of(symbol), price.trade_volume)
            return trade_step("sell", Phase.SELL, {"symbol": symbol, "units": units})

    # 2. Refuel before spending the money on goods.
    low = needs_fuel(facts, trade.refuel_below_fraction) or (visit.top_up and needs_fuel(facts, 1.0))
    if low and "FUEL" in here.prices and not visit.fuel_unavailable:
        return Step("refuel" if facts.docked else "dock", Phase.REFUEL)

    # 3. Buy for the next stop.
    room = facts.cargo.capacity - facts.cargo.units
    spent = spent_on_cargo(facts, costs)
    spendable = max(0, trade.max_spend - spent)
    if credits is not None:
        spendable = min(spendable, credits)
    if room > 0 and not visit.out_of_credits:
        target = views.get(next_stop)
        if target is None or not target.is_fresh(trade.max_price_age_minutes * 60):
            affordable = [
                symbol
                for symbol in (leg_goods(trade, here, target) if target else trade.goods or here.exports - NEVER_SELL)
                if symbol in here.prices
                and here.prices[symbol].purchase_price
                <= min(spendable, trade.limits_for(symbol).max_buy_price or math.inf)
            ]
            if affordable and not visit.asked_next:
                return Step("check_market", Phase.CHECK_PRICES, {"waypoint": next_stop})
            if affordable:
                if visit.traded:
                    return Step("get_market", Phase.CHECK_PRICES)
                why = f"{next_stop} prices are unknown or old; not buying"
                return go_to(facts, next_stop, Phase.CHECK_PRICES, flight_mode, why)
        else:
            for offer in offers(trade, here, target):
                if offer.symbol in visit.unbuyable:
                    continue
                units = min(
                    room,
                    offer.buy_volume,
                    trade.max_lots_per_good * offer.sell_volume - facts.cargo.units_of(offer.symbol),
                    spendable // max(1, offer.buy_price),
                )
                if units > 0:
                    prices = {"price": offer.buy_price, "expect": offer.sell_price}
                    return trade_step(
                        "buy", Phase.BUY, {"symbol": offer.symbol, "units": units, **prices}, f"for {next_stop}"
                    )

    # 4. Leave the cache with the prices our trades left behind, then move on.
    if visit.traded:
        return Step("get_market", Phase.CHECK_PRICES)
    reason = _reason_to_move_on(facts.waypoint, trade, views, cargo, costs, room, spendable)
    if reason is not None:
        return go_to(facts, next_stop, Phase.GO_TO_MARKET, flight_mode, reason)
    if cargo:
        held = ", ".join(f"{s} {facts.cargo.units_of(s)} (min {sell_floor(s, trade, costs)})" for s in cargo)
        why = f"no stop pays enough for {held}; {spent} of maxSpend {trade.max_spend} is tied up in the hold"
        return Step("idle", Phase.IDLE, reason=why)
    return Step("idle", Phase.IDLE, reason="nothing on the route can be traded within the limits")


# --------------------------------------------------------------------------
# Runtime
# --------------------------------------------------------------------------


class Merchant(ShipBehavior):
    """Runs one ship's ``trade`` orders."""

    visit: TradeVisit

    def __init__(self, orders: ShipOrders, scheduler: Any, store: Any, prices: Any = None, **kwargs: Any) -> None:
        super().__init__(orders, scheduler, store, prices, **kwargs)
        assert orders.spec.trade is not None
        self.trade: TradeSpec = orders.spec.trade
        self.book = CostBook(store.connection)
        self.credits: int | None = None
        # Since the last lap line.
        self.lap_units = 0
        self.lap_sales = 0
        self.lap_goods_cost = 0
        self.lap_unknown_cost = False
        # Stops we flew to for prices and have not been able to buy for since.
        self._checked: set[str] = set()

    def _new_visit(self) -> TradeVisit:
        return TradeVisit()

    def _decide(self) -> Step:
        assert self.facts is not None
        wall = self.wall_clock()
        views = {stop: view for stop in self.trade.route if (view := self.prices.view(stop, wall)) is not None}
        if self.facts.waypoint in self.trade.route:
            next_view = views.get(self.trade.next_stop(self.facts.waypoint))
            if next_view is not None and next_view.is_fresh(self.trade.max_price_age_minutes * 60):
                self._checked.discard(next_view.waypoint)
        return decide(
            self.facts,
            self.trade,
            self.visit,
            views,
            self.book.costs(self.symbol),
            self.credits,
            self.flight_mode_override or self.spec.flight_mode,
            self.clock(),
        )

    async def _after_resync(self) -> None:
        assert self.facts is not None
        self.book.reconcile(self.symbol, self.facts.cargo)

    async def _refresh_credits(self) -> None:
        try:
            data = await self.scheduler.submit(self._with_timeout(endpoints.get_player()))
            self.credits = int(data["credits"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - buying works without it; the server checks too
            self.credits = None
            log.warning("%s cannot read our credits: %s", self.symbol, exc)

    # -- steps ---------------------------------------------------------------

    def _task_for(self, step: Step) -> Task:
        if step.action == "buy":
            return endpoints.buy(self.symbol, step.args["symbol"], step.args["units"], self.priority)
        if step.action == "check_market":
            return endpoints.get_market(self.symbol, step.args["waypoint"], self.priority)
        return super()._task_for(step)

    async def _perform(self, step: Step) -> None:
        assert self.facts is not None
        if step.action == "buy":
            a = step.args
            self.book.begin_purchase(self.symbol, a["symbol"], a["units"], a["price"], self.facts.waypoint)
        if step.action == "get_market" and self.clock() - self.visit.read_at > READING_MAX_AGE:
            # Just arrived, or rested here a while: start the visit over, and
            # see what the other ships have earned or spent in the meantime.
            self.visit = self._new_visit()
            await self._refresh_credits()
        await super()._perform(step)

    def _applied(self, step: Step, data: dict[str, Any], now: float) -> str:
        assert self.facts is not None
        player = data.get("agent")  # the API's name for our account
        if isinstance(player, dict) and player.get("credits") is not None:
            self.credits = int(player["credits"])
        tx = data.get("transaction") or {}
        symbol, units = tx.get("tradeSymbol"), int(tx.get("units", 0))
        price, total = tx.get("pricePerUnit"), int(tx.get("totalPrice", 0))

        if step.action == "buy":
            self.visit.traded.add(step.args["symbol"])
            self.book.finish_purchase(self.symbol, step.args["symbol"], units, total)
            expect = step.args["expect"]
            spent = spent_on_cargo(self.facts, self.book.costs(self.symbol))
            next_stop = self.trade.next_stop(self.facts.waypoint)
            self.store.record_event(self.symbol, "buy", {**tx, "sellAt": next_stop, "expectedSellPrice": expect})
            return (
                f"{symbol} {units} @ {price} = {total} cr, expect {expect} at {next_stop} "
                f"(margin {expect - int(price or 0)}); spent {spent} of {self.trade.max_spend}, credits {self.credits}"
            )

        if step.action == "sell":
            self.visit.traded.add(step.args["symbol"])
            paid = self.book.costs(self.symbol).get(step.args["symbol"])
            cost = round(units * paid.unit_cost) if paid is not None else None
            self.book.reconcile(self.symbol, self.facts.cargo)
            self.lap_units += units
            self.lap_sales += total
            self.lap_goods_cost += cost or 0
            self.lap_unknown_cost |= cost is None
            profit = None if cost is None else total - cost
            self.store.record_event(self.symbol, "sell", {**tx, "cost": cost, "profit": profit})
            bought = f"profit {profit} (paid {cost})" if cost is not None else "profit ? (cost not known)"
            return f"{symbol} {units} @ {price} = {total} cr, {bought}; credits {self.credits}"

        if step.action == "check_market":
            self.visit.asked_next = True
            market = Market.model_validate(data)
            self.prices.record(market, self.wall_clock(), self.symbol)
            count = len(market.trade_goods)
            seen = f"{count} prices" if count else "no prices, none of our ships is there"
            return f"{step.args['waypoint']} from here: {seen}"

        detail = super()._applied(step, data, now)
        if step.action == "get_market":
            self.visit.read_at = now
            self.visit.traded.clear()
        elif step.action == "refuel":
            self.visit.top_up = False
        elif step.action == "navigate":
            stop = step.args["waypoint"]
            if step.phase == Phase.CHECK_PRICES:
                self._warn_if_prices_never_keep(stop)
            if stop == self.trade.route[0] and self.lap_units:
                self._finish_lap()
        return detail

    def _warn_if_prices_never_keep(self, stop: str) -> None:
        """Flying to ``stop`` for prices again, unused, means they expire before we are back."""
        view = self.prices.view(stop, self.wall_clock())
        if stop in self._checked and view is not None and view.age is not None and view.priced_by == self.symbol:
            log.warning(
                "%s read the prices at %s %.0f min ago and may not buy on them: maxPriceAgeMinutes is %g; "
                "raise it above the time a lap takes",
                self.symbol,
                stop,
                view.age / 60,
                self.trade.max_price_age_minutes,
            )
        self._checked.add(stop)

    def _finish_lap(self) -> None:
        self.cycles += 1
        profit = self.lap_sales - self.lap_goods_cost - self.cycle_fuel_cost
        log.info(
            "%s lap %d: sold %d units for %d cr, goods %d cr, fuel %d cr, profit %d cr%s",
            self.symbol,
            self.cycles,
            self.lap_units,
            self.lap_sales,
            self.lap_goods_cost,
            self.cycle_fuel_cost,
            profit,
            " (some goods had no known cost)" if self.lap_unknown_cost else "",
            extra={"ship": self.symbol},
        )
        self.store.set_status(self.symbol, cycles_completed=self.cycles, last_cycle_credits=self.lap_sales)
        self.store.record_event(
            self.symbol,
            "cycle",
            {
                "credits": self.lap_sales,
                "units_sold": self.lap_units,
                "goods_cost": self.lap_goods_cost,
                "fuel_cost": self.cycle_fuel_cost,
                "profit": profit,
            },
        )
        self.lap_units = self.lap_sales = self.lap_goods_cost = self.cycle_fuel_cost = 0
        self.lap_unknown_cost = False

    def _set_phase(self, phase: Phase, reason: str = "") -> None:
        # A resting ship reads the market every minute: still resting, no news.
        if self.phase == Phase.IDLE and phase == Phase.CHECK_PRICES and not reason:
            return
        super()._set_phase(phase, reason)

    # -- errors --------------------------------------------------------------

    async def _handle_own_error(self, step: Step, exc: Exception) -> bool:
        assert self.facts is not None
        refused = isinstance(exc, ApiError) and exc.status < 500
        if step.action == "buy" and (refused or isinstance(exc, TaskExpired)):
            # Nothing was bought. After any other error it is unknown, and the
            # resync compares the books with the hold.
            self.book.finish_purchase(self.symbol, step.args["symbol"], 0, 0)
        if not isinstance(exc, ApiError) or isinstance(exc, AuthError):
            return False
        code = exc.code
        if code == ErrorCode.RESOURCE_LOCKED:
            # Another ship's trade was still using our credits. Look again:
            # that trade may have been at this market.
            self.visit.market = None
            await asyncio.sleep(min(LOCK_RETRY_SECONDS, self.error_backoff))
            return True
        if step.action == "buy" and code == ErrorCode.MARKET_INSUFFICIENT_CREDITS:
            if self.visit.asked_credits:
                self.visit.out_of_credits = True
            else:
                self.visit.asked_credits = True
                await self._refresh_credits()
            return True
        if step.action == "buy" and code in (ErrorCode.MARKET_NO_PURCHASE, ErrorCode.MARKET_NOT_SOLD):
            self.visit.unbuyable.add(step.args["symbol"])
            return True
        if (
            step.action == "navigate"
            and code == ErrorCode.NAVIGATE_INSUFFICIENT_FUEL
            and not self.visit.top_up
            and not self.visit.fuel_unavailable
            and needs_fuel(self.facts, 1.0)
        ):
            self.visit.top_up = True  # fill the tank here, if the market sells fuel, before drifting
            return True
        return False
