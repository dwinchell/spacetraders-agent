"""Contract orders: the schema, the decisions, and ships working on a contract in a simulated game."""

import random
from datetime import timedelta
from pathlib import Path

import pytest
from contract_game import CONTRACT, START, ContractGame, contract_orders, contractor, fly
from helpers import DROP, STOP_A, STOP_B, contract, facts, trade_market
from pydantic import ValidationError

from spacetraders_agent.api.errors import ApiError, ErrorCode, TransportError
from spacetraders_agent.api.models import Market
from spacetraders_agent.behaviors.contractor import ContractVisit, Contractor, Outlook, decide, seconds_needed
from spacetraders_agent.contracts import ContractBook, Load, Team
from spacetraders_agent.fleet import Fleet
from spacetraders_agent.main import main
from spacetraders_agent.orders.models import API_VERSION, BuyForContractSpec, ShipOrders
from spacetraders_agent.orders.source import FileOrdersSource
from spacetraders_agent.prices import PriceCache, view_of
from spacetraders_agent.state.store import Store
from spacetraders_agent.surveys import SurveyStore

FAR = {STOP_A: (0, 0), DROP: (0, 1200)}  # 1200 away at speed 30 in CRUISE: 1015 s per leg


# -- orders ----------------------------------------------------------------------


def test_defaults():
    spec = contract_orders().spec
    assert (spec.roles, spec.gather) == ("contract", None)
    assert spec.contract.fulfill_when_complete
    assert (spec.contract.min_profit, spec.contract.max_buy_price) == (0, None)
    assert contract_orders(buyAt=[]).spec.contract.buy_at == []


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"contractId": ""}, "contractId"),
        ({"maxSpend": 0}, "maxSpend"),
        ({"maxBuyPrice": 0}, "maxBuyPrice"),
        ({"buyAt": ["X1-AB12"]}, "full waypoint symbol"),
        ({"buyAt": [STOP_A, STOP_A]}, "twice"),
        ({"buyAt": [STOP_A, "X1-ZZ99-A1"]}, "one system"),
        ({"accept": True}, "accept"),
    ],
)
def test_bad_contract_orders_are_rejected(change, problem):
    with pytest.raises(ValidationError, match=problem):
        contract_orders(**change)


def test_spending_cap_is_required():
    raw = contract_orders().model_dump(by_alias=True, exclude_unset=True)
    del raw["spec"]["contract"]["maxSpend"]
    with pytest.raises(ValidationError, match="maxSpend"):
        ShipOrders.model_validate(raw)


@pytest.mark.parametrize(
    "other",
    [
        {"park": {"waypoint": STOP_A}},
        {"trade": {"route": [STOP_A, STOP_B], "maxSpend": 5}},
        {"mine": {"waypoint": STOP_A, "sellMarket": STOP_B}},
        {"survey": {"waypoint": STOP_A}},
    ],
)
def test_a_contract_ship_does_nothing_else(other):
    raw = contract_orders().model_dump(by_alias=True, exclude_unset=True)
    raw["spec"].update(other)
    with pytest.raises(ValidationError, match="cannot be combined with other work"):
        ShipOrders.model_validate(raw)


def test_example_file():
    result = FileOrdersSource(Path(__file__).resolve().parents[1] / "examples" / "orders").load()
    assert result.errors == {}
    assert result.orders["CALLSIGN-10"].spec.roles == "contract"


# -- decisions -------------------------------------------------------------------


def paying(total, **kwargs):
    c = contract(good="IRON", **kwargs)
    c.terms.payment.on_fulfilled = total
    return c


def market_view(waypoint=STOP_A, **goods):
    return view_of(Market.model_validate(trade_market(waypoint, **goods)))


def choose(ship, c, views=None, team=None, visit=None, credits=None, places=FAR, wall=START, **spec):
    spec = BuyForContractSpec(**{"contract_id": "c-1", "buy_at": [STOP_A], "max_spend": 10_000, **spec})
    views = views if views is not None else {STOP_A: market_view(IRON=("EXPORT", 40, 38))}
    return decide(ship, spec, c, team or Team(), views, visit or ContractVisit(), credits, places, "CRUISE", 0.0, wall)


def at_market(**goods):
    market = Market.model_validate(trade_market(STOP_A, **(goods or {"IRON": ("EXPORT", 40, 38)})))
    return ContractVisit(market=market, read_at=0.0)


def test_buys_at_the_market_up_to_the_trade_volume():
    step = choose(facts(STOP_A, "DOCKED", capacity=40), paying(9_000, required=80), visit=at_market())
    assert (step.action, step.args) == ("buy", {"symbol": "IRON", "units": 20, "price": 40})


def test_buys_no_more_than_the_contract_still_needs():
    c = paying(9_000, required=80, fulfilled=75)
    assert choose(facts(STOP_A, "DOCKED"), c, visit=at_market()).args["units"] == 5
    assert choose(facts(STOP_A, "DOCKED", cargo={"IRON": 3}), c, visit=at_market()).args["units"] == 2


def test_leaves_what_other_ships_are_fetching():
    c, ship = paying(9_000, required=80), facts(STOP_A, "DOCKED")
    team = Team(ships=2, others_planned={"IRON": 70})
    assert choose(ship, c, team=team, visit=at_market()).args["units"] == 10
    step = choose(ship, c, team=Team(ships=2, others_planned={"IRON": 80}), visit=at_market())
    assert step.action == "idle"
    assert "other ships are bringing everything" in step.reason


def test_does_not_start_when_the_whole_contract_would_break_the_cap():
    step = choose(facts(STOP_A, "DOCKED"), paying(9_000, required=80), visit=at_market(), max_spend=3_359)
    assert step.action == "idle"
    assert "all goods would cost 3360 (0 spent, the rest with 5% to spare), over maxSpend 3359" in step.reason
    assert choose(facts(STOP_A, "DOCKED"), paying(9_000, required=80), visit=at_market(), max_spend=3_360).action == "buy"


def test_goods_that_cost_more_than_the_contract_pays_are_not_bought():
    ship = facts(STOP_A, "DOCKED")
    step = choose(ship, paying(3_000, required=80), visit=at_market())
    assert step.action == "idle"
    assert "the contract pays 3000, a profit of -360; minProfit is 0" in step.reason
    assert choose(ship, paying(3_000, required=80), visit=at_market(), min_profit=-360).action == "buy"
    assert choose(ship, paying(4_000, required=80), visit=at_market(), min_profit=641).action == "idle"


def test_what_was_spent_already_counts():
    ship, c = facts(STOP_A, "DOCKED"), paying(9_000, required=80, fulfilled=40)
    assert choose(ship, c, team=Team(goods_cost=1_600), visit=at_market(), max_spend=3_280).action == "buy"
    assert choose(ship, c, team=Team(goods_cost=1_601), visit=at_market(), max_spend=3_280).action == "idle"


def test_goods_aboard_are_paid_for():
    step = choose(
        facts(STOP_A, "DOCKED", cargo={"IRON": 20}, capacity=40),
        paying(9_000, required=80),
        team=Team(goods_cost=800, others_aboard={"IRON": 40}, others_planned={"IRON": 40}),
        visit=at_market(),
        max_spend=1_640,
    )
    assert (step.action, step.args["units"]) == ("buy", 20)


def test_price_limit():
    step = choose(facts(STOP_A, "DOCKED"), paying(9_000), visit=at_market(), max_buy_price=39)
    assert step.action == "idle"
    assert "IRON costs 40, over maxBuyPrice 39" in step.reason


def test_goes_to_the_cheapest_known_market():
    views = {
        STOP_A: market_view(STOP_A, IRON=("EXPORT", 40, 38)),
        STOP_B: market_view(STOP_B, IRON=("EXCHANGE", 35, 33)),
    }
    places = {**FAR, STOP_B: (60, 0)}
    step = choose(facts(DROP), paying(9_000), views=views, places=places, buy_at=[STOP_A, STOP_B])
    assert (step.action, step.args) == ("navigate", {"waypoint": STOP_B})


def test_passes_a_market_when_another_was_much_cheaper():
    def action(other_price, **ship):
        views = {
            STOP_A: market_view(STOP_A, IRON=("EXPORT", 40, 38)),
            STOP_B: market_view(STOP_B, IRON=("EXCHANGE", other_price, 20)),
        }
        ship = facts(STOP_A, "DOCKED", **ship)
        places = {**FAR, STOP_B: (60, 0)}
        return choose(ship, paying(9_000), views=views, places=places, visit=at_market(), buy_at=[STOP_A, STOP_B]).action

    assert action(35) == "orbit"
    assert action(37) == "buy"
    assert action(35, cargo={"IRON": 5}) == "buy"  # already loading here


def test_asks_for_unknown_prices_before_flying_there():
    ship, c = facts(DROP), paying(9_000)
    step = choose(ship, c, views={STOP_A: None})
    assert (step.action, step.args) == ("check_market", {"waypoint": STOP_A})
    step = choose(ship, c, views={STOP_A: None}, visit=ContractVisit(asked={STOP_A}))
    assert (step.action, step.args) == ("navigate", {"waypoint": STOP_A})


def test_no_market_sells_it():
    ship, c = facts(DROP), paying(9_000)
    assert "set buyAt, or let a ship look at more markets" in choose(ship, c, views={}, buy_at=[]).reason
    listed = {STOP_A: market_view(GOLD=("EXPORT", 40, 38))}
    assert "none of buyAt lists it" in choose(ship, c, views=listed).reason


@pytest.mark.parametrize(
    ("c", "wall", "words"),
    [
        (paying(9_000, accepted=False), START, "is not accepted yet: IRON 20"),
        (paying(9_000, done=True, fulfilled=20), START, "is complete; give this ship new orders"),
        (paying(9_000), START + timedelta(days=9999), "missed its deadline"),
        (None, START, "does not show contract c-1"),
    ],
)
def test_rests_when_the_contract_is_not_open(c, wall, words):
    step = choose(facts(STOP_A, "DOCKED"), c, visit=at_market(), wall=wall)
    assert step.action == "idle"
    assert words in step.reason


def test_only_procurement_contracts():
    c = paying(9_000)
    c.type = "SHUTTLE"
    assert "type SHUTTLE" in choose(facts(STOP_A), c).reason


def test_leaves_completing_to_the_player_when_asked():
    c = paying(9_000, fulfilled=20)
    assert choose(facts(DROP), c).action == "fulfill"
    assert "complete it yourself" in choose(facts(DROP), c, fulfill_when_complete=False).reason


def test_other_system_halts():
    step = choose(facts(STOP_A), paying(9_000, destination="X1-ZZ99-A1"))
    assert step.action == "halt"
    assert "cannot jump" in step.reason


def test_a_hold_full_of_other_goods_is_reported():
    step = choose(facts(STOP_A, cargo={"GOLD": 30}), paying(9_000), visit=at_market())
    assert "GOLD 30" in step.reason


def deadline_in(seconds, **kwargs):
    c = paying(9_000, **kwargs)
    c.terms.deadline = START + timedelta(seconds=seconds)
    return c


def test_does_not_buy_when_the_deadline_is_too_close():
    ship = facts(STOP_A, "DOCKED", capacity=40, speed=30)
    # One leg takes 1015 s; 80 units in a hold of 40 need three legs. Starting takes half as much again.
    def action(seconds, required=80, **team):
        return choose(ship, deadline_in(seconds, required=required), visit=at_market(), team=Team(**team)).action

    assert (action(4_560), action(4_570)) == ("idle", "buy")
    assert (action(1_520, ships=2), action(1_530, ships=2)) == ("idle", "buy")
    # With credits already in it, go on for as long as it can still work.
    assert (action(3_040, goods_cost=800), action(3_050, goods_cost=800)) == ("idle", "buy")


def test_starts_only_with_the_credits_to_finish():
    ship, c = facts(STOP_A, "DOCKED"), paying(9_000, required=80)
    step = choose(ship, c, visit=at_market(), credits=3_359)
    assert step.action == "idle"
    assert "we have 3359 credits; starting once they cover it" in step.reason
    assert choose(ship, c, visit=at_market(), credits=3_360).action == "buy"
    # Once started, buy what the balance allows.
    assert choose(ship, c, visit=at_market(), credits=90, team=Team(goods_cost=100)).args["units"] == 2


def test_keeps_goods_that_would_arrive_too_late():
    ship = facts(STOP_A, "DOCKED", capacity=40, speed=30, cargo={"IRON": 40})
    step = choose(ship, deadline_in(1_000, required=40), visit=at_market())
    assert step.action == "idle"
    assert "keeping IRON 40 in the hold" in step.reason


def test_time_needed_from_each_place():
    def needed(ship, required, ships=1, aboard=0):
        spec = BuyForContractSpec(contract_id="c-1", max_spend=1)
        team = Team(ships=ships, others_aboard={"IRON": aboard}, others_planned={"IRON": aboard})
        outlook = Outlook.of(ship, paying(1, required=required), spec, team, {STOP_A: None})
        return seconds_needed(ship, outlook, STOP_A, DROP, FAR, "CRUISE") / 1015

    empty = {"capacity": 40, "speed": 30}
    assert needed(facts(DROP, **empty), 40) == 2
    assert needed(facts(DROP, **empty), 41) == 4
    assert needed(facts(STOP_A, **empty), 41) == 3
    assert needed(facts(STOP_A, cargo={"IRON": 40}, **empty), 80) == 3
    assert needed(facts(DROP, cargo={"IRON": 40}, **empty), 80) == 2
    assert needed(facts(STOP_A, **empty), 80, ships=2) == 1
    assert needed(facts(STOP_A, **empty), 80, ships=2, aboard=40) == 1
    assert needed(facts(STOP_A, capacity=40), 80) == 0  # speed unknown: no estimate


# -- in the simulated game ---------------------------------------------------------


async def test_buys_delivers_over_several_trips_and_completes(caplog):
    caplog.set_level("INFO")
    game, store = ContractGame(wants={"IRON": (100, DROP)}), Store(":memory:")
    assert await fly(game, contractor(game, store), lambda: game.fulfilled)
    assert sum(units for *_, units, _ in game.trades) == 100
    assert game.units() == 0
    text = caplog.text
    assert "SHIP-1 buy IRON 20 @ 40 = 800 cr for contract c-1; spent 800 of 1000000, credits" in text
    assert "SHIP-1 deliver IRON 40 for contract c-1: 40/100 (timeout 120s)" in text
    fuel = game.ops.count(("SHIP-1", "refuel")) * 150
    assert f"paid 1000 + 9000 cr, goods {game.spent} cr, fuel {fuel} cr, profit {10_000 - game.spent - fuel} cr" in text
    assert store.events(kind="fulfill")[0]["data"]["profit"] == 10_000 - game.spent - fuel


async def test_rests_after_completing_and_buys_nothing_more():
    game, store = ContractGame(), Store(":memory:")
    ship = contractor(game, store)
    await fly(game, ship, lambda: game.fulfilled)
    trades = len(game.trades)
    await fly(game, ship, lambda: False, hours=1)
    assert len(game.trades) == trades
    assert "is complete; give this ship new orders" in store.get_status("SHIP-1")["message"]


async def test_waits_for_the_player_to_accept():
    game, store = ContractGame(accepted=False), Store(":memory:")
    ship = contractor(game, store)
    await fly(game, ship, lambda: False, hours=0.5)
    assert game.trades == []
    assert not any(op == "accept_contract" for _, op in game.ops)
    message = store.get_status("SHIP-1")["message"]
    assert f"IRON 80 to {DROP}, pays 1000 now and 9000 at the end. Accept it yourself by Dec 27 14:00 UTC" in message
    game.accept()
    assert await fly(game, ship, lambda: game.fulfilled)


async def test_a_deadline_that_cannot_be_met_costs_nothing():
    game, store = ContractGame(hours=0.05), Store(":memory:")
    await fly(game, contractor(game, store), lambda: False, hours=1)
    assert game.trades == []


async def test_waits_out_a_price_spike():
    game = ContractGame(payment=(0, 4_000))
    game.markets[STOP_A]["IRON"][1] = 90
    assert await fly(game, contractor(game), lambda: game.fulfilled)
    assert game.spent <= 4_000


async def test_goods_that_cost_too_much_all_along():
    game, store = ContractGame(payment=(500, 1_000)), Store(":memory:")
    await fly(game, contractor(game, store), lambda: False, hours=12)
    assert game.trades == []
    assert "minProfit is 0" in store.get_status("SHIP-1")["message"]


async def test_market_that_sells_little_at_a_time():
    game = ContractGame(markets={STOP_A: {"IRON": ("EXPORT", 40, 38, 5)}})
    assert await fly(game, contractor(game), lambda: game.fulfilled)
    assert max(units for *_, units, _ in game.trades) == 5


async def test_uses_every_known_market_when_buy_at_is_empty():
    markets = {STOP_A: {"IRON": ("EXPORT", 40, 38)}, STOP_B: {"IRON": ("EXPORT", 30, 28)}}
    game, store = ContractGame(markets=markets), Store(":memory:")
    cache = PriceCache(store.connection)
    for waypoint in markets:
        cache.record(Market.model_validate(trade_market(waypoint, **markets[waypoint])), START, "SHIP-9")
    assert await fly(game, contractor(game, store, buyAt=[]), lambda: game.fulfilled)
    assert game.trades[0][1] == STOP_B


async def test_two_goods_from_two_markets():
    game = ContractGame(
        markets={STOP_A: {"IRON": ("EXPORT", 40, 38)}, STOP_B: {"GOLD": ("EXPORT", 70, 60)}},
        wants={"IRON": (50, DROP), "GOLD": (30, STOP_A)},
    )
    assert await fly(game, contractor(game, buyAt=[STOP_A, STOP_B]), lambda: game.fulfilled)
    assert game.units("IRON") == game.units("GOLD") == 0


async def test_buy_at_that_is_no_market(caplog):
    game, store = ContractGame(), Store(":memory:")
    ship = contractor(game, store, buyAt=[STOP_B])
    await fly(game, ship, lambda: False, hours=0.5)
    assert "buyAt names X1-AB12-B2, but it is not a market" in caplog.text
    assert "none of buyAt lists it" in store.get_status("SHIP-1")["message"]


@pytest.mark.parametrize("ships", [2, 3])
async def test_ships_share_one_contract_without_buying_twice(ships):
    game, store = ContractGame(wants={"IRON": (130, DROP)}), Store(":memory:")
    team = [contractor(game, store, f"SHIP-{i}") for i in range(1, ships + 1)]
    assert await fly(game, team, lambda: game.fulfilled)
    assert sum(units for *_, units, _ in game.trades) == 130
    assert len({ship for ship, *_ in game.trades}) == ships
    assert len(store.events(kind="fulfill")) == 1


async def test_ships_share_one_spending_cap():
    game, store = ContractGame(wants={"IRON": (400, DROP)}, payment=(0, 100_000)), Store(":memory:")
    team = [contractor(game, store, f"SHIP-{i}", maxSpend=17_000) for i in (1, 2)]
    assert await fly(game, team, lambda: game.fulfilled)
    assert game.spent <= 17_000


async def test_a_ship_taken_off_the_contract_frees_its_share():
    game, store = ContractGame(wants={"IRON": (80, DROP)}), Store(":memory:")
    first, second = contractor(game, store, "SHIP-1"), contractor(game, store, "SHIP-2")
    await fly(game, first, lambda: game.units() == 40)
    fleet = Fleet(None, game, store, SurveyStore(store.connection), contractor_factory=lambda *a: Resting())
    await fleet.reconcile({"SHIP-2": second.orders})
    await fleet.stop_all()
    assert await fly(game, second, lambda: game.fulfilled)
    assert sum(units for ship, *_, units, _ in game.trades if ship == "SHIP-2") == 80


class Resting:
    async def run(self):
        pass


async def test_restart_with_goods_aboard():
    game, store = ContractGame(), Store(":memory:")
    await fly(game, contractor(game, store), lambda: game.units() == 40)
    spent = game.spent
    ship = contractor(game, store, maxSpend=4_000)
    await fly(game, ship, lambda: game.contract["terms"]["deliver"][0]["unitsFulfilled"] == 40)
    assert game.spent == spent  # delivered what it had, and still knows what that cost
    assert ContractBook(store.connection).team(CONTRACT, "SHIP-1").goods_cost == spent
    assert await fly(game, ship, lambda: game.fulfilled)
    assert game.spent <= 4_000


@pytest.mark.parametrize("op", ["buy", "deliver_contract", "fulfill_contract"])
async def test_answers_that_never_arrive(op):
    game, store = ContractGame(), Store(":memory:")
    game.failures[op] = [(True, TransportError("dropped"))]
    ship = contractor(game, store)
    assert await fly(game, ship, lambda: game.fulfilled and "complete" in store.get_status("SHIP-1")["message"])
    assert sum(units for *_, units, _ in game.trades) == 80
    assert ContractBook(store.connection).team(CONTRACT, "").goods_cost == game.spent


async def test_locked_and_refused_requests_are_tried_again():
    game = ContractGame()
    locked = ApiError(409, ErrorCode.RESOURCE_LOCKED, "locked")
    game.failures = {op: [(False, locked)] for op in ("buy", "deliver_contract", "fulfill_contract")}
    ship = contractor(game)
    assert await fly(game, ship, lambda: game.fulfilled)
    assert game.ops.count(("SHIP-1", "get_ship")) == 1


async def test_delivers_goods_it_already_had():
    game = ContractGame(wants={"IRON": (30, DROP)})
    game.add_ship("SHIP-1", STOP_B, cargo={"IRON": 35})
    assert await fly(game, contractor(game), lambda: game.fulfilled)
    assert game.trades == []
    assert game.units() == 5


async def test_goods_somebody_else_delivers_are_not_bought():
    game = ContractGame()
    ship = contractor(game)
    await fly(game, ship, lambda: game.units() == 40)
    game.contract["terms"]["deliver"][0]["unitsFulfilled"] = 40  # a miner's load
    assert await fly(game, ship, lambda: game.fulfilled)
    assert sum(units for *_, units, _ in game.trades) == 40


async def test_waits_until_other_ships_have_earned_enough():
    game, store = ContractGame(credits=2_000), Store(":memory:")
    ship = contractor(game, store)
    await fly(game, ship, lambda: False, hours=1)
    assert game.trades == []
    assert "starting once they cover it" in store.get_status("SHIP-1")["message"]
    game.credits += 3_000
    assert await fly(game, ship, lambda: game.fulfilled)


async def test_a_resting_ship_does_not_fill_the_log(caplog):
    game = ContractGame(payment=(0, 100))
    ship = contractor(game)
    await fly(game, ship, lambda: ship.phase == "Idle")
    caplog.set_level("INFO")
    caplog.clear()
    await fly(game, ship, lambda: False, hours=1)
    assert len(caplog.records) <= 65  # the market reading once a minute, and nothing else


@pytest.mark.parametrize("seed", range(12))
async def test_random_contracts_never_break_a_promise(seed):
    """Whatever the market, the ships and the network do: no overbuying, and never over the limits."""
    rng = random.Random(seed)
    wanted, price = rng.randint(1, 300), rng.randint(5, 200)
    markets = {
        stop: {
            "IRON": ("EXPORT", round(price * rng.uniform(0.7, 1.4)), 1, rng.choice([5, 10, 20, 60])),
            "FUEL": ("EXCHANGE", 50, 45),
        }
        for stop in rng.sample([STOP_A, STOP_B], rng.randint(1, 2))
    }
    pay = round(wanted * price * rng.uniform(0.6, 2.0))
    hours = rng.choice([0.1, 0.5, 2, 24])
    game = ContractGame(markets, {"IRON": (wanted, DROP)}, (pay // 5, pay - pay // 5), hours, rng.choice([5_000, 10**6]))
    dropped = TransportError("dropped")
    for op in ("buy", "deliver_contract", "navigate", "get_contract"):
        game.failures[op] = [(rng.random() < 0.5, dropped) if rng.random() < 0.15 else (False, None) for _ in range(60)]
    store, cap = Store(":memory:"), round(wanted * price * rng.uniform(0.6, 2.0))
    limits = {"buyAt": sorted(markets), "maxSpend": cap, "minProfit": rng.choice([0, 0, -200])}
    names = [f"SHIP-{i}" for i in range(1, rng.randint(1, 3) + 1)]
    for name in names:
        game.add_ship(name, rng.choice([STOP_A, STOP_B, DROP]), rng.choice([15, 40, 80]))
    for _ in range(rng.randint(1, 4)):  # restart all ships now and then
        team = [contractor(game, store, name, **limits) for name in names]
        await fly(game, team, lambda: game.fulfilled, hours=rng.uniform(0.2, 3))
    bought = sum(units for *_, units, _ in game.trades)
    assert bought <= wanted
    assert game.spent <= cap
    assert game.spent <= pay - limits["minProfit"]
    # A purchase whose answer was lost is on the books at the price we last read.
    assert ContractBook(store.connection).team(CONTRACT, "").goods_cost == pytest.approx(game.spent, rel=0.05)
    if game.fulfilled:
        assert (bought, game.units()) == (wanted, 0)


# -- shared records --------------------------------------------------------------


def test_an_older_copy_of_the_contract_does_not_win():
    book = ContractBook(Store(":memory:").connection)
    older, newer = (contract(fulfilled=n).model_dump(mode="json", by_alias=True) for n in (5, 15))
    book.save(newer)
    assert book.save(older).terms.deliver[0].units_fulfilled == 15
    assert book.get("c-1").terms.deliver[0].units_fulfilled == 15


def test_book_keeps_costs_when_a_ship_leaves():
    book = ContractBook(Store(":memory:").connection)
    for ship in ("SHIP-1", "SHIP-2"):
        book.join("c-1", ship)
        book.add_cost("c-1", ship, goods=100, fuel=10)
        book.set_loads("c-1", ship, {"IRON": Load(5, 20)})
    team = book.team("c-1", "SHIP-1")
    assert (team.goods_cost, team.fuel_cost, team.ships) == (200, 20, 2)
    assert (team.others_aboard["IRON"], team.others_planned["IRON"]) == (5, 20)
    book.keep_only({"SHIP-1": "c-1", "SHIP-2": "c-2"})
    team = book.team("c-1", "SHIP-1")
    assert (team.goods_cost, team.ships, dict(team.others_planned)) == (200, 1, {})
    assert book.loads("c-1", "SHIP-1") == {"IRON": Load(5, 20)}
    book.clear()
    assert book.all() == [] and book.team("c-1", "").goods_cost == 0


async def test_contracts_command(tmp_path, capsys):
    game, store = ContractGame(), Store(tmp_path / "state.db")
    await fly(game, contractor(game, store), lambda: game.units() == 40)
    store.close()
    assert main(["contracts", "--db", str(tmp_path / "state.db")]) == 0
    out = capsys.readouterr().out
    assert "c-1  PROCUREMENT for COSMIC, accepted, deadline Dec 28 12:00 UTC" in out
    assert f"IRON to {DROP}: 0/80 delivered, 40 on the way" in out
    assert f"pays 1000 + 9000 cr; spent {game.spent} cr on goods" in out


def test_fleet_runs_a_contractor_for_contract_orders():
    store = Store(":memory:")
    fleet = Fleet(None, None, store, SurveyStore(store.connection), PriceCache(store.connection))
    assert isinstance(fleet._behavior(contract_orders()), Contractor)
