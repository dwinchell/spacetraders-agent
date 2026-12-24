"""Builders for ship facts, orders and contracts used across tests."""

from __future__ import annotations

from spacetraders_agent.api.models import Cargo, CargoItem, Contract, Fuel, Market
from spacetraders_agent.behaviors.miner import ShipFacts
from spacetraders_agent.orders.models import API_VERSION, MinerSpec, ShipOrders

FIELD = "X1-AB12-B7"
MARKET = "X1-AB12-B6"
DROP = "X1-AB12-H1"


def facts(
    waypoint=FIELD,
    status="IN_ORBIT",
    cargo=None,
    capacity=30,
    fuel=(400, 400),
    mounts=("MOUNT_MINING_LASER_I",),
    flight_mode="CRUISE",
    cooldown_ready_at=0.0,
):
    items = [CargoItem(symbol=s, units=u) for s, u in (cargo or {}).items()]
    return ShipFacts(
        symbol="AGENT-1",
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
    )


def spec(**overrides):
    base = {"extract_waypoint": FIELD, "sell_market": MARKET, "keep": ["IRON_ORE", "COPPER_ORE"]}
    base.update(overrides)
    return MinerSpec(**base)


def orders(**miner_overrides):
    miner = {"extractWaypoint": FIELD, "sellMarket": MARKET, "keep": ["IRON_ORE"]}
    miner.update(miner_overrides)
    return ShipOrders.model_validate(
        {
            "apiVersion": API_VERSION,
            "kind": "ShipOrders",
            "metadata": {"name": "agent-1"},
            "spec": {"shipSymbol": "AGENT-1", "miner": miner},
        }
    )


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
