import asyncio
import textwrap
from pathlib import Path

import pytest
from pydantic import ValidationError

from spacetraders_agent.orders.models import API_VERSION, ShipOrders
from spacetraders_agent.orders.source import FileOrdersSource, handover_notes

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "orders" / "ship-1.yaml"

VALID = textwrap.dedent(
    f"""
    apiVersion: {API_VERSION}
    kind: ShipOrders
    metadata:
      name: ship-2
    spec:
      shipSymbol: SHIP-2
      mine:
        waypoint: X1-AB12-B7
        sellMarket: X1-AB12-B6
    """
)


def write(dir_: Path, name: str, text: str) -> Path:
    path = dir_ / name
    path.write_text(text)
    return path


def test_example_files_are_valid():
    result = FileOrdersSource(EXAMPLE.parent).load()
    assert result.errors == {}
    assert result.orders["CALLSIGN-1"].spec.roles == "survey+mine"
    assert result.orders["CALLSIGN-2"].spec.roles == "survey"
    assert result.orders["CALLSIGN-3"].spec.roles == "mine"
    assert result.orders["CALLSIGN-4"].spec.roles == "siphon"
    assert result.orders["CALLSIGN-6"].spec.roles == "explore"


def spec_of(body):
    return ShipOrders.model_validate(
        {"apiVersion": API_VERSION, "kind": "ShipOrders", "metadata": {"name": "x"}, "spec": {"shipSymbol": "X", **body}}
    ).spec


def test_survey_only_needs_a_waypoint():
    with pytest.raises(ValidationError, match="survey.waypoint is required"):
        spec_of({"survey": {}})
    assert spec_of({"survey": {"waypoint": "A-B-C"}}).roles == "survey"


def test_survey_waypoint_defaults_to_mine_waypoint():
    s = spec_of({"survey": {}, "mine": {"waypoint": "A-B-C", "sellMarket": "A-B-D"}})
    assert s.survey.waypoint == "A-B-C"
    assert s.survey.max_active_surveys == 10


def test_survey_and_mine_waypoints_must_match():
    with pytest.raises(ValidationError, match="must match"):
        spec_of({"survey": {"waypoint": "A-B-X"}, "mine": {"waypoint": "A-B-C", "sellMarket": "A-B-D"}})


def test_orders_need_survey_or_mine():
    with pytest.raises(ValidationError, match="spec.survey, spec.mine or both"):
        spec_of({})


SIPHON = {"waypoint": "A-B-G", "sellMarket": "A-B-R"}


def test_siphon_orders_and_their_defaults():
    s = spec_of({"siphon": {**SIPHON, "keep": ["HYDROCARBON"], "contract": {"contractId": "c-1"}}})
    assert s.roles == "siphon"
    assert s.work_waypoint == "A-B-G"
    assert s.gather is s.siphon
    assert s.siphon.unload_at_cargo_fraction == 0.9
    assert s.siphon.contract.contract_id == "c-1"


@pytest.mark.parametrize("missing", ["waypoint", "sellMarket"])
def test_siphon_needs_a_gas_giant_and_a_market(missing):
    with pytest.raises(ValidationError, match=missing):
        spec_of({"siphon": {k: v for k, v in SIPHON.items() if k != missing}})


@pytest.mark.parametrize(
    "other", [{"survey": {"waypoint": "A-B-C"}}, {"mine": {"waypoint": "A-B-C", "sellMarket": "A-B-D"}}]
)
def test_siphon_cannot_be_combined_with_survey_or_mine(other):
    with pytest.raises(ValidationError, match="spec.siphon cannot be combined"):
        spec_of({"siphon": SIPHON, **other})


def test_survey_settings_are_rejected_for_siphon():
    with pytest.raises(ValidationError, match="useSurveys"):
        spec_of({"siphon": {**SIPHON, "useSurveys": True}})


TRADE = {"route": ["A-B-C", "A-B-D"], "maxSpend": 5000}


def test_trade_orders_and_their_defaults():
    s = spec_of({"trade": TRADE})
    assert s.roles == "trade"
    assert s.work_waypoint == "A-B-C"
    assert s.gather is None
    assert (s.trade.goods, s.trade.min_margin, s.trade.max_buy_price, s.trade.min_sell_price) == ([], 1, None, None)
    assert (s.trade.max_price_age_minutes, s.trade.max_lots_per_good, s.trade.sell_at_loss) == (30, 2, False)
    assert s.trade.next_stop("A-B-D") == "A-B-C"


def test_trade_needs_a_spending_cap():
    with pytest.raises(ValidationError, match="maxSpend"):
        spec_of({"trade": {"route": TRADE["route"]}})


def test_trade_good_limits_fall_back_to_the_general_ones():
    limits = {"maxBuyPrice": 100, "minMargin": "15%", "goodLimits": {"IRON": {"minMargin": 5}}}
    iron = spec_of({"trade": {**TRADE, **limits}}).trade.limits_for("IRON")
    assert (iron.min_margin, iron.max_buy_price, iron.min_sell_price) == (5, 100, None)


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"route": ["A-B-C"]}, "at least 2"),
        ({"route": ["A-B-C", "A-B-D", "A-B-C"]}, "twice"),
        ({"route": ["A-B-C", "A-X-D"]}, "one system"),
        ({"minMargin": "15"}, "percentage"),
        ({"minMargin": -1}, "negative"),
        ({"maxBuyPrice": 0}, "maxBuyPrice"),
        ({"maxSpend": 0}, "maxSpend"),
        ({"maxPriceAgeMinutes": 0}, "maxPriceAgeMinutes"),
        ({"goods": ["IRON"], "goodLimits": {"GOLD": {"minMargin": 1}}}, "GOLD"),
        ({"goodLimits": {"GOLD": {"margin": 1}}}, "margin"),
    ],
)
def test_bad_trade_orders_are_rejected(change, problem):
    with pytest.raises(ValidationError, match=problem):
        spec_of({"trade": {**TRADE, **change}})


@pytest.mark.parametrize("other", [{"survey": {"waypoint": "A-B-C"}}, {"siphon": SIPHON}])
def test_trade_cannot_be_combined_with_other_work(other):
    with pytest.raises(ValidationError, match="spec.trade cannot be combined"):
        spec_of({"trade": TRADE, **other})


def test_explore_orders_and_their_defaults():
    explore = spec_of({"explore": {"currentSystem": {}}}).explore
    assert explore.current_system.visit == ["UNCHARTED", "MARKETPLACE", "SHIPYARD", "JUMP_GATE"]
    assert explore.current_system.chart and explore.current_system.scan
    assert explore.current_system.revisit_prices_after_minutes is None
    assert explore.new_systems is None
    onward = spec_of({"explore": {"newSystems": {"maxJumpCost": 5000}}}).explore
    assert onward.current_system is None and onward.new_systems.max_hops == 3


@pytest.mark.parametrize(
    ("explore", "problem"),
    [
        ({}, "currentSystem"),
        ({"newSystems": {}}, "maxJumpCost"),
        ({"newSystems": {"maxJumpCost": 0}}, "maxJumpCost"),
        ({"newSystems": {"maxJumpCost": 1, "startSystem": "X1-AB12-A1"}}, "startSystem"),
        ({"currentSystem": {"visit": []}}, "visit"),
        ({"currentSystem": {"visit": ["GAS_GIANT"]}}, "visit"),
        ({"currentSystem": {"revisitPricesAfterMinutes": 0}}, "revisitPricesAfterMinutes"),
        ({"currentSystem": {}, "warp": True}, "warp"),
    ],
)
def test_bad_explore_orders_are_rejected(explore, problem):
    with pytest.raises(ValidationError, match=problem):
        spec_of({"explore": explore})


@pytest.mark.parametrize(
    "other", [{"mine": {"waypoint": "A-B-C", "sellMarket": "A-B-D"}}, {"trade": TRADE}, {"park": {"waypoint": "A-B-C"}}]
)
def test_explore_cannot_be_combined_with_other_work(other):
    with pytest.raises(ValidationError, match="spec.explore cannot be combined"):
        spec_of({"explore": {"currentSystem": {}}, **other})


HAUL = {"waypoint": "A-B-C", "sellMarket": "A-B-D"}


def test_haul_orders_and_their_defaults():
    s = spec_of({"haul": {**HAUL, "contract": {"contractId": "c-1"}}})
    assert (s.roles, s.work_waypoint, s.gather) == ("haul", "A-B-C", None)
    assert (s.haul.goods, s.haul.unload_at_cargo_fraction, s.haul.max_wait_minutes) == ([], 0.9, None)


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        ({"haul": {"waypoint": "A-B-C"}}, "sellMarket"),
        ({"haul": {**HAUL, "sellMarket": "A-B-C"}}, "different place"),
        ({"haul": {**HAUL, "maxWaitMinutes": 0}}, "maxWaitMinutes"),
        ({"haul": {**HAUL, "keep": ["IRON"]}}, "keep"),
        ({"haul": HAUL, "mine": HAUL}, "spec.haul cannot be combined"),
        ({"haul": HAUL, "park": {"waypoint": "A-B-C"}}, "spec.haul cannot be combined"),
        ({"haul": HAUL, "explore": {"currentSystem": {}}}, "spec.explore cannot be combined"),
        ({"haul": HAUL, "contract": {"contractId": "c-1", "maxSpend": 1}}, "set contract inside .* spec.haul instead"),
        ({"mine": {**HAUL, "transferToHauler": True}}, "not both"),
        ({"mine": {"waypoint": "A-B-C"}}, "transferToHauler: true"),
        (
            {"siphon": {"waypoint": "A-B-C", "transferToHauler": True, "contract": {"contractId": "c-1"}}},
            "put contract in the haul orders",
        ),
    ],
)
def test_bad_hauling_orders_are_rejected(body, problem):
    with pytest.raises(ValidationError, match=problem):
        spec_of(body)


@pytest.mark.parametrize("part", ["mine", "siphon"])
def test_mine_and_siphon_can_stay_on_station(part):
    s = spec_of({part: {"waypoint": "A-B-C", "transferToHauler": True}})
    assert s.gather.transfer_to_hauler and s.gather.sell_market is None


def fleet_of(**ships):
    return {
        name: ShipOrders.model_validate(
            {
                "apiVersion": API_VERSION,
                "kind": "ShipOrders",
                "metadata": {"name": name.lower()},
                "spec": {"shipSymbol": name, **body},
            }
        )
        for name, body in ships.items()
    }


def test_notes_when_a_hauler_and_its_miners_would_not_meet():
    miner = {"mine": {"waypoint": "A-B-C", "transferToHauler": True, "keep": ["IRON_ORE", "ICE_WATER"]}}
    assert handover_notes(fleet_of(M=miner, H={"haul": HAUL})) == []
    [note] = handover_notes(fleet_of(M=miner))
    assert "no haul orders name that waypoint" in note
    notes = handover_notes(fleet_of(M=miner, H={"haul": {**HAUL, "waypoint": "A-B-X"}}))
    assert len(notes) == 2 and "it will wait for cargo" in notes[1]
    [note] = handover_notes(fleet_of(M=miner, H={"haul": {**HAUL, "goods": ["IRON_ORE"]}}))
    assert "M keeps ICE_WATER" in note


@pytest.mark.parametrize(
    ("folder", "roles"),
    [("ore-hauling", ["haul", "mine", "survey+mine"]), ("gas-hauling", ["haul", "siphon"])],
)
def test_example_teams_fit_together(folder, roles):
    result = FileOrdersSource(EXAMPLE.parents[1] / folder).load()
    assert result.errors == {}
    assert sorted(o.spec.roles for o in result.orders.values()) == roles
    assert handover_notes(result.orders) == []


def test_defaults_are_filled(tmp_path):
    write(tmp_path, "a.yaml", VALID)
    orders = FileOrdersSource(tmp_path).load().orders["SHIP-2"]
    assert orders.spec.priority_class == "revenue"
    assert orders.spec.mine.unload_at_cargo_fraction == 0.9
    assert orders.spec.mine.contract is None


def test_contract_block(tmp_path):
    text = VALID + "    contract:\n      contractId: c-123\n"
    write(tmp_path, "a.yaml", text)
    miner = FileOrdersSource(tmp_path).load().orders["SHIP-2"].spec.mine
    assert miner.contract.contract_id == "c-123"
    assert miner.contract.fulfill_when_complete is True


def test_unknown_field_is_rejected(tmp_path):
    write(tmp_path, "a.yaml", VALID + "    sellMarkets: X1-OOPS\n")
    result = FileOrdersSource(tmp_path).load()
    assert "a.yaml" in result.errors
    assert result.orders == {}


def test_wrong_api_version_is_rejected():
    data = {
        "apiVersion": "v1",
        "kind": "ShipOrders",
        "metadata": {"name": "x"},
        "spec": {"shipSymbol": "X", "mine": {"waypoint": "A-B-C", "sellMarket": "A-B-D"}},
    }
    with pytest.raises(ValidationError):
        ShipOrders.model_validate(data)


def test_one_document_per_file(tmp_path):
    write(tmp_path, "two.yaml", VALID + "---\n" + VALID)
    result = FileOrdersSource(tmp_path).load()
    assert "exactly one" in result.errors["two.yaml"]


def test_bad_edit_keeps_last_good_version(tmp_path):
    path = write(tmp_path, "a.yaml", VALID)
    source = FileOrdersSource(tmp_path)
    assert "SHIP-2" in source.load().orders
    path.write_text("spec: [broken")
    result = source.load()
    assert "a.yaml" in result.errors
    assert "SHIP-2" in result.orders


def test_duplicate_ship_is_ignored(tmp_path):
    write(tmp_path, "a.yaml", VALID)
    write(tmp_path, "b.yaml", VALID.replace("ship-2", "ship-2b"))
    result = FileOrdersSource(tmp_path).load()
    assert list(result.orders) == ["SHIP-2"]
    assert "b.yaml" in result.errors


def test_spec_hash_changes_with_spec_only(tmp_path):
    a = ShipOrders.model_validate(
        {
            "apiVersion": API_VERSION,
            "kind": "ShipOrders",
            "metadata": {"name": "x", "labels": {"a": "1"}},
            "spec": {"shipSymbol": "X", "mine": {"waypoint": "A-B-C", "sellMarket": "A-B-D"}},
        }
    )
    b = a.model_copy(update={"metadata": a.metadata.model_copy(update={"labels": {"a": "2"}})})
    assert a.spec_hash() == b.spec_hash()
    c = ShipOrders.model_validate({**a.model_dump(by_alias=True), "spec": {**a.spec.model_dump(by_alias=True), "paused": True}})
    assert a.spec_hash() != c.spec_hash()


async def test_watch_yields_on_change(tmp_path):
    path = write(tmp_path, "a.yaml", VALID)
    source = FileOrdersSource(tmp_path, poll_interval=0.01)
    stream = source.watch()
    first = await anext(stream)
    assert first["SHIP-2"].spec.paused is False
    path.write_text(VALID.replace("shipSymbol: SHIP-2", "shipSymbol: SHIP-2\n  paused: true"))
    second = await asyncio.wait_for(anext(stream), timeout=5)
    assert second["SHIP-2"].spec.paused is True
    await stream.aclose()
