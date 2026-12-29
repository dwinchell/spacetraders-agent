"""A small in-memory game with one contract, several ships and prices that move with every trade."""

from __future__ import annotations

import asyncio
import math
from datetime import datetime, timedelta, timezone

from helpers import DROP, STOP_A, STOP_B, trade_market

from spacetraders_agent.api.errors import ApiError, ErrorCode
from spacetraders_agent.behaviors.contractor import Contractor
from spacetraders_agent.orders.models import API_VERSION, ShipOrders
from spacetraders_agent.state.store import Store

START = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
CONTRACT = "c-1"
PLACES = {STOP_A: (0, 0), STOP_B: (60, 0), DROP: (0, 90)}
SPEED = 30


class ContractGame:
    def __init__(
        self,
        markets=None,
        wants=None,
        payment=(1_000, 9_000),
        hours=24.0,
        credits=100_000,
        accepted=True,
        kind="PROCUREMENT",
    ):
        markets = markets or {STOP_A: {"IRON": ("EXPORT", 40, 38), "FUEL": ("EXCHANGE", 50, 45)}}
        self.t = 1000.0
        self.markets = {wp: {s: list((*g, 20)[:4]) for s, g in goods.items()} for wp, goods in markets.items()}
        self.usual = {wp: {s: list(g) for s, g in goods.items()} for wp, goods in self.markets.items()}
        self.credits = credits
        self.ships = {}
        self.deadline = START + timedelta(hours=hours)
        self.contract = {
            "id": CONTRACT,
            "factionSymbol": "COSMIC",
            "type": kind,
            "accepted": accepted,
            "fulfilled": False,
            "deadlineToAccept": (START + timedelta(hours=2)).isoformat(),
            "terms": {
                "deadline": self.deadline.isoformat(),
                "payment": {"onAccepted": payment[0], "onFulfilled": payment[1]},
                "deliver": [
                    {"tradeSymbol": s, "destinationSymbol": to, "unitsRequired": n, "unitsFulfilled": 0}
                    for s, (n, to) in (wants or {"IRON": (80, DROP)}).items()
                ],
            },
        }
        self.gone = False
        self.trades = []  # (ship, waypoint, symbol, units, price)
        self.spent = 0
        self.ops = []
        self.failures = {}  # op -> list of (apply the call first?, exception)

    # -- setup -----------------------------------------------------------------

    def add_ship(self, symbol="SHIP-1", waypoint=STOP_A, capacity=40, cargo=None, fuel=400):
        self.ships[symbol] = {
            "waypoint": waypoint,
            "docked": False,
            "arrival": 0.0,
            "capacity": capacity,
            "cargo": dict(cargo or {}),
            "fuel": fuel,
            "ready": self.t,
        }

    def accept(self):
        self.contract["accepted"] = True
        self.credits += self.contract["terms"]["payment"]["onAccepted"]

    def units(self, symbol="IRON"):
        return sum(ship["cargo"].get(symbol, 0) for ship in self.ships.values())

    @property
    def fulfilled(self):
        return self.contract["fulfilled"]

    # -- the clocks and the server ----------------------------------------------

    def clock(self):
        return self.t

    def wall(self):
        return START + timedelta(seconds=self.t - 1000.0)

    async def submit(self, task):
        self.ops.append((task.ship, task.op))
        await asyncio.sleep(0)
        planned = self.failures.get(task.op)
        lost, exc = planned.pop(0) if planned else (False, None)
        if exc is not None and not lost:
            raise exc
        response = getattr(self, f"do_{task.op}")(task)
        await asyncio.sleep(0)  # the answer travels back while other ships act
        if exc is not None:
            raise exc
        return response

    def nav(self, symbol):
        ship, now = self.ships[symbol], self.wall()
        moving = self.t < ship["arrival"]
        return {
            "systemSymbol": "X1-AB12",
            "waypointSymbol": ship["waypoint"],
            "status": "IN_TRANSIT" if moving else "DOCKED" if ship["docked"] else "IN_ORBIT",
            "flightMode": "CRUISE",
            "route": {
                "destination": {"symbol": ship["waypoint"]},
                "origin": {"symbol": ship["waypoint"]},
                "departureTime": now.isoformat(),
                "arrival": (now + timedelta(seconds=max(0.0, ship["arrival"] - self.t))).isoformat(),
            },
        }

    def hold(self, symbol):
        ship = self.ships[symbol]
        items = [{"symbol": s, "units": u} for s, u in ship["cargo"].items() if u]
        return {"capacity": ship["capacity"], "units": sum(i["units"] for i in items), "inventory": items}

    def tank(self, symbol):
        return {"current": self.ships[symbol]["fuel"], "capacity": 400}

    def here(self, symbol, docked):
        ship = self.ships[symbol]
        assert self.t >= ship["arrival"], "acted while in transit"
        assert ship["docked"] == docked
        return ship

    def do_get_player(self, task):
        return {"symbol": "CALLSIGN", "credits": self.credits}

    def do_get_ship(self, task):
        s = task.ship
        return {"symbol": s, "nav": self.nav(s), "cargo": self.hold(s), "fuel": self.tank(s), "engine": {"speed": SPEED}}

    def do_get_waypoint(self, task):
        waypoint = task.path.split("/")[4]
        return {"symbol": waypoint, "type": "PLANET", "x": PLACES[waypoint][0], "y": PLACES[waypoint][1]}

    def do_get_market(self, task):
        waypoint = task.path.split("/")[4]
        if waypoint not in self.markets:
            raise ApiError(404, ErrorCode.MARKET_NOT_FOUND, "no market")
        response = trade_market(waypoint, **self.markets[waypoint])
        seen = any(s["waypoint"] == waypoint and self.t >= s["arrival"] for s in self.ships.values())
        return response if seen else {**response, "tradeGoods": []}

    def do_dock(self, task):
        assert self.t >= self.ships[task.ship]["arrival"]
        self.ships[task.ship]["docked"] = True
        return {"nav": self.nav(task.ship)}

    def do_orbit(self, task):
        assert self.t >= self.ships[task.ship]["arrival"]
        self.ships[task.ship]["docked"] = False
        return {"nav": self.nav(task.ship)}

    def do_navigate(self, task):
        ship, to = self.here(task.ship, docked=False), task.body["waypointSymbol"]
        distance = max(1, round(math.dist(PLACES[ship["waypoint"]], PLACES[to])))
        assert to != ship["waypoint"]
        if ship["fuel"] < distance:
            raise ApiError(400, ErrorCode.NAVIGATE_INSUFFICIENT_FUEL, "not enough fuel")
        ship["fuel"] -= distance
        ship["waypoint"], ship["arrival"] = to, self.t + 15 + distance * 25 / SPEED
        return {"nav": self.nav(task.ship), "fuel": self.tank(task.ship)}

    def do_refuel(self, task):
        ship = self.here(task.ship, docked=True)
        assert "FUEL" in self.markets[ship["waypoint"]]
        ship["fuel"] = 400
        self.credits -= 150
        return {
            "fuel": self.tank(task.ship),
            "agent": {"credits": self.credits},
            "transaction": {"type": "PURCHASE", "tradeSymbol": "FUEL", "units": 3, "pricePerUnit": 50, "totalPrice": 150},
        }

    def do_buy(self, task):
        ship = self.here(task.ship, docked=True)
        symbol, units = task.body["symbol"], task.body["units"]
        good = self.markets[ship["waypoint"]][symbol]
        assert 0 < units <= good[3], "over the trade volume"
        price = good[1]
        if price * units > self.credits:
            raise ApiError(400, ErrorCode.MARKET_INSUFFICIENT_CREDITS, "not enough credits")
        self.credits -= price * units
        self.spent += price * units
        ship["cargo"][symbol] = ship["cargo"].get(symbol, 0) + units
        assert sum(ship["cargo"].values()) <= ship["capacity"]
        good[1] = math.ceil(good[1] * 1.05)
        self.trades.append((task.ship, ship["waypoint"], symbol, units, price))
        tx = {"type": "PURCHASE", "tradeSymbol": symbol, "units": units, "pricePerUnit": price, "totalPrice": price * units}
        return {"agent": {"credits": self.credits}, "cargo": self.hold(task.ship), "transaction": tx}

    def open_contract(self):
        if not self.gone and not self.fulfilled and self.wall() > self.deadline:
            self.gone = True
            self.credits -= self.contract["terms"]["payment"]["onAccepted"]  # the faction takes it back
        if self.gone:
            raise ApiError(404, 404, "no such contract")
        return self.contract

    def copy(self):
        terms = self.contract["terms"]
        return {**self.contract, "terms": {**terms, "deliver": [dict(d) for d in terms["deliver"]]}}

    def do_get_contract(self, task):
        assert task.path == f"/my/contracts/{CONTRACT}"
        self.open_contract()
        return self.copy()

    def do_deliver_contract(self, task):
        contract, ship = self.open_contract(), self.here(task.ship, docked=True)
        symbol, units = task.body["tradeSymbol"], task.body["units"]
        assert contract["accepted"] and ship["cargo"].get(symbol, 0) >= units > 0
        term = next(d for d in contract["terms"]["deliver"] if d["tradeSymbol"] == symbol)
        assert ship["waypoint"] == term["destinationSymbol"]
        if units > term["unitsRequired"] - term["unitsFulfilled"]:
            raise ApiError(400, ErrorCode.DELIVER_FULFILLED, "more than the contract needs")
        ship["cargo"][symbol] -= units
        term["unitsFulfilled"] += units
        return {"contract": self.copy(), "cargo": self.hold(task.ship)}

    def do_fulfill_contract(self, task):
        contract = self.open_contract()
        assert contract["accepted"] and all(d["unitsFulfilled"] == d["unitsRequired"] for d in contract["terms"]["deliver"])
        if contract["fulfilled"]:
            raise ApiError(400, ErrorCode.CONTRACT_FULFILLED, "already fulfilled")
        contract["fulfilled"] = True
        self.credits += contract["terms"]["payment"]["onFulfilled"]
        return {"contract": self.copy(), "agent": {"credits": self.credits}}


def contract_orders(ship="SHIP-1", **contract):
    body = {"contractId": CONTRACT, "buyAt": [STOP_A], "maxSpend": 1_000_000, **contract}
    return ShipOrders.model_validate(
        {
            "apiVersion": API_VERSION,
            "kind": "ShipOrders",
            "metadata": {"name": ship.lower()},
            "spec": {"shipSymbol": ship, "contract": body},
        }
    )


def contractor(game, store=None, ship="SHIP-1", **contract):
    if ship not in game.ships:
        game.add_ship(ship)
    store = store or Store(":memory:")
    kwargs = {"clock": game.clock, "wall_clock": game.wall, "error_backoff": 0, "idle_seconds": 0}
    return Contractor(contract_orders(ship, **contract), game, store, **kwargs)


async def fly(game, behaviors, until, hours=48.0, recover=0.05):
    """Let all ships act at the same time until ``until()`` holds or the hours are over."""
    behaviors = behaviors if isinstance(behaviors, list) else [behaviors]
    end = game.t + hours * 3600

    async def act(behavior):
        ship = game.ships[behavior.symbol]
        step = await (behavior.step_once() if behavior.facts is not None else behavior.resync())
        resting = step is not None and step.action in ("idle", "halt")
        ship["ready"] = max(ship["arrival"] + 1, game.t + (61 if resting else 1))

    while not until() and game.t < end:
        ready = {b: game.ships[b.symbol]["ready"] for b in behaviors}
        now = max(game.t, min(ready.values()))
        for waypoint, goods in game.markets.items():  # prices drift back to normal, by a share per minute
            for symbol, good in goods.items():
                usual = game.usual[waypoint][symbol][1]
                good[1] = math.floor(usual + (good[1] - usual) * (1 - recover) ** ((now - game.t) / 60))
        game.t = now
        await asyncio.gather(*(act(b) for b in behaviors if ready[b] <= now))
    return until()
