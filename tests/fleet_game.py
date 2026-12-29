"""A small simulated game for whole fleets, and an event loop that skips the waiting.

``FleetGame`` answers API calls the way the server documents them, for any
number of ships, and refuses what the server would refuse. ``fly()`` runs the
real Fleet, Scheduler and behaviors against it on a virtual clock, so hours of
play take a moment.
"""

from __future__ import annotations

import asyncio
import functools
import random
import selectors
from collections import Counter
from datetime import datetime, timedelta, timezone

from spacetraders_agent.api.client import ApiResponse
from spacetraders_agent.api.errors import ErrorCode, TransportError
from spacetraders_agent.behaviors.hauler import Hauler
from spacetraders_agent.behaviors.miner import Miner
from spacetraders_agent.fleet import Fleet
from spacetraders_agent.orders.models import API_VERSION, ShipOrders
from spacetraders_agent.sched.scheduler import Scheduler
from spacetraders_agent.state.store import Store
from spacetraders_agent.surveys import SurveyStore

START = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
COOLDOWN, FLIGHT, LATENCY, LEG_FUEL = 70, 300, 0.2, 60
GEAR = {
    "miner": ([{"symbol": "MOUNT_MINING_LASER_I"}, {"symbol": "MOUNT_SURVEYOR_I"}], []),
    "siphoner": ([{"symbol": "MOUNT_GAS_SIPHON_I"}], [{"symbol": "MODULE_GAS_PROCESSOR_I"}]),
    "hauler": ([], []),
}


class Refused(Exception):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code, self.data = code, data or {}


class FleetGame:
    def __init__(self, deposits, markets, seed=1):
        self.deposits = deposits  # waypoint -> goods that come out of it
        self.markets = markets  # waypoint -> {good: sell price}
        self.random = random.Random(seed)
        self.ships = {}
        self.contracts = {}
        self.credits = 100_000
        self.busy = set()  # ships a running request touches
        self.lose = {}  # op -> how many answers get lost after the call took effect
        self.refuse = {}  # op -> list of Refused, used up in order
        self.log = []  # (time, op, ship, detail)

    def add(self, symbol, kind, waypoint, capacity, cargo=None, fuel=400):
        self.ships[symbol] = {
            "kind": kind, "at": waypoint, "docked": False, "arrival": 0.0, "capacity": capacity,
            "cargo": Counter(cargo or {}), "fuel": fuel, "ready": 0.0,
        }  # fmt: skip

    def add_contract(self, id_, good, destination, units):
        self.contracts[id_] = {"good": good, "to": destination, "need": units, "done": 0, "fulfilled": False}

    @staticmethod
    def now():
        return asyncio.get_running_loop().time()

    def wall(self):
        return START + timedelta(seconds=self.now() - VirtualLoop.START)

    def ops(self, op, ship=None):
        return [entry for entry in self.log if entry[1] == op and ship in (None, entry[2])]

    # -- Transport -----------------------------------------------------------

    async def send(self, task):
        parts = task.path.strip("/").split("/")
        ship = task.ship
        touched = {ship, (task.body or {}).get("shipSymbol", ship)} if task.method != "GET" else set()
        if touched & self.busy:
            return self._error(409, ErrorCode.RESOURCE_LOCKED, "locked")
        self.busy |= touched
        try:
            await asyncio.sleep(LATENCY)
            planned = self.refuse.get(task.op)
            if planned:
                raise planned.pop(0)
            data, detail = getattr(self, f"do_{task.op}")(self.ships.get(ship), task.body or {}, parts)
            self.log.append((self.now(), task.op, ship, detail))
        except Refused as exc:
            self.log.append((self.now(), f"refused_{task.op}", ship, exc.code))
            return self._error(400, exc.code, str(exc), exc.data)
        finally:
            self.busy -= touched
        if self.lose.get(task.op):
            self.lose[task.op] -= 1
            raise TransportError("the answer was lost")
        return ApiResponse(200, {}, {"data": data})

    @staticmethod
    def _error(status, code, message, data=None):
        return ApiResponse(status, {}, {"error": {"code": int(code), "message": message, "data": data or {}}})

    # -- what the server sends -----------------------------------------------

    def nav(self, s):
        left = max(0.0, s["arrival"] - self.now())
        return {
            "systemSymbol": "X1-AB12",
            "waypointSymbol": s["at"],
            "status": "IN_TRANSIT" if left else "DOCKED" if s["docked"] else "IN_ORBIT",
            "flightMode": "CRUISE",
            "route": {
                "destination": {"symbol": s["at"]},
                "origin": {"symbol": s["at"]},
                "departureTime": self.wall().isoformat(),
                "arrival": (self.wall() + timedelta(seconds=left)).isoformat(),
            },
        }

    @staticmethod
    def hold(s):
        items = [{"symbol": g, "units": n} for g, n in s["cargo"].items() if n]
        return {"capacity": s["capacity"], "units": s["cargo"].total(), "inventory": items}

    @staticmethod
    def tank(s):
        return {"current": s["fuel"], "capacity": 400}

    def cooldown(self, s, symbol="X"):
        left = max(0, round(s["ready"] - self.now()))
        return {"shipSymbol": symbol, "totalSeconds": COOLDOWN, "remainingSeconds": left}

    def present(self, s, docked):
        if self.now() < s["arrival"]:
            raise Refused(ErrorCode.SHIP_IN_TRANSIT, "in transit")
        if docked is not None and s["docked"] != docked:
            raise Refused(ErrorCode.NOT_DOCKED if docked else ErrorCode.NOT_IN_ORBIT, "wrong state")

    def take(self, s, good, units):
        if units <= 0 or s["cargo"][good] < units:
            raise Refused(ErrorCode.CARGO_UNIT_COUNT, f"does not hold {units} {good}")
        s["cargo"][good] -= units

    # -- calls ---------------------------------------------------------------

    def do_get_ship(self, s, body, parts):
        mounts, modules = GEAR[s["kind"]]
        return {
            "symbol": parts[2], "nav": self.nav(s), "cargo": self.hold(s), "fuel": self.tank(s),
            "cooldown": self.cooldown(s), "mounts": mounts, "modules": modules,
        }, None  # fmt: skip

    def do_orbit(self, s, body, parts):
        self.present(s, None)
        s["docked"] = False
        return {"nav": self.nav(s)}, s["at"]

    def do_dock(self, s, body, parts):
        self.present(s, None)
        s["docked"] = True
        return {"nav": self.nav(s)}, s["at"]

    def do_navigate(self, s, body, parts):
        self.present(s, False)
        assert body["waypointSymbol"] != s["at"], "already there"
        if s["fuel"] < LEG_FUEL:
            raise Refused(ErrorCode.NAVIGATE_INSUFFICIENT_FUEL, "not enough fuel")
        s["fuel"] -= LEG_FUEL
        s["at"], s["arrival"] = body["waypointSymbol"], self.now() + FLIGHT
        return {"nav": self.nav(s), "fuel": self.tank(s)}, (s["at"], s["cargo"].total())

    def gather(self, s, key):
        self.present(s, False)
        if self.now() < s["ready"]:
            raise Refused(ErrorCode.COOLDOWN_CONFLICT, "cooling down", {"cooldown": self.cooldown(s)})
        room = s["capacity"] - s["cargo"].total()
        if room <= 0:
            raise Refused(ErrorCode.CARGO_FULL, "full")
        good, units = self.random.choice(self.deposits[s["at"]]), min(room, self.random.randint(3, 8))
        s["cargo"][good] += units
        s["ready"] = self.now() + COOLDOWN
        return {
            "cooldown": self.cooldown(s),
            key: {"yield": {"symbol": good, "units": units}},
            "cargo": self.hold(s),
        }, (good, units)

    def do_extract(self, s, body, parts):
        return self.gather(s, "extraction")

    def do_siphon(self, s, body, parts):
        return self.gather(s, "siphon")

    def do_transfer(self, s, body, parts):
        other = self.ships.get(body["shipSymbol"])
        if other is None:
            raise Refused(ErrorCode.TRANSFER_SHIP_NOT_FOUND, "no such ship")
        self.present(s, None)
        if other["at"] != s["at"] or self.now() < other["arrival"]:
            raise Refused(ErrorCode.TRANSFER_LOCATION, "not in the same place")
        self.present(other, s["docked"])
        units = body["units"]
        if other["cargo"].total() + units > other["capacity"]:
            raise Refused(ErrorCode.CARGO_EXCEEDS_LIMIT, "does not fit")
        self.take(s, body["tradeSymbol"], units)
        other["cargo"][body["tradeSymbol"]] += units
        return {"cargo": self.hold(s)}, (body["shipSymbol"], body["tradeSymbol"], units)

    def do_jettison(self, s, body, parts):
        self.take(s, body["symbol"], body["units"])
        return {"cargo": self.hold(s)}, (body["symbol"], body["units"])

    def do_get_market(self, s, body, parts):
        goods = {**self.markets[parts[3]], "FUEL": 60}
        rows = [
            {"symbol": g, "type": "IMPORT", "tradeVolume": 20, "supply": "LIMITED", "purchasePrice": p + 5, "sellPrice": p}
            for g, p in goods.items()
        ]
        return {"symbol": parts[3], "tradeGoods": rows}, parts[3]

    def do_sell(self, s, body, parts):
        self.present(s, True)
        good, units = body["symbol"], body["units"]
        assert units <= 20, "over the trade volume"
        price = self.markets[s["at"]].get(good)
        if price is None:
            raise Refused(ErrorCode.MARKET_NOT_SOLD, "not sold here")
        self.take(s, good, units)
        self.credits += price * units
        return {
            "agent": {"credits": self.credits},
            "cargo": self.hold(s),
            "transaction": {"type": "SELL", "tradeSymbol": good, "units": units, "pricePerUnit": price, "totalPrice": price * units},
        }, (good, units)  # fmt: skip

    def do_refuel(self, s, body, parts):
        self.present(s, True)
        s["fuel"] = 400
        tx = {"type": "PURCHASE", "tradeSymbol": "FUEL", "units": 3, "pricePerUnit": 65, "totalPrice": 195}
        return {"fuel": self.tank(s), "transaction": tx}, 195

    def contract(self, id_):
        c = self.contracts[id_]
        term = {"tradeSymbol": c["good"], "destinationSymbol": c["to"], "unitsRequired": c["need"], "unitsFulfilled": c["done"]}
        return {
            "id": id_, "factionSymbol": "COSMIC", "type": "PROCUREMENT", "accepted": True, "fulfilled": c["fulfilled"],
            "terms": {"deadline": "2030-01-01T00:00:00Z", "deliver": [term]},
        }  # fmt: skip

    def do_get_contract(self, s, body, parts):
        return self.contract(parts[2]), None

    def do_deliver_contract(self, s, body, parts):
        c, units = self.contracts[parts[2]], body["units"]
        self.present(s, True)
        assert (s["at"], body["tradeSymbol"]) == (c["to"], c["good"])
        if c["fulfilled"]:
            raise Refused(ErrorCode.CONTRACT_FULFILLED, "the contract is fulfilled")
        if c["done"] + units > c["need"]:  # another ship delivered in the meantime
            raise Refused(ErrorCode.DELIVER_FULFILLED, "more than the contract still needs")
        self.take(s, c["good"], units)
        c["done"] += units
        return {"contract": self.contract(parts[2]), "cargo": self.hold(s)}, units

    def do_fulfill_contract(self, s, body, parts):
        c = self.contracts[parts[2]]
        assert c["done"] == c["need"]
        if c["fulfilled"]:
            raise Refused(ErrorCode.CONTRACT_FULFILLED, "the contract is fulfilled")
        c["fulfilled"] = True
        return {"contract": self.contract(parts[2]), "agent": {"credits": self.credits}}, parts[2]


# --------------------------------------------------------------------------
# Running a fleet on a virtual clock
# --------------------------------------------------------------------------


class _InstantSelector(selectors.DefaultSelector):
    """Instead of sleeping until the next timer, move the clock there."""

    loop = None

    def select(self, timeout=None):
        if timeout is None:
            raise AssertionError("every ship is waiting for something that will never happen")
        # Always move a little, as a real clock does: a wait can be too short to
        # change the time at all, and whoever asked for it would ask forever.
        self.loop.elapsed += max(1e-6, timeout)
        return super().select(0)


class VirtualLoop(asyncio.SelectorEventLoop):
    START = 1000.0

    def __init__(self):
        selector = _InstantSelector()
        selector.loop, self.elapsed = self, 0.0
        super().__init__(selector)

    def time(self):
        return self.START + self.elapsed


def ship_orders(ship, **spec):
    return ShipOrders.model_validate(
        {
            "apiVersion": API_VERSION,
            "kind": "ShipOrders",
            "metadata": {"name": ship.lower()},
            "spec": {"shipSymbol": ship, **spec},
        }
    )


class Session:
    """One run of the bot against a game; start another on the same store to restart it."""

    def __init__(self, game, store):
        clocks = {"clock": asyncio.get_running_loop().time, "wall_clock": game.wall}
        self.scheduler = Scheduler(game, **{"clock": clocks["clock"]})
        self.behaviors = {}

        def tracked(cls, orders, *args):
            behavior = cls(orders, *args, **clocks)
            self.behaviors[orders.spec.ship_symbol] = behavior
            return behavior

        self.fleet = Fleet(
            None, self.scheduler, store, SurveyStore(store.connection),
            miner_factory=functools.partial(tracked, Miner), hauler_factory=functools.partial(tracked, Hauler),
        )  # fmt: skip
        self._loop = asyncio.create_task(self.scheduler.run())

    async def order(self, *orders):
        await self.fleet.reconcile({o.spec.ship_symbol: o for o in orders})
        await asyncio.sleep(0)  # let the new behaviors start

    async def stop(self):
        await self.fleet.stop_all()
        self._loop.cancel()
        await asyncio.gather(self._loop, return_exceptions=True)


async def until(condition, hours=12.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + hours * 3600
    while not condition():
        assert loop.time() < deadline, f"did not happen within {hours} hours"
        await asyncio.sleep(1)


def play(scenario):
    """Run an async test on the virtual clock."""

    @functools.wraps(scenario)
    def run(*args, **kwargs):
        loop = VirtualLoop()
        try:
            loop.run_until_complete(scenario(*args, **kwargs))
        finally:
            loop.close()

    return run


def fly(game, *orders, store=None):
    """``async with fly(game, *orders) as session``: the fleet runs inside the block."""
    return _Flight(game, orders, store or Store(":memory:"))


class _Flight:
    def __init__(self, game, orders, store):
        self.game, self.orders, self.store = game, orders, store

    async def __aenter__(self):
        self.session = Session(self.game, self.store)
        await self.session.order(*self.orders)
        return self.session

    async def __aexit__(self, *exc):
        await self.session.stop()
