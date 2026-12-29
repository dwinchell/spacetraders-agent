"""Miners, siphoners and haulers flying together against a simulated game."""

import asyncio
import random

import pytest
from fleet_game import FLIGHT, FleetGame, Refused, fly, play, ship_orders, until
from helpers import DROP, FIELD, GAS_GIANT, MARKET, REFINERY

from spacetraders_agent.api.errors import ErrorCode
from spacetraders_agent.state.store import Store

ORES = ["IRON_ORE", "COPPER_ORE"]


def ore_game(miners=1, capacity=40, miner_capacity=15, at=FIELD, deposits=ORES, **kwargs):
    game = FleetGame({FIELD: deposits}, {MARKET: {"IRON_ORE": 45, "COPPER_ORE": 50}, DROP: {"QUARTZ_SAND": 20}}, **kwargs)
    for n in range(1, miners + 1):
        game.add(f"MINER-{n}", "miner", FIELD, miner_capacity)
    game.add("HAULER-1", "hauler", at, capacity)
    return game


def miner(n=1, **mine):
    return ship_orders(f"MINER-{n}", mine={"waypoint": FIELD, "transferToHauler": True, "keep": ORES, **mine})


def hauler(n=1, **haul):
    return ship_orders(f"HAULER-{n}", haul={"waypoint": FIELD, "sellMarket": MARKET, **haul})


def trips(game, ship="HAULER-1"):
    """What the hauler carried each time it left the asteroid."""
    return [units for _, _, _, (to, units) in game.ops("navigate", ship) if to != FIELD]


@play
async def test_miner_stays_and_the_hauler_carries_sells_and_returns(caplog):
    caplog.set_level("INFO")
    game = ore_game()
    async with fly(game, miner(), hauler(refuelBelowFraction=1)) as session:
        await until(lambda: session.behaviors["HAULER-1"].cycles == 2)
    assert not game.ops("navigate", "MINER-1") and not game.ops("dock", "MINER-1")
    assert all(units >= 36 for units in trips(game))  # 90% of 40
    assert {good for _, _, _, (good, _) in game.ops("sell")} == set(ORES)
    assert game.credits > 100_000
    lines = [r.getMessage() for r in caplog.records]
    assert any("MINER-1 transfer " in x and " to HAULER-1, hold 0/15; HAULER-1 " in x and "(timeout 120s)" in x for x in lines)
    assert any(x.startswith("HAULER-1 loaded ") and "from MINER-1: " in x for x in lines)
    assert any("HAULER-1 cycle 2: sold" in x and "fuel 195 cr" in x for x in lines)
    # The second trip's sales are charged with the first trip's fuel.
    assert any("HAULER-1 sell" in x and "(fuel cost " in x for x in lines)


@play
async def test_siphoner_loads_a_hauler_bound_for_the_refinery():
    game = FleetGame({GAS_GIANT: ["HYDROCARBON", "LIQUID_NITROGEN"]}, {REFINERY: {"HYDROCARBON": 30}})
    game.add("SIPHONER-1", "siphoner", GAS_GIANT, 15)
    game.add("HAULER-1", "hauler", REFINERY, 40)
    siphoner = ship_orders(
        "SIPHONER-1", siphon={"waypoint": GAS_GIANT, "transferToHauler": True, "keep": ["HYDROCARBON"]}
    )
    orders = ship_orders("HAULER-1", haul={"waypoint": GAS_GIANT, "sellMarket": REFINERY})
    async with fly(game, siphoner, orders):
        await until(lambda: len(game.ops("sell")) >= 4)
    assert not game.ops("navigate", "SIPHONER-1")
    assert {good for _, _, _, (good, _) in game.ops("sell")} == {"HYDROCARBON"}
    assert {good for _, _, _, (good, _) in game.ops("jettison", "SIPHONER-1")} == {"LIQUID_NITROGEN"}


@play
async def test_several_miners_share_a_hauler_without_getting_in_each_others_way():
    game = ore_game(miners=5, capacity=80)
    async with fly(game, *(miner(n) for n in range(1, 6)), hauler()) as session:
        await until(lambda: session.behaviors["HAULER-1"].cycles == 3)
        assert session.behaviors["HAULER-1"].facts.cargo.units == game.ships["HAULER-1"]["cargo"].total()
    assert {ship for _, _, ship, _ in game.ops("transfer")} == {f"MINER-{n}" for n in range(1, 6)}
    assert not [entry for entry in game.log if entry[1].startswith("refused")]


@play
async def test_full_miner_rests_without_requests_and_loads_as_soon_as_a_hauler_comes():
    game = ore_game()
    game.ships.pop("HAULER-1")
    async with fly(game, miner()) as session:
        await until(lambda: game.ships["MINER-1"]["cargo"].total() >= 14)
        await asyncio.sleep(120)
        before = len(game.log)
        await asyncio.sleep(3600)
        assert len(game.log) == before  # an hour of waiting costs nothing
        assert session.fleet.store.get_status("MINER-1")["phase"] == "WaitingForHauler"
        game.add("HAULER-1", "hauler", MARKET, 40)
        await session.order(miner(), hauler())
        await until(lambda: game.ops("transfer"))
    arrived = game.ops("navigate", "HAULER-1")[0][0] + FLIGHT
    assert game.ops("transfer")[0][0] - arrived < 3


@play
async def test_a_hauler_arriving_during_a_cooldown_is_loaded_at_once():
    game = ore_game()
    async with fly(game, miner()) as session:
        await until(lambda: game.ops("extract"))
        await asyncio.sleep(5)
        came = game.now()
        await session.order(miner(), hauler())
        await until(lambda: game.ops("transfer"))
    assert game.ops("transfer")[0][0] - came < 3  # not after the 70 s cooldown


@play
async def test_transfer_is_cut_to_the_room_left_and_the_rest_waits_for_the_next_trip():
    game = ore_game(capacity=40)
    game.ships["HAULER-1"]["cargo"]["IRON_ORE"] = 30
    game.ships["MINER-1"]["cargo"]["IRON_ORE"] = 15
    async with fly(game, miner(), hauler()):
        await until(lambda: len(trips(game)) == 2)
    first = game.ops("transfer")[0][3]
    assert first == ("HAULER-1", "IRON_ORE", 10)
    assert trips(game)[0] == 40
    assert not game.ops("refused_transfer")


@play
async def test_hauler_waits_for_a_full_hold_unless_told_how_long():
    game = ore_game(capacity=200)
    async with fly(game, miner(), hauler()):
        await asyncio.sleep(1800)
        assert not game.ops("navigate")
    game = ore_game(capacity=200)
    async with fly(game, miner(), hauler(maxWaitMinutes=10)):
        began = game.now()
        await until(lambda: trips(game))
        assert 600 <= game.ops("navigate")[0][0] - began < 605
        assert 0 < trips(game)[0] < 180


@play
async def test_an_empty_hauler_keeps_waiting_past_its_limit():
    game = ore_game(miners=0)
    async with fly(game, hauler(maxWaitMinutes=5)):
        await asyncio.sleep(3600)
    assert not game.ops("navigate")


@play
async def test_contract_goods_are_delivered_first_and_the_rest_is_sold():
    game = ore_game(miners=2)
    game.add_contract("c-1", "COPPER_ORE", DROP, 30)
    async with fly(game, miner(1), miner(2), hauler(contract={"contractId": "c-1"})):
        await until(lambda: game.contracts["c-1"]["fulfilled"])
        await until(lambda: any(good == "COPPER_ORE" for _, _, _, (good, _) in game.ops("sell")))
    fulfilled = game.ops("fulfill_contract")[0][0]
    assert all(good != "COPPER_ORE" or at > fulfilled for at, _, _, (good, _) in game.ops("sell"))
    assert sum(units for _, _, _, units in game.ops("deliver_contract")) == 30


@pytest.mark.parametrize("by_others", [20, 30])
@play
async def test_another_ship_delivers_to_the_contract_while_the_hauler_is_on_its_way(by_others):
    game = ore_game(deposits=["COPPER_ORE"])
    game.add_contract("c-1", "COPPER_ORE", DROP, 30)
    async with fly(game, miner(), hauler(contract={"contractId": "c-1"})) as session:
        await until(lambda: trips(game))
        game.contracts["c-1"].update(done=by_others, fulfilled=by_others == 30)
        await until(lambda: session.behaviors["HAULER-1"].cycles == 2)
    assert game.contracts["c-1"]["fulfilled"]
    assert len(game.ops("refused_deliver_contract")) == 1  # then it reads the contract again
    assert sum(units for _, _, _, units in game.ops("deliver_contract")) == 30 - by_others
    assert not game.ops("jettison")


@play
async def test_leaves_early_once_it_has_all_the_contract_needs():
    game = ore_game(capacity=200, deposits=["COPPER_ORE"])
    game.add_contract("c-1", "COPPER_ORE", DROP, 20)
    async with fly(game, miner(), hauler(contract={"contractId": "c-1"})):
        await until(lambda: game.contracts["c-1"]["fulfilled"])
    assert 20 <= trips(game)[0] < 40


@play
async def test_goods_the_market_does_not_buy_are_dropped_there_and_hauling_goes_on():
    game = ore_game(deposits=["IRON_ORE", "QUARTZ_SAND"])
    async with fly(game, miner(keep=[]), hauler()) as session:
        await until(lambda: session.behaviors["HAULER-1"].cycles == 2)
    dropped = game.ops("jettison", "HAULER-1")
    assert {good for _, _, _, (good, _) in dropped} == {"QUARTZ_SAND"}
    assert not game.ops("jettison", "MINER-1")


@play
async def test_two_haulers_split_the_goods_between_two_markets():
    game = ore_game(miners=2, deposits=["IRON_ORE", "QUARTZ_SAND"])
    game.add("HAULER-2", "hauler", FIELD, 40)
    orders = [
        miner(1, keep=[]), miner(2, keep=[]),
        hauler(1, goods=["IRON_ORE"]), hauler(2, goods=["QUARTZ_SAND"], sellMarket=DROP),
    ]  # fmt: skip
    async with fly(game, *orders) as session:
        await until(lambda: all(session.behaviors[f"HAULER-{n}"].cycles >= 2 for n in (1, 2)))
    assert {(ship, good) for _, _, ship, (good, _) in game.ops("sell")} == {
        ("HAULER-1", "IRON_ORE"),
        ("HAULER-2", "QUARTZ_SAND"),
    }
    assert not game.ops("jettison")


@pytest.mark.parametrize("place", [FIELD, MARKET, DROP])
@play
async def test_restart_with_cargo_aboard(place):
    game = ore_game(at=place)
    game.ships["HAULER-1"]["cargo"]["IRON_ORE"] = 12
    async with fly(game, miner(), hauler()):
        await until(lambda: game.ops("sell"))
    if place == FIELD:
        assert trips(game)[0] >= 36  # tops up first
    else:
        assert not [e for e in game.ops("transfer") if e[0] < game.ops("sell")[0][0]]  # sells what it has first


@play
async def test_lost_answer_to_a_transfer_makes_both_ships_look_again():
    game = ore_game()
    game.lose["transfer"] = 1
    async with fly(game, miner(), hauler()) as session:
        await until(lambda: session.behaviors["HAULER-1"].cycles == 1)
    assert len(game.ops("get_ship", "MINER-1")) == len(game.ops("get_ship", "HAULER-1")) == 2
    assert not [entry for entry in game.log if entry[1].startswith("refused")]


@play
async def test_refused_transfers_are_spaced_out_and_mining_goes_on():
    game = ore_game()
    game.refuse["transfer"] = [Refused(ErrorCode.TRANSFER_LOCATION, "not in the same place") for _ in range(5)]
    async with fly(game, miner(), hauler()) as session:
        await until(lambda: session.behaviors["HAULER-1"].cycles == 1)
    refused = [at for at, *_ in game.ops("refused_transfer")]
    gaps = [b - a for a, b in zip(refused, refused[1:])]
    assert len(refused) == 5 and gaps == sorted(gaps) and gaps[-1] > 7


@play
async def test_locked_credits_delay_a_sale_by_a_second_not_a_minute():
    game = ore_game(at=MARKET)
    game.ships["HAULER-1"]["cargo"]["IRON_ORE"] = 12
    game.refuse["sell"] = [Refused(ErrorCode.RESOURCE_LOCKED, "locked")]
    async with fly(game, hauler()):
        await until(lambda: game.ops("sell"))
    assert game.ops("sell")[0][0] - game.ops("refused_sell")[0][0] < 3


@play
async def test_changing_the_haulers_orders_while_it_loads():
    game = ore_game()
    async with fly(game, miner(), hauler()) as session:
        await until(lambda: len(game.ops("transfer")) == 2)
        await session.order(miner(), hauler(maxWaitMinutes=1))
        await until(lambda: trips(game))
        await session.order(miner())  # the hauler's orders are gone: nobody tries to load it
        await asyncio.sleep(3600)
    assert not game.ops("refused_transfer")


@play
async def test_miner_that_also_surveys_does_so_while_its_hold_is_full():
    game = ore_game(miners=1)
    game.ships.pop("HAULER-1")
    game.do_survey = lambda s, body, parts: ({"cooldown": game.cooldown(s), "surveys": []}, None)
    game.ships["MINER-1"]["cargo"]["IRON_ORE"] = 15
    orders = miner()
    orders.spec.survey = type(orders).model_validate(
        ship_orders("X", survey={"waypoint": FIELD}).model_dump(by_alias=True)
    ).spec.survey
    async with fly(game, orders):
        await until(lambda: game.ops("survey"))


@pytest.mark.parametrize("seed", range(12))
@play
async def test_random_fleets_recover_from_lost_answers_and_restarts(seed):
    rng = random.Random(seed)
    game = ore_game(miners=rng.randint(1, 6), capacity=rng.choice([15, 40, 80]), seed=seed)
    game.add("HAULER-2", "hauler", MARKET, 40)
    game.add_contract("c-1", "COPPER_ORE", DROP, rng.randint(10, 90))
    orders = [miner(n) for n in range(1, len(game.ships) - 1)]
    orders += [hauler(1, contract={"contractId": "c-1"}), hauler(2, maxWaitMinutes=rng.choice([5, 30]))]
    store = Store(":memory:")
    for _ in range(4):
        async with fly(game, *orders, store=store):
            for _ in range(3):
                await asyncio.sleep(rng.uniform(1, 1500))
                game.lose = {rng.choice(["transfer", "sell", "navigate", "extract", "deliver_contract"]): 1}
    async with fly(game, *orders, store=store) as session:
        game.lose = {}
        calls, sold = len(game.log), len(game.ops("sell"))
        await until(lambda: len(game.ops("sell")) > sold + 5 and game.contracts["c-1"]["fulfilled"], hours=24)
        # With no more trouble every call succeeds, and each ship knows its hold.
        assert not [entry for entry in game.log[calls:] if entry[1].startswith("refused")]
        await until(lambda: not game.busy)
        for ship, behavior in session.behaviors.items():
            assert {i.symbol: i.units for i in behavior.facts.cargo.inventory if i.units} == +game.ships[ship]["cargo"]
    assert not game.ops("jettison")
    assert not [entry for entry in game.ops("navigate") if entry[2].startswith("MINER")]
