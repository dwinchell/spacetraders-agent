"""ShipOrders: one object per ship, shaped like a future Kubernetes custom resource.

These pydantic models are the single source of truth for the schema; the
CRD's openAPIV3Schema will be generated from them later.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic.alias_generators import to_camel

# Placeholder group: rename before creating the CRD (hard to change afterwards).
API_GROUP = "fleet.spacetraders-agent.local"
API_VERSION = f"{API_GROUP}/v1alpha1"
KIND = "ShipOrders"

_PERCENT = re.compile(r"^\d+(\.\d+)?%$")
_WAYPOINT = re.compile(r"^[^-\s]+-[^-\s]+-[^-\s]+$")
_DNS_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")


class Strict(BaseModel):
    """Rejects unknown fields, like a CRD structural schema would."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")


class SurveySpec(Strict):
    """Survey an asteroid and add the results to the shared survey store.

    Any ship whose ``mine`` orders name the same waypoint can mine with them.
    """

    waypoint: str | None = None  # defaults to mine.waypoint when both are set
    # Stop surveying while this many unexpired surveys exist for the waypoint,
    # so a survey-only ship does not spend requests on surveys nobody uses.
    max_active_surveys: int = Field(10, ge=1)


class ContractSpec(Strict):
    """Deliver gathered goods for an accepted contract before selling the rest."""

    contract_id: str = Field(min_length=1)
    fulfill_when_complete: bool = True


class GatherSpec(Strict):
    """What ``mine`` and ``siphon`` share: fill the hold at ``waypoint``, then unload it.

    Either the ship flies to ``sell_market`` itself, or it stays at ``waypoint``
    and transfers its cargo to ships whose ``haul`` orders load there.
    """

    waypoint: str = Field(min_length=1)
    sell_market: str | None = Field(default=None, min_length=1)
    transfer_to_hauler: bool = False
    keep: list[str] = []  # empty = keep everything
    jettison_others: bool = True
    # The hold counts as full at this share: time to fly to the market, or to
    # stop gathering until a hauler has room. Haulers are loaded at any level.
    unload_at_cargo_fraction: float = Field(0.9, gt=0.0, le=1.0)
    refuel_below_fraction: float = Field(0.5, ge=0.0, le=1.0)
    contract: ContractSpec | None = None

    @model_validator(mode="after")
    def _check_unloading(self) -> GatherSpec:
        if self.transfer_to_hauler:
            if self.sell_market is not None:
                raise ValueError("set sellMarket or transferToHauler, not both; the hauler's orders name the market")
            if self.contract is not None:
                raise ValueError("a ship with transferToHauler delivers nothing itself; put contract in the haul orders")
        elif self.sell_market is None:
            raise ValueError("set sellMarket, or transferToHauler: true to stay on station and load haulers")
        return self


class MineSpec(GatherSpec):
    """Mine an asteroid. Needs a mining laser mount."""

    # Mine with the best stored survey for the waypoint, whichever ship made it.
    use_surveys: bool = True
    # Only use a survey when at least this share of its deposits are wanted goods.
    min_survey_match: float = Field(0.5, ge=0.0, le=1.0)


class SiphonSpec(GatherSpec):
    """Siphon a gas giant. Needs a gas siphon mount and a gas processor module.

    ``sell_market`` is the refinery: any market that buys the gas. The game has
    no refinery waypoint type.
    """


class HaulSpec(Strict):
    """Carry what mining and siphoning ships gather. Needs a cargo hold.

    The ship waits at ``waypoint`` while ships whose ``mine`` or ``siphon``
    orders name the same waypoint and set ``transferToHauler`` fill its hold.
    Then it delivers what the contract needs and sells the rest.
    """

    waypoint: str = Field(min_length=1)  # the asteroid or gas giant to load at
    sell_market: str = Field(min_length=1)
    goods: list[str] = []  # what to take aboard; empty = everything offered
    unload_at_cargo_fraction: float = Field(0.9, gt=0.0, le=1.0)  # leave once the hold is this full
    # Leave with whatever is aboard after this long at the waypoint. Unset =
    # wait for the fraction above. An empty ship always waits.
    max_wait_minutes: float | None = Field(default=None, gt=0.0)
    refuel_below_fraction: float = Field(0.5, ge=0.0, le=1.0)
    contract: ContractSpec | None = None

    @model_validator(mode="after")
    def _check_places(self) -> HaulSpec:
        if self.sell_market == self.waypoint:
            raise ValueError("spec.haul.sellMarket must be a different place from spec.haul.waypoint")
        return self


def _check_margin(value: int | str | None) -> int | str | None:
    if isinstance(value, str) and not _PERCENT.match(value):
        raise ValueError('must be whole credits per unit, such as 25, or a percentage of the buy price, such as "15%"')
    if isinstance(value, int) and value < 0:
        raise ValueError("must not be negative")
    return value


# Credits per unit, or a percentage of the buy price (Kubernetes int-or-string style).
Margin = Annotated[int | str, AfterValidator(_check_margin)]


class PriceLimits(Strict):
    """Per-unit limits for one good. An unset field falls back to the ``trade`` one."""

    min_margin: Margin | None = None
    max_buy_price: int | None = Field(default=None, ge=1)
    min_sell_price: int | None = Field(default=None, ge=1)


class TradeSpec(Strict):
    """Buy low at one stop, sell high at the next, and loop. Needs a cargo hold."""

    # Markets in visiting order; after the last one the ship returns to the first.
    route: list[str] = Field(min_length=2)
    # Goods to buy; empty = whatever a stop exports and the next one imports.
    goods: list[str] = []
    # The most credits this ship may have tied up in the goods in its hold, at
    # what it paid for them. Selling them frees the credits again. Required, so
    # that no merchant can spend the whole balance by accident.
    max_spend: int = Field(ge=1)

    # A purchase must satisfy all three, judged by the next stop's known price.
    min_margin: Margin = 1  # expected sell price minus buy price, before fuel
    max_buy_price: int | None = Field(default=None, ge=1)
    min_sell_price: int | None = Field(default=None, ge=1)  # also checked again when selling
    good_limits: dict[str, PriceLimits] = {}

    # Older prices count as unknown, and the next stop is checked before buying.
    max_price_age_minutes: float = Field(30.0, gt=0.0)
    # Each sale of a good lowers its price, so carry at most this many of the
    # next stop's trade volumes of any one good.
    max_lots_per_good: int = Field(2, ge=1)
    # False = keep goods that would sell for less than they cost.
    sell_at_loss: bool = False
    refuel_below_fraction: float = Field(0.5, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _check_route(self) -> TradeSpec:
        if len(set(self.route)) != len(self.route):
            # The ship works out its place on the route from where it is.
            raise ValueError("spec.trade.route must not list a waypoint twice; it already loops back to the start")
        systems = {stop.rpartition("-")[0] for stop in self.route}
        if len(systems) > 1:
            raise ValueError(f"spec.trade.route must stay in one system, found {', '.join(sorted(systems))}")
        unknown = set(self.good_limits) - set(self.goods)
        if self.goods and unknown:
            raise ValueError(f"spec.trade.goodLimits names goods that are not in goods: {', '.join(sorted(unknown))}")
        return self

    def limits_for(self, symbol: str) -> PriceLimits:
        """The limits for one good, with the ``trade`` defaults filled in."""
        own = self.good_limits.get(symbol, PriceLimits())
        return PriceLimits(
            min_margin=self.min_margin if own.min_margin is None else own.min_margin,
            max_buy_price=self.max_buy_price if own.max_buy_price is None else own.max_buy_price,
            min_sell_price=self.min_sell_price if own.min_sell_price is None else own.min_sell_price,
        )

    def next_stop(self, waypoint: str) -> str:
        return self.route[(self.route.index(waypoint) + 1) % len(self.route)]


class ParkSpec(Strict):
    """Fly to a waypoint and stay there. Any ship can do this, including a probe."""

    waypoint: str
    # While parked at a market or shipyard, read its prices again this often.
    # 0 = only once, on arrival.
    check_prices_minutes: float = Field(5.0, ge=0.0)

    @field_validator("waypoint")
    @classmethod
    def _whole_symbol(cls, value: str) -> str:
        if not _WAYPOINT.match(value):
            raise ValueError("must be a full waypoint symbol, such as X1-AB12-A1")
        return value

    @field_validator("check_prices_minutes")
    @classmethod
    def _not_too_often(cls, value: float) -> float:
        if 0 < value < 1:
            raise ValueError("must be 0 (only on arrival) or at least 1, because every check uses up a request")
        return value


class CurrentSystemSpec(Strict):
    """Visit the places in the system the ship is in, and record what is there."""

    visit: list[Literal["UNCHARTED", "MARKETPLACE", "SHIPYARD", "JUMP_GATE"]] = Field(
        ["UNCHARTED", "MARKETPLACE", "SHIPYARD", "JUMP_GATE"], min_length=1
    )
    # Charting pays once and shows the place's traits to every player.
    chart: bool = True
    scan: bool = True  # only a ship with a sensor array can
    # Unset = see each market and shipyard once.
    revisit_prices_after_minutes: float | None = Field(default=None, gt=0.0)


class NewSystemsSpec(Strict):
    """Jump to systems that are not explored yet."""

    # The most one jump may cost. No default: a jump spends credits.
    max_jump_cost: int = Field(ge=1)
    max_hops: int = Field(3, ge=1)  # gates away from start_system
    start_system: str | None = Field(default=None, pattern=r"^[A-Z0-9]+-[A-Z0-9]+$")  # unset = our headquarters


class ExploreSpec(Strict):
    """Fill the shared map: explore the current system, jump to new ones, or both."""

    current_system: CurrentSystemSpec | None = None
    new_systems: NewSystemsSpec | None = None
    refuel_below_fraction: float = Field(0.5, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _check_parts(self) -> ExploreSpec:
        if self.current_system is None and self.new_systems is None:
            raise ValueError(
                "set spec.explore.currentSystem ({} takes the defaults), spec.explore.newSystems, or both"
            )
        return self


class BuyForContractSpec(ContractSpec):
    """Buy the goods an accepted contract asks for, deliver them, and complete it. Needs a cargo hold."""

    # Markets to buy at. Empty = any market in the contract's system that the
    # shared price cache knows to sell the goods.
    buy_at: list[str] = []
    # The most credits that may go into this contract's goods over its whole
    # life, counting every ship that buys for it. Required, so that no contract
    # can use up the whole balance by accident.
    max_spend: int = Field(ge=1)
    max_buy_price: int | None = Field(default=None, ge=1)  # per unit
    # What the contract must leave over: both its payments minus all its goods,
    # before fuel. Below zero accepts a loss of up to that much.
    min_profit: int = 0
    # After finding a price too high, go back for another look this much later.
    max_price_age_minutes: float = Field(30.0, gt=0.0)
    refuel_below_fraction: float = Field(0.5, ge=0.0, le=1.0)

    @field_validator("buy_at")
    @classmethod
    def _check_markets(cls, value: list[str]) -> list[str]:
        for waypoint in value:
            if not _WAYPOINT.match(waypoint):
                raise ValueError(f"{waypoint!r} is not a full waypoint symbol, such as X1-AB12-A1")
        if len(set(value)) != len(value):
            raise ValueError("must not list a market twice")
        systems = {waypoint.rpartition("-")[0] for waypoint in value}
        if len(systems) > 1:
            raise ValueError(f"must stay in one system, found {', '.join(sorted(systems))}")
        return value


class ShipOrdersSpec(Strict):
    """What one ship does: one of the fields below that say what, or both ``survey`` and ``mine``."""

    ship_symbol: str = Field(min_length=1)
    paused: bool = False
    priority_class: Literal["contracts", "revenue", "scouting"] = "revenue"
    flight_mode: Literal["CRUISE", "BURN", "DRIFT", "STEALTH"] = "CRUISE"
    survey: SurveySpec | None = None
    mine: MineSpec | None = None
    siphon: SiphonSpec | None = None
    haul: HaulSpec | None = None
    trade: TradeSpec | None = None
    park: ParkSpec | None = None
    explore: ExploreSpec | None = None
    contract: BuyForContractSpec | None = None

    @model_validator(mode="after")
    def _check_work(self) -> ShipOrdersSpec:
        if self.explore is not None:
            if self.roles != "explore":
                raise ValueError("spec.explore cannot be combined with other work; use a separate ship")
            return self
        if self.contract is not None:
            if self.roles != "contract":
                raise ValueError(
                    "spec.contract cannot be combined with other work; to deliver goods that the ship mines,"
                    " siphons or hauls, set contract inside spec.mine, spec.siphon or spec.haul instead"
                )
            return self
        if self.haul is not None:
            if self.roles != "haul":
                raise ValueError("spec.haul cannot be combined with other work; use a separate ship")
            return self
        if self.park is not None:
            if self.survey is not None or self.mine is not None or self.siphon is not None or self.trade is not None:
                raise ValueError("spec.park cannot be combined with other work: a parked ship stays where it is")
            return self
        if self.trade is not None:
            if self.survey is not None or self.mine is not None or self.siphon is not None:
                raise ValueError(
                    "spec.trade cannot be combined with spec.survey, spec.mine or spec.siphon; use a separate ship"
                )
            return self
        if self.siphon is not None:
            # Asteroids and gas giants are different places, and surveys only
            # apply to mining, so one ship does one or the other.
            if self.survey is not None or self.mine is not None:
                raise ValueError("spec.siphon cannot be combined with spec.survey or spec.mine; use a separate ship")
            return self
        if self.survey is None and self.mine is None:
            raise ValueError(
                "set spec.survey, spec.mine or both, or one of spec.siphon, spec.haul, spec.trade, spec.park,"
                " spec.explore and spec.contract"
            )
        if self.survey is not None:
            if self.mine is None:
                if not self.survey.waypoint:
                    raise ValueError("spec.survey.waypoint is required when spec.mine is not set")
            elif self.survey.waypoint is None:
                self.survey.waypoint = self.mine.waypoint
            elif self.survey.waypoint != self.mine.waypoint:
                raise ValueError("spec.survey.waypoint must match spec.mine.waypoint when both are set")
        return self

    @property
    def roles(self) -> str:
        """The work this ship does, such as ``mine``, ``survey+mine`` or ``explore``, for logs and status."""
        parts = (
            ("survey", self.survey),
            ("mine", self.mine),
            ("siphon", self.siphon),
            ("haul", self.haul),
            ("trade", self.trade),
            ("park", self.park),
            ("explore", self.explore),
            ("contract", self.contract),
        )
        return "+".join(name for name, part in parts if part is not None)

    @property
    def gather(self) -> MineSpec | SiphonSpec | None:
        """The part that fills the hold from an asteroid or gas giant, or None for a ship that does neither."""
        return self.mine or self.siphon

    @property
    def work_waypoint(self) -> str:
        if self.gather is not None:
            return self.gather.waypoint
        if self.haul is not None:
            return self.haul.waypoint
        if self.trade is not None:
            return self.trade.route[0]
        if self.park is not None:
            return self.park.waypoint
        if self.contract is not None:
            return self.contract.buy_at[0] if self.contract.buy_at else ""  # the contract itself says where to
        assert self.survey is not None and self.survey.waypoint
        return self.survey.waypoint


class Metadata(BaseModel):
    # Kubernetes adds uid, resourceVersion and more; accept and ignore them.
    model_config = ConfigDict(extra="ignore")

    name: str
    labels: dict[str, str] = {}
    annotations: dict[str, str] = {}

    @field_validator("name")
    @classmethod
    def _dns_label(cls, value: str) -> str:
        if not _DNS_LABEL.match(value) or len(value) > 63:
            raise ValueError("metadata.name must be a lowercase DNS label, e.g. the ship symbol lowercased")
        return value


class ShipOrders(Strict):
    api_version: str
    kind: Literal["ShipOrders"]
    metadata: Metadata
    spec: ShipOrdersSpec
    status: dict[str, Any] | None = None  # written by the controller only; ignored on input

    @field_validator("api_version")
    @classmethod
    def _known_version(cls, value: str) -> str:
        if value != API_VERSION:
            raise ValueError(f"apiVersion must be {API_VERSION!r}")
        return value

    def spec_hash(self) -> str:
        """Stands in for metadata.generation until orders live in Kubernetes."""
        payload = json.dumps(self.spec.model_dump(mode="json", by_alias=True), sort_keys=True)
        return hashlib.sha256(payload.encode()).hexdigest()[:12]
