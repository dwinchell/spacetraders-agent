"""Builders that turn a game action into a scheduler Task.

Paths and bodies follow the OpenAPI spec v2.3.0.
"""

from __future__ import annotations

from typing import Any

from spacetraders_agent.sched.task import Priority, Task


def system_of(waypoint: str) -> str:
    """``X1-AB12-B7`` -> ``X1-AB12``."""
    parts = waypoint.split("-")
    if len(parts) < 3:
        raise ValueError(f"not a waypoint symbol: {waypoint!r}")
    return "-".join(parts[:2])


def _ship_task(
    ship: str,
    op: str,
    method: str,
    suffix: str,
    priority: Priority,
    body: Any = None,
    not_before: float = 0.0,
) -> Task:
    path = f"/my/ships/{ship}" + (f"/{suffix}" if suffix else "")
    return Task(
        ship=ship,
        op=op,
        method=method,
        path=path,
        body=body,
        priority=priority,
        not_before=not_before,
    )


# -- global ----------------------------------------------------------------


def get_status() -> Task:
    return Task(ship=None, op="get_status", method="GET", path="/", priority=Priority.CRITICAL)


def get_player() -> Task:
    """Our account: the API's /my/agent endpoint."""
    return Task(ship=None, op="get_player", method="GET", path="/my/agent", priority=Priority.CRITICAL)


# -- ship ------------------------------------------------------------------


def get_ship(ship: str, priority: Priority) -> Task:
    return _ship_task(ship, "get_ship", "GET", "", priority)


def orbit(ship: str, priority: Priority) -> Task:
    return _ship_task(ship, "orbit", "POST", "orbit", priority)


def dock(ship: str, priority: Priority) -> Task:
    return _ship_task(ship, "dock", "POST", "dock", priority)


def set_flight_mode(ship: str, mode: str, priority: Priority) -> Task:
    return _ship_task(ship, "set_flight_mode", "PATCH", "nav", priority, body={"flightMode": mode})


def navigate(ship: str, waypoint: str, priority: Priority) -> Task:
    return _ship_task(ship, "navigate", "POST", "navigate", priority, body={"waypointSymbol": waypoint})


def survey(ship: str, priority: Priority, not_before: float = 0.0) -> Task:
    return _ship_task(ship, "survey", "POST", "survey", priority, not_before=not_before)


def extract(ship: str, priority: Priority, not_before: float = 0.0) -> Task:
    return _ship_task(ship, "extract", "POST", "extract", priority, not_before=not_before)


def extract_with_survey(ship: str, survey_raw: dict[str, Any], priority: Priority, not_before: float = 0.0) -> Task:
    # The survey must be sent back exactly as received or its signature check fails.
    return _ship_task(
        ship, "extract_survey", "POST", "extract/survey", priority, body=survey_raw, not_before=not_before
    )


def siphon(ship: str, priority: Priority, not_before: float = 0.0) -> Task:
    return _ship_task(ship, "siphon", "POST", "siphon", priority, not_before=not_before)


def jettison(ship: str, symbol: str, units: int, priority: Priority) -> Task:
    return _ship_task(ship, "jettison", "POST", "jettison", priority, body={"symbol": symbol, "units": units})


def transfer(ship: str, to_ship: str, symbol: str, units: int, priority: Priority) -> Task:
    # Both ships must be at the same waypoint, and both in orbit or both docked.
    # The response holds only the giving ship's cargo.
    body = {"tradeSymbol": symbol, "units": units, "shipSymbol": to_ship}
    return _ship_task(ship, "transfer", "POST", "transfer", priority, body=body)


def sell(ship: str, symbol: str, units: int, priority: Priority) -> Task:
    return _ship_task(ship, "sell", "POST", "sell", priority, body={"symbol": symbol, "units": units})


def buy(ship: str, symbol: str, units: int, priority: Priority) -> Task:
    return _ship_task(ship, "buy", "POST", "purchase", priority, body={"symbol": symbol, "units": units})


def refuel(ship: str, priority: Priority) -> Task:
    return _ship_task(ship, "refuel", "POST", "refuel", priority, body={})


def get_market(ship: str, waypoint: str, priority: Priority) -> Task:
    # Tied to the ship so it obeys the one-task-per-ship rule. The waypoint can
    # be anywhere, but prices are only visible while one of our ships is there.
    return Task(
        ship=ship,
        op="get_market",
        method="GET",
        path=f"/systems/{system_of(waypoint)}/waypoints/{waypoint}/market",
        priority=priority,
    )


def get_shipyard(ship: str, waypoint: str, priority: Priority) -> Task:
    # Like a market: readable from anywhere, but prices need one of our ships there.
    return Task(
        ship=ship,
        op="get_shipyard",
        method="GET",
        path=f"/systems/{system_of(waypoint)}/waypoints/{waypoint}/shipyard",
        priority=priority,
    )


def get_waypoint(ship: str, waypoint: str, priority: Priority) -> Task:
    return Task(
        ship=ship,
        op="get_waypoint",
        method="GET",
        path=f"/systems/{system_of(waypoint)}/waypoints/{waypoint}",
        priority=priority,
    )


# -- exploring -------------------------------------------------------------

# Reads are tied to the ship so they obey the one-task-per-ship rule.
PAGE_SIZE = 20  # the most the API returns per page


def _read(ship: str, op: str, path: str, priority: Priority, params: dict[str, Any] | None = None) -> Task:
    return Task(ship=ship, op=op, method="GET", path=path, params=params, priority=priority)


def get_system(ship: str, system: str, priority: Priority) -> Task:
    return _read(ship, "get_system", f"/systems/{system}", priority)


def list_waypoints(ship: str, system: str, page: int, priority: Priority) -> Task:
    params = {"limit": PAGE_SIZE, "page": page}
    return _read(ship, "list_waypoints", f"/systems/{system}/waypoints", priority, params)


def get_jump_gate(ship: str, waypoint: str, priority: Priority) -> Task:
    return _read(ship, "get_jump_gate", f"/systems/{system_of(waypoint)}/waypoints/{waypoint}/jump-gate", priority)


def chart(ship: str, priority: Priority) -> Task:
    """Chart the place the ship is at. Pays once, and shows its traits to every player."""
    return _ship_task(ship, "chart", "POST", "chart", priority)


def scan_waypoints(ship: str, priority: Priority, not_before: float = 0.0) -> Task:
    return _ship_task(ship, "scan_waypoints", "POST", "scan/waypoints", priority, not_before=not_before)


def jump(ship: str, gate: str, priority: Priority, not_before: float = 0.0) -> Task:
    """Jump to a connected gate. Buys and uses one antimatter at the current gate's market."""
    return _ship_task(ship, "jump", "POST", "jump", priority, body={"waypointSymbol": gate}, not_before=not_before)


# -- contracts -------------------------------------------------------------


def get_contract(ship: str, contract_id: str, priority: Priority) -> Task:
    return Task(ship=ship, op="get_contract", method="GET", path=f"/my/contracts/{contract_id}", priority=priority)


def deliver_contract(ship: str, contract_id: str, symbol: str, units: int, priority: Priority) -> Task:
    return Task(
        ship=ship,
        op="deliver_contract",
        method="POST",
        path=f"/my/contracts/{contract_id}/deliver",
        body={"shipSymbol": ship, "tradeSymbol": symbol, "units": units},
        priority=priority,
    )


def fulfill_contract(ship: str, contract_id: str, priority: Priority) -> Task:
    return Task(
        ship=ship,
        op="fulfill_contract",
        method="POST",
        path=f"/my/contracts/{contract_id}/fulfill",
        priority=priority,
    )
