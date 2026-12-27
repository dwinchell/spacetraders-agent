"""Fly Explorers through a small in-memory universe."""

import asyncio
import random

import pytest
from explore_game import FAR, HOME, NEXT, Game, gate, place

from spacetraders_agent.api.errors import ApiError, ErrorCode
from spacetraders_agent.behaviors.explorer import Explorer
from spacetraders_agent.fleet import Fleet
from spacetraders_agent.orders.models import API_VERSION, ShipOrders
from spacetraders_agent.prices import PriceCache
from spacetraders_agent.starmap import StarMap
from spacetraders_agent.state.store import Store
from spacetraders_agent.surveys import SurveyStore


@pytest.fixture(autouse=True)
def no_real_waiting(monkeypatch):
    sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda seconds: sleep(0))


def orders(ship="SHIP-1", **explore):
    return ShipOrders.model_validate(
        {
            "apiVersion": API_VERSION,
            "kind": "ShipOrders",
            "metadata": {"name": ship.lower()},
            "spec": {"shipSymbol": ship, "priorityClass": "scouting", "explore": explore or {"currentSystem": {}}},
        }
    )


def explorers(game, *all_orders):
    store = Store(":memory:")
    prices, starmap = PriceCache(store.connection), StarMap(store.connection)
    return [Explorer(o, game, store, prices, starmap, clock=game.clock, wall_clock=game.wall) for o in all_orders]


async def fly(game, *ships, until=None, limit=600):
    """Step the ship whose turn comes first, until ``until()`` or until all of them rest."""
    due = {ship: game.t for ship in ships}
    resting = set()
    for _ in range(limit):
        ship = min(ships, key=lambda s: due[s])
        game.t = max(game.t, due[ship])
        if ship.facts is None:
            await ship.resync()
        step = await ship.step_once()
        if until is not None and until():
            return
        resting = resting | {ship} if step.action == "idle" else resting - {ship}
        if until is None and len(resting) == len(ships):
            return
        due[ship] = step.not_before if step.action == "wait" else game.t + (600 if step.action == "idle" else 0.5)
    pytest.fail(f"gave up after {limit} steps; last calls {game.calls[-15:]}")


def home(links=(NEXT + "-G",), **gate_options):
    return [
        place(HOME + "-A", 0, 0, traits=("MARKETPLACE",), goods=("FUEL", "IRON")),
        place(HOME + "-B", 10, 0, traits=("SHIPYARD", "MARKETPLACE"), goods=("SHIP_PARTS",)),
        place(HOME + "-C", 20, 0, traits=("VOLCANIC",)),
        place(HOME + "-D", 30, 0, traits=("MARKETPLACE",), charted=False, goods=("GOLD",)),
        place(HOME + "-E", 0, 40, kind="ASTEROID", traits=("STRIPPED",), charted=False),
        gate(HOME + "-G", 0, -50, links=links, **gate_options),
    ]


def beyond():
    return [
        gate(NEXT + "-G", 0, 0, links=(HOME + "-G", FAR + "-G")),
        place(NEXT + "-A", 5, 5, traits=("MARKETPLACE",), charted=False, goods=("FUEL",)),
        gate(FAR + "-G", 0, 0, links=(NEXT + "-G",), charted=False),
        place(FAR + "-A", 9, 9, traits=("SHIPYARD",)),
    ]


async def test_explores_the_current_system_and_rests(caplog):
    caplog.set_level("INFO")
    game = Game(*home())
    game.add_ship("SHIP-1", HOME + "-A")
    [ship] = explorers(game, orders())
    await fly(game, ship)
    starmap, prices = ship.map, ship.prices
    # Everything is charted, and only places with something to see were visited.
    assert sorted(game.ops("chart")) == [HOME + "-D", HOME + "-E"]
    assert sorted(game.ops("navigate")) == [HOME + s for s in ("-B", "-D", "-E", "-G")]
    assert all(p.charted for p in starmap.systems[HOME].places.values())
    assert {v.waypoint for v in prices.views(game.wall()) if v.age is not None} == {
        HOME + s for s in ("-A", "-B", "-D", "-G")
    }
    assert ship.shipyards.view(HOME + "-B", game.wall()).prices["SHIP_PROBE"].price == 20_000
    assert starmap.links[HOME + "-G"] == (NEXT + "-G",)
    assert starmap.systems[HOME].explored_ts is not None
    assert "explored X1-AA1: 6 places, 4 markets, 1 shipyards, 0 still uncharted" in caplog.text
    assert "chart X1-AA1-D: MARKETPLACE; 1 uncharted left; credits 100500" in caplog.text
    assert ship.phase == "Idle" and not game.ops("jump")
    before = len(game.calls)
    game.t += 600
    await fly(game, ship)
    assert len(game.calls) == before  # nothing new, so not one more request


async def test_lists_systems_with_more_than_one_page():
    game = Game(*[place(f"{HOME}-A{n:02}", n, 0) for n in range(40)])
    game.add_ship("SHIP-1", HOME + "-A00")
    [ship] = explorers(game, orders())
    await fly(game, ship)
    assert len(ship.map.systems[HOME].places) == 40


async def test_two_explorers_visit_every_place_exactly_once():
    places = [
        place(f"{HOME}-P{n:02}", n * 7 % 50, n * 13 % 50, traits=("MARKETPLACE",), charted=n % 3 == 0)
        for n in range(24)
    ]
    game = Game(*places)
    game.add_ship("SHIP-1", HOME + "-P00")
    game.add_ship("SHIP-2", HOME + "-P01")
    ships = explorers(game, orders("SHIP-1"), orders("SHIP-2"))
    await fly(game, *ships)
    visited = game.ops("navigate") + [HOME + "-P00", HOME + "-P01"]
    assert sorted(visited) == sorted(game.places)
    assert all(len(game.ops("navigate", s)) > 5 for s in game.ships)
    assert len(game.ops("get_system")) == 1  # and only one of them listed the system


async def test_two_explorers_started_together_share_the_reading():
    game = Game(*[place(f"{HOME}-P{n:02}", n, 0, traits=("MARKETPLACE",)) for n in range(12)])
    for ship in ("SHIP-1", "SHIP-2"):
        game.add_ship(ship, HOME + "-P00")
    ships = explorers(game, orders("SHIP-1"), orders("SHIP-2"))
    for ship in ships:
        await ship.resync()

    async def steps(ship):
        for _ in range(30):
            game.t += 2
            if (await ship.step_once()).action == "navigate":
                return

    await asyncio.gather(*(steps(s) for s in ships))
    assert len(game.ops("get_system")) == 1
    assert len(set(game.ops("navigate"))) == 2


async def test_explores_onward_through_the_gates():
    game = Game(*home(), *beyond())
    game.add_ship("SHIP-1", HOME + "-A")
    [ship] = explorers(game, orders(currentSystem={}, newSystems={"maxJumpCost": 5000}))
    await fly(game, ship)
    assert game.ops("jump") == [NEXT + "-G", FAR + "-G"]
    assert ship.start_system == HOME
    assert not [p for s in ship.map.systems.values() for p in s.places.values() if not p.charted]
    assert [s for s, info in ship.map.systems.items() if info.explored_ts] == [HOME, NEXT, FAR]
    # The antimatter was bought where the ship left, and is priced there.
    assert "ANTIMATTER" in ship.prices.view(HOME + "-G", game.wall()).prices


async def test_new_systems_only_jumps_just_where_a_ship_is_needed():
    game = Game(*home(), *beyond())
    game.add_ship("SHIP-1", HOME + "-A")
    [ship] = explorers(game, orders(newSystems={"maxJumpCost": 5000}))
    await fly(game, ship)
    # Only the last gate is uncharted; the rest is public and was read from afar.
    assert game.ops("jump") == [NEXT + "-G", FAR + "-G"]
    assert game.ops("chart") == [FAR + "-G"]
    assert game.ops("navigate") == [HOME + "-G"]
    yard = ship.shipyards.view(FAR + "-A", game.wall())
    assert yard.types and not yard.prices


async def test_max_hops_is_counted_from_the_start_system():
    game = Game(*home(), *beyond())
    game.add_ship("SHIP-1", HOME + "-A")
    [ship] = explorers(game, orders(currentSystem={}, newSystems={"maxJumpCost": 5000, "maxHops": 1}))
    await fly(game, ship)
    assert game.ops("jump") == [NEXT + "-G"]
    assert FAR not in ship.map.systems


async def test_waits_while_a_jump_costs_too_much():
    game = Game(*home(), *beyond(), antimatter=9000)
    game.add_ship("SHIP-1", HOME + "-G")
    [ship] = explorers(game, orders(newSystems={"maxJumpCost": 5000}))
    await fly(game, ship)
    assert not game.ops("jump") and "9000 cr, over the limit of 5000" in ship._last_message
    game.antimatter = 4000
    await fly(game, ship)
    assert game.ops("jump") == [NEXT + "-G", FAR + "-G"]


async def test_waits_for_credits():
    game = Game(*home(), *beyond())
    game.credits = 10
    game.add_ship("SHIP-1", HOME + "-G")
    [ship] = explorers(game, orders(newSystems={"maxJumpCost": 5000}))
    await fly(game, ship)
    assert len(game.ops("jump")) == 1 and game.ships["SHIP-1"]["at"] == HOME + "-G"
    assert "cannot buy the antimatter" in ship._last_message


async def test_reads_the_neighbourhood_while_its_gate_is_unfinished_then_leaves():
    game = Game(*home(building=True), *beyond())
    game.add_ship("SHIP-1", HOME + "-A")
    [ship] = explorers(game, orders(currentSystem={}, newSystems={"maxJumpCost": 5000}))
    await fly(game, ship)
    assert not game.ops("jump") and "still under construction" in ship._last_message
    assert set(ship.map.systems) == {HOME, NEXT, FAR}
    game.places[HOME + "-G"]["building"] = False
    game.t += 3600
    await fly(game, ship)
    assert game.ops("jump") == [NEXT + "-G", FAR + "-G"]


async def test_unfinished_gate_at_the_other_end_is_skipped():
    game = Game(*home(links=(NEXT + "-G", FAR + "-G")), *beyond())
    game.add_ship("SHIP-1", HOME + "-G")
    [ship] = explorers(game, orders(currentSystem={}, newSystems={"maxJumpCost": 5000}))
    # The map says the next gate is finished, but the server says it is not.
    await fly(game, ship, until=lambda: NEXT in ship.map.systems)
    game.places[NEXT + "-G"]["building"] = True
    game.places[FAR + "-G"]["links"] = [HOME + "-G"]
    await fly(game, ship)
    assert game.ops("jump") == [NEXT + "-G", FAR + "-G"]
    assert game.ships["SHIP-1"]["at"].startswith(FAR)


async def test_two_explorers_take_different_systems():
    side = "X1-DD4"
    game = Game(
        *home(links=(NEXT + "-G", side + "-G")),
        gate(NEXT + "-G", links=(HOME + "-G",)),
        place(NEXT + "-A", 5, 5, charted=False),
        gate(side + "-G", links=(HOME + "-G",)),
        place(side + "-A", 5, 5, charted=False),
    )
    for ship in ("SHIP-1", "SHIP-2"):
        game.add_ship(ship, HOME + "-A")
    both = {"currentSystem": {}, "newSystems": {"maxJumpCost": 5000}}
    await fly(game, *explorers(game, orders("SHIP-1", **both), orders("SHIP-2", **both)))
    assert sorted(game.ops("jump")) == [NEXT + "-G", side + "-G"]
    assert len(game.ops("jump", "SHIP-1")) == 1


async def test_refuels_and_detours_so_it_never_strands():
    game = Game(
        place(HOME + "-A", 0, 0, traits=("MARKETPLACE",), goods=("FUEL",)),
        place(HOME + "-B", 60, 0, charted=False),
        place(HOME + "-C", 60, 80, charted=False),
        place(HOME + "-D", 900, 0, charted=False),
    )
    game.add_ship("SHIP-1", HOME + "-B", fuel=100, capacity=200)
    [ship] = explorers(game, orders())
    await fly(game, ship)
    assert all(p["charted"] for p in game.places.values())
    # It fills up before the place that no tank can reach, and drifts only there.
    assert game.ops("refuel") and game.ops("navigate")[-1] == HOME + "-D"
    assert len(game.ops("set_flight_mode")) == 1


@pytest.mark.parametrize("seed", range(25))
async def test_a_fleet_charts_any_universe_and_comes_to_rest(seed):
    """Random systems, tanks and fuel: nothing is left out and no ship flies in circles."""
    pick = random.Random(seed)
    systems = [f"X1-S{i}" for i in range(pick.randint(2, 5))]
    links = {s: set() for s in systems}
    for i, system in enumerate(systems[1:]):
        other = pick.choice(systems[: i + 1])
        links[system].add(f"{other}-G")
        links[other].add(f"{system}-G")

    def spot():
        return pick.randint(-150, 150), pick.randint(-150, 150)

    places = []
    for system in systems:
        places.append(gate(system + "-G", *spot(), links=sorted(links[system]), charted=pick.random() < 0.5))
        places.append(place(system + "-A", *spot(), traits=("MARKETPLACE",), goods=("FUEL",)))
        for n in range(pick.randint(1, 8)):
            traits = [t for t in ("MARKETPLACE", "SHIPYARD") if pick.random() < 0.4]
            places.append(place(f"{system}-P{n}", *spot(), traits=traits, charted=pick.random() < 0.4))
    game = Game(*places)
    everything = {"currentSystem": {}, "newSystems": {"maxJumpCost": 5000, "maxHops": 5, "startSystem": systems[0]}}
    names = [f"SHIP-{n}" for n in range(pick.randint(1, 3))]
    for name in names:
        capacity = pick.choice([0, 100, 400])
        game.add_ship(name, systems[0] + "-A", fuel=capacity // 2, capacity=capacity)
    ships = explorers(game, *[orders(name, **everything) for name in names])
    for _ in range(4):  # what a ship left because another was busy there is found on a later look
        await fly(game, *ships, limit=3000)
        game.t += 600
    assert [p["symbol"] for p in places if not p["charted"]] == []
    markets = ships[0].prices.summaries(game.wall())
    assert all(markets[p["symbol"]].age is not None for p in places if "MARKETPLACE" in p["traits"])


async def test_probe_needs_no_fuel():
    game = Game(*home())
    game.add_ship("SHIP-1", HOME + "-A", fuel=0, capacity=0)
    [ship] = explorers(game, orders())
    await fly(game, ship)
    assert all(p["charted"] for p in game.places.values())
    assert not game.ops("refuel") and not game.ops("set_flight_mode")


async def test_scan_finds_the_markets_among_uncharted_places():
    game = Game(*home())
    game.add_ship("SHIP-1", HOME + "-A", mounts=["MOUNT_SENSOR_ARRAY_I"])
    [ship] = explorers(game, orders(currentSystem={"visit": ["MARKETPLACE"], "chart": False}))
    await fly(game, ship)
    assert HOME + "-D" in game.ops("navigate")  # an uncharted market, seen by the scan
    assert HOME + "-E" not in game.ops("navigate")
    assert not game.ops("chart") and len(game.ops("scan_waypoints")) == 1


async def test_someone_else_charting_first_is_no_problem():
    game = Game(*home())
    game.add_ship("SHIP-1", HOME + "-A")
    [ship] = explorers(game, orders())
    await fly(game, ship, until=lambda: HOME in ship.map.systems)
    game.places[HOME + "-D"]["charted"] = True
    await fly(game, ship)
    assert "MARKETPLACE" in ship.map.place(HOME + "-D").traits
    assert ship.prices.view(HOME + "-D", game.wall()).age is not None


async def test_a_refused_read_does_not_stop_the_rest():
    game = Game(*home())
    game.failures = {
        "get_shipyard": [ApiError(404, 404, "no")] * 5,
        "get_jump_gate": [ApiError(400, ErrorCode.WAYPOINT_NO_ACCESS, "no")],
    }
    game.add_ship("SHIP-1", HOME + "-A")
    [ship] = explorers(game, orders())
    await fly(game, ship)
    assert ship.phase == "Idle"
    assert HOME + "-G" in ship.map.links  # refused from afar, answered on the spot


async def test_prices_are_checked_again_only_when_asked():
    game = Game(*home())
    game.add_ship("SHIP-1", HOME + "-A")
    [ship] = explorers(game, orders(currentSystem={"revisitPricesAfterMinutes": 60}))
    await fly(game, ship)
    flights = len(game.ops("navigate"))
    game.t += 2 * 3600
    await fly(game, ship)
    again = game.ops("navigate")[flights:]
    assert {HOME + "-A", HOME + "-B", HOME + "-D"} - {ship.facts.waypoint} <= set(again) | {HOME + "-G"}
    assert HOME + "-E" not in again
    assert all(m.age < 3600 for m in ship.prices.summaries(game.wall()).values())


async def test_picks_up_where_it_left_off_after_a_restart():
    game = Game(*home())
    game.add_ship("SHIP-1", HOME + "-A")
    [ship] = explorers(game, orders())
    await fly(game, ship, until=lambda: len(game.ops("navigate")) == 2)
    done = len(game.calls)
    again = Explorer(orders(), game, ship.store, clock=game.clock, wall_clock=game.wall)
    await fly(game, again)
    assert not [op for _, op, _ in game.calls[done:] if op in ("get_system", "list_waypoints")]
    assert len(game.ops("navigate")) == 4


async def test_stopping_an_explorer_frees_its_claim():
    game = Game(*home())
    game.add_ship("SHIP-1", HOME + "-A")
    [ship] = explorers(game, orders())
    running = asyncio.create_task(ship.run())
    while not game.ops("navigate"):
        await asyncio.sleep(0)
    assert ship.map.claimed_by_others("SHIP-2", "place")
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert not ship.map.claimed_by_others("SHIP-2", "place")


async def test_fleet_gives_explorers_one_shared_map():
    store = Store(":memory:")
    fleet = Fleet(None, Game(), store, SurveyStore(store.connection))
    first, second = fleet._behavior(orders("SHIP-1")), fleet._behavior(orders("SHIP-2"))
    assert isinstance(first, Explorer) and first.map is second.map
