"""Builders for ship facts, orders and contracts used across tests."""

from __future__ import annotations

from spacetraders_agent.api.models import Cargo, CargoItem, Contract, Fuel, Market
from spacetraders_agent.behaviors.miner import ShipFacts
from spacetraders_agent.orders.models import (
    API_VERSION,
    HaulSpec,
    MineSpec,
    ShipOrders,
    ShipOrdersSpec,
    SiphonSpec,
    SurveySpec,
    TradeSpec,
)

FIELD = "X1-AB12-B7"
MARKET = "X1-AB12-B6"
DROP = "X1-AB12-H1"
GAS_GIANT = "X1-AB12-C40"
REFINERY = "X1-AB12-F50"
STOP_A, STOP_B, STOP_C = "X1-AB12-A1", "X1-AB12-B2", "X1-AB12-C3"


def facts(
    waypoint=FIELD,
    status="IN_ORBIT",
    cargo=None,
    capacity=30,
    fuel=(400, 400),
    mounts=("MOUNT_MINING_LASER_I",),
    modules=(),
    flight_mode="CRUISE",
    cooldown_ready_at=0.0,
    speed=0,
):
    items = [CargoItem(symbol=s, units=u) for s, u in (cargo or {}).items()]
    return ShipFacts(
        symbol="SHIP-1",
        system="X1-AB12",
        waypoint=waypoint,
        nav_status=status,
        flight_mode=flight_mode,
        destination=waypoint,
        arrival_at=0.0,
        cargo=Cargo(capacity=capacity, units=sum(i.units for i in items), inventory=items),
        fuel=Fuel(current=fuel[0], capacity=fuel[1]),
        cooldown_ready_at=cooldown_ready_at,
        mounts=frozenset(mounts),
        modules=frozenset(modules),
        speed=speed,
    )


def spec(**overrides):
    base = {"waypoint": FIELD, "sell_market": MARKET, "keep": ["IRON_ORE", "COPPER_ORE"]}
    base.update(overrides)
    return MineSpec(**base)


def siphon_spec(**overrides):
    base = {"waypoint": GAS_GIANT, "sell_market": REFINERY, "keep": ["HYDROCARBON"]}
    base.update(overrides)
    return SiphonSpec(**base)


def haul_spec(**overrides):
    return HaulSpec(**{"waypoint": FIELD, "sell_market": MARKET, **overrides})


def trade_spec(**overrides):
    return TradeSpec(**{"route": [STOP_A, STOP_B], "max_spend": 1_000_000, **overrides})


def ship_spec(mine=None, survey=None, **overrides):
    """ShipOrdersSpec with the given mine and survey parts (mine defaults to spec())."""
    return ShipOrdersSpec(ship_symbol="SHIP-1", mine=mine, survey=survey, **overrides)


def survey_spec(**overrides):
    return SurveySpec(**overrides)


def orders(mine=True, survey=None, siphon=None, **mine_overrides):
    """ShipOrders for SHIP-1. ``mine=False`` leaves out the mine part."""
    body = {"shipSymbol": "SHIP-1"}
    if mine:
        part = {"waypoint": FIELD, "sellMarket": MARKET, "keep": ["IRON_ORE"]}
        part.update(mine_overrides)
        body["mine"] = part
    if survey is not None:
        body["survey"] = survey
    if siphon is not None:
        body["siphon"] = siphon
    return ShipOrders.model_validate(
        {"apiVersion": API_VERSION, "kind": "ShipOrders", "metadata": {"name": "ship-1"}, "spec": body}
    )


def trade_market(waypoint, **goods):
    """A market response. Each good is (type, buy price, sell price[, trade volume])."""
    rows = {symbol: (*good, 20)[:4] for symbol, good in goods.items()}

    def listed(kind):
        return [{"symbol": symbol} for symbol, row in rows.items() if row[0] == kind]

    return {
        "symbol": waypoint,
        "imports": listed("IMPORT"),
        "exports": listed("EXPORT"),
        "exchange": listed("EXCHANGE"),
        "tradeGoods": [
            {
                "symbol": symbol,
                "type": kind,
                "tradeVolume": volume,
                "supply": "MODERATE",
                "purchasePrice": buy,
                "sellPrice": sell,
            }
            for symbol, (kind, buy, sell, volume) in rows.items()
        ],
    }


def market(goods):
    return Market.model_validate(
        {
            "symbol": MARKET,
            "tradeGoods": [
                {
                    "symbol": s,
                    "type": "IMPORT",
                    "tradeVolume": vol,
                    "supply": "MODERATE",
                    "purchasePrice": 10,
                    "sellPrice": 8,
                }
                for s, vol in goods.items()
            ],
        }
    )


def contract(required=20, fulfilled=0, good="COPPER_ORE", destination=DROP, accepted=True, done=False):
    return Contract.model_validate(
        {
            "id": "c-1",
            "factionSymbol": "COSMIC",
            "type": "PROCUREMENT",
            "accepted": accepted,
            "fulfilled": done,
            "terms": {
                "deadline": "2030-01-01T00:00:00Z",
                "deliver": [
                    {
                        "tradeSymbol": good,
                        "destinationSymbol": destination,
                        "unitsRequired": required,
                        "unitsFulfilled": fulfilled,
                    }
                ],
            },
        }
    )
