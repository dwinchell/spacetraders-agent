import asyncio
import textwrap
from pathlib import Path

import pytest
from pydantic import ValidationError

from spacetraders_agent.orders.models import API_VERSION, ShipOrders
from spacetraders_agent.orders.source import FileOrdersSource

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
