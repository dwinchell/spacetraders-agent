"""Pydantic models for the parts of the API the bot reads.

Shapes follow the bundled OpenAPI spec v2.3.0 (https://spacetraders.io/SpaceTraders.json).
Unknown fields are ignored so new API fields never break parsing.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel


class ApiModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="ignore")


class RouteWaypoint(ApiModel):
    symbol: str


class NavRoute(ApiModel):
    destination: RouteWaypoint
    origin: RouteWaypoint
    departure_time: datetime
    arrival: datetime


class Nav(ApiModel):
    system_symbol: str
    waypoint_symbol: str
    route: NavRoute
    status: str  # IN_TRANSIT | IN_ORBIT | DOCKED
    flight_mode: str


class Fuel(ApiModel):
    current: int
    capacity: int


class CargoItem(ApiModel):
    symbol: str
    units: int


class Cargo(ApiModel):
    capacity: int
    units: int
    inventory: list[CargoItem] = []

    def units_of(self, symbol: str) -> int:
        return sum(item.units for item in self.inventory if item.symbol == symbol)


class Cooldown(ApiModel):
    ship_symbol: str
    total_seconds: int
    remaining_seconds: int
    expiration: datetime | None = None


class Mount(ApiModel):
    symbol: str


class Module(ApiModel):
    symbol: str


class Engine(ApiModel):
    speed: int = 0


class Ship(ApiModel):
    symbol: str
    nav: Nav
    cargo: Cargo
    fuel: Fuel
    engine: Engine | None = None
    cooldown: Cooldown | None = None
    mounts: list[Mount] = []
    modules: list[Module] = []


class MarketTradeGood(ApiModel):
    symbol: str
    type: str
    trade_volume: int
    supply: str
    purchase_price: int
    sell_price: int


class TradeGoodRef(ApiModel):
    symbol: str


class Market(ApiModel):
    """The goods lists are always visible; ``trade_goods`` only while a ship of ours is there."""

    symbol: str
    imports: list[TradeGoodRef] = []
    exports: list[TradeGoodRef] = []
    exchange: list[TradeGoodRef] = []
    trade_goods: list[MarketTradeGood] = []


class ShipTypeRef(ApiModel):
    type: str


class ShipyardShip(ApiModel):
    type: str
    supply: str
    purchase_price: int


class Shipyard(ApiModel):
    """``ship_types`` is always visible; ``ships`` with their prices only while a ship of ours is there."""

    symbol: str
    ship_types: list[ShipTypeRef] = []
    ships: list[ShipyardShip] = []


class WaypointTrait(ApiModel):
    symbol: str


class Waypoint(ApiModel):
    """A place in a system. The API hides the traits of an uncharted one behind ``UNCHARTED``."""

    symbol: str
    type: str
    x: int = 0
    y: int = 0
    orbits: str | None = None
    traits: list[WaypointTrait] = []
    chart: dict[str, Any] | None = None
    is_under_construction: bool | None = None  # None = the response does not say (scans)

    def has_trait(self, symbol: str) -> bool:
        return any(t.symbol == symbol for t in self.traits)


class Player(ApiModel):
    """Our SpaceTraders account (the API calls it an "agent"; this project keeps that word for the AI agent)."""

    symbol: str
    credits: int
    ship_count: int = 0


class ContractDeliverGood(ApiModel):
    trade_symbol: str
    destination_symbol: str
    units_required: int
    units_fulfilled: int

    @property
    def units_remaining(self) -> int:
        return max(0, self.units_required - self.units_fulfilled)


class ContractPayment(ApiModel):
    on_accepted: int = 0
    on_fulfilled: int = 0

    @property
    def total(self) -> int:
        return self.on_accepted + self.on_fulfilled


class ContractTerms(ApiModel):
    deadline: datetime
    payment: ContractPayment = ContractPayment()
    deliver: list[ContractDeliverGood] = []


class Contract(ApiModel):
    id: str
    faction_symbol: str
    type: str
    terms: ContractTerms
    accepted: bool
    fulfilled: bool
    deadline_to_accept: datetime | None = None

    def remaining_for(self, symbol: str) -> int:
        return sum(d.units_remaining for d in self.terms.deliver if d.trade_symbol == symbol)

    def destination_for(self, symbol: str) -> str | None:
        for d in self.terms.deliver:
            if d.trade_symbol == symbol and d.units_remaining > 0:
                return d.destination_symbol
        return None

    @property
    def progress(self) -> tuple[int, bool, bool]:
        """Only ever goes up, so it tells which of two copies is the newer one."""
        return sum(d.units_fulfilled for d in self.terms.deliver), self.fulfilled, self.accepted

    @property
    def deliveries_complete(self) -> bool:
        return all(d.units_remaining == 0 for d in self.terms.deliver)

    @property
    def wanted_goods(self) -> set[str]:
        return {d.trade_symbol for d in self.terms.deliver if d.units_remaining > 0}
