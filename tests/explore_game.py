"""A small in-memory universe that enforces the rules an explorer meets on the server."""

import asyncio
import math
from datetime import datetime, timedelta, timezone

from spacetraders_agent.api.endpoints import PAGE_SIZE, system_of
from spacetraders_agent.api.errors import ApiError, CooldownError, ErrorCode

START = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
HOME, NEXT, FAR = "X1-AA1", "X1-BB2", "X1-CC3"


def place(symbol, x=0, y=0, kind="PLANET", traits=(), charted=True, building=False, links=(), goods=("IRON",)):
    return {
        "symbol": symbol,
        "type": kind,
        "x": x,
        "y": y,
        "traits": list(traits),
        "charted": charted,
        "building": building,
        "links": list(links),
        "goods": list(goods),
    }


def gate(symbol, x=0, y=0, links=(), **more):
    more.setdefault("goods", ("ANTIMATTER",))
    return place(symbol, x, y, "JUMP_GATE", ("MARKETPLACE",), links=links, **more)


class Game:
    def __init__(self, *places, antimatter=1000):
        self.t = 1000.0
        self.places = {p["symbol"]: p for p in places}
        self.ships = {}
        self.antimatter = antimatter
        self.credits = 100_000
        self.calls = []  # (ship, op, what it was about)
        self.failures = {}  # op -> exceptions to raise first

    def add_ship(self, symbol, waypoint, fuel=400, capacity=400, mounts=()):
        self.ships[symbol] = {
            "at": waypoint,
            "docked": False,
            "arrival": 0.0,
            "fuel": fuel,
            "capacity": capacity,
            "mounts": list(mounts),
            "mode": "CRUISE",
            "cooldown": 0.0,
        }

    def clock(self):
        return self.t

    def wall(self):
        return START + timedelta(seconds=self.t - 1000.0)

    def ops(self, op, ship=None):
        return [what for s, o, what in self.calls if o == op and ship in (None, s)]

    async def submit(self, task):
        await asyncio.sleep(0)
        parts = task.path.split("/")
        what = parts[4] if len(parts) > 4 and parts[1] == "systems" else parts[2] if parts[1] == "systems" else None
        if what is None and task.ship is not None:
            what = (task.body or {}).get("waypointSymbol") or self.ships[task.ship]["at"]
        self.calls.append((task.ship, task.op, what))
        if self.failures.get(task.op):
            raise self.failures[task.op].pop(0)
        return getattr(self, f"do_{task.op}")(task, self.ships.get(task.ship), what)

    # -- what the server shows

    def seen(self, symbol, scanned=False):
        p = self.places[symbol]
        shown = {"symbol": symbol, "type": p["type"], "x": p["x"], "y": p["y"]}
        traits = p["traits"] if p["charted"] or scanned else ["UNCHARTED"]
        shown["traits"] = [{"symbol": t} for t in traits]
        if p["charted"]:
            shown["chart"] = {"submittedBy": "SOMEONE"}
        if not scanned:
            shown["isUnderConstruction"] = p["building"]
        return shown

    def nav(self, ship):
        moving, now = self.t < ship["arrival"], self.wall()
        return {
            "systemSymbol": system_of(ship["at"]),
            "waypointSymbol": ship["at"],
            "status": "IN_TRANSIT" if moving else "DOCKED" if ship["docked"] else "IN_ORBIT",
            "flightMode": ship["mode"],
            "route": {
                "destination": {"symbol": ship["at"]},
                "origin": {"symbol": ship["at"]},
                "departureTime": now.isoformat(),
                "arrival": (now + timedelta(seconds=max(0.0, ship["arrival"] - self.t))).isoformat(),
            },
        }

    def tank(self, ship):
        return {"current": ship["fuel"], "capacity": ship["capacity"]}

    def is_present(self, waypoint):
        return any(s["at"] == waypoint and self.t >= s["arrival"] for s in self.ships.values())

    def act(self, ship, orbit=True):
        assert self.t >= ship["arrival"], "acted while in transit"
        assert not (orbit and ship["docked"]), "must be in orbit"

    def cool(self, ship, seconds):
        if self.t < ship["cooldown"]:
            left = ship["cooldown"] - self.t
            raise CooldownError(409, 4000, "on cooldown", {"cooldown": {"remainingSeconds": left}})
        ship["cooldown"] = self.t + seconds
        return {"shipSymbol": "?", "totalSeconds": seconds, "remainingSeconds": seconds}

    # -- calls

    def do_get_player(self, task, ship, what):
        home = next(s for s in self.places if s.startswith(HOME))
        return {"symbol": "CALLSIGN", "credits": self.credits, "headquarters": home}

    def do_get_ship(self, task, ship, what):
        return {
            "symbol": task.ship,
            "nav": self.nav(ship),
            "cargo": {"capacity": 0, "units": 0, "inventory": []},
            "fuel": self.tank(ship),
            "mounts": [{"symbol": m} for m in ship["mounts"]],
        }

    def do_get_system(self, task, ship, what):
        return {"symbol": what, "type": "BLUE_STAR", "x": 1, "y": 2}

    def do_list_waypoints(self, task, ship, what):
        assert task.params["limit"] == PAGE_SIZE
        rows = [self.seen(s) for s in sorted(self.places) if system_of(s) == what]
        first = (task.params["page"] - 1) * PAGE_SIZE
        return rows[first : first + PAGE_SIZE]

    def do_get_waypoint(self, task, ship, what):
        return self.seen(what)

    def need_access(self, waypoint):
        if not self.places[waypoint]["charted"] and not self.is_present(waypoint):
            raise ApiError(400, ErrorCode.WAYPOINT_NO_ACCESS, "chart it or be there")

    def do_get_market(self, task, ship, what):
        self.need_access(what)
        p = self.places[what]
        if "MARKETPLACE" not in p["traits"]:
            raise ApiError(404, ErrorCode.MARKET_NOT_FOUND, "no market")
        refs = [{"symbol": g} for g in p["goods"]]
        priced = [
            {
                "symbol": g,
                "type": "EXCHANGE",
                "tradeVolume": 10,
                "supply": "MODERATE",
                "purchasePrice": self.antimatter if g == "ANTIMATTER" else 50,
                "sellPrice": 40,
            }
            for g in p["goods"]
        ]
        return {"symbol": what, "exchange": refs, "tradeGoods": priced if self.is_present(what) else []}

    def do_get_shipyard(self, task, ship, what):
        self.need_access(what)
        types = ["SHIP_PROBE", "SHIP_MINING_DRONE"]
        ships = [{"type": t, "supply": "HIGH", "purchasePrice": 20_000} for t in types] if self.is_present(what) else []
        return {"symbol": what, "shipTypes": [{"type": t} for t in types], "ships": ships, "modificationsFee": 0}

    def do_get_jump_gate(self, task, ship, what):
        self.need_access(what)
        return {"symbol": what, "connections": self.places[what]["links"]}

    def do_chart(self, task, ship, what):
        self.act(ship, orbit=False)
        if self.places[what]["charted"]:
            raise ApiError(400, ErrorCode.WAYPOINT_CHARTED, "already charted")
        self.places[what]["charted"] = True
        self.credits += 500
        return {"waypoint": self.seen(what), "chart": {}, "agent": {"credits": self.credits}}

    def do_scan_waypoints(self, task, ship, what):
        self.act(ship)
        cooldown = self.cool(ship, 70)
        near = [s for s in self.places if system_of(s) == system_of(what)]
        return {"cooldown": cooldown, "waypoints": [self.seen(s, scanned=True) for s in near]}

    def do_dock(self, task, ship, what):
        self.act(ship, orbit=False)
        ship["docked"] = True
        return {"nav": self.nav(ship)}

    def do_orbit(self, task, ship, what):
        self.act(ship, orbit=False)
        ship["docked"] = False
        return {"nav": self.nav(ship)}

    def do_set_flight_mode(self, task, ship, what):
        ship["mode"] = task.body["flightMode"]
        return {"nav": self.nav(ship)}

    def do_refuel(self, task, ship, what):
        assert ship["docked"] and "FUEL" in self.places[what]["goods"]
        ship["fuel"] = ship["capacity"]
        tx = {"waypointSymbol": what, "type": "PURCHASE", "tradeSymbol": "FUEL", "units": 1, "pricePerUnit": 50}
        return {"fuel": self.tank(ship), "transaction": {**tx, "totalPrice": 50}}

    def do_navigate(self, task, ship, what):
        self.act(ship)
        a, b = self.places[ship["at"]], self.places[what]
        assert a is not b and system_of(a["symbol"]) == system_of(b["symbol"])
        distance = max(1, round(math.dist((a["x"], a["y"]), (b["x"], b["y"]))))
        if ship["capacity"]:
            cost = 1 if ship["mode"] == "DRIFT" else distance
            if cost > ship["fuel"]:
                raise ApiError(400, ErrorCode.NAVIGATE_INSUFFICIENT_FUEL, "not enough fuel")
            ship["fuel"] -= cost
        ship["at"], ship["arrival"] = what, self.t + distance * (10 if ship["mode"] == "DRIFT" else 1)
        return {"nav": self.nav(ship), "fuel": self.tank(ship)}

    def do_jump(self, task, ship, what):
        self.act(ship)
        origin = self.places[ship["at"]]
        assert what in origin["links"], "not connected"
        for p, code in (
            (origin, ErrorCode.JUMP_ORIGIN_UNDER_CONSTRUCTION),
            (self.places[what], ErrorCode.JUMP_DESTINATION_UNDER_CONSTRUCTION),
        ):
            if p["building"]:
                raise ApiError(400, code, "under construction")
        if self.credits < self.antimatter:
            raise ApiError(400, ErrorCode.MARKET_INSUFFICIENT_CREDITS, "not enough credits")
        cooldown = self.cool(ship, 300)
        self.credits -= self.antimatter
        tx = {"waypointSymbol": ship["at"], "type": "PURCHASE", "tradeSymbol": "ANTIMATTER", "units": 1}
        ship["at"] = what
        return {
            "nav": self.nav(ship),
            "cooldown": cooldown,
            "transaction": {**tx, "pricePerUnit": self.antimatter, "totalPrice": self.antimatter},
            "agent": {"credits": self.credits},
        }
