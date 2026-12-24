import asyncio
import textwrap
from pathlib import Path

import pytest
from pydantic import ValidationError

from spacetraders_agent.orders.models import API_VERSION, ShipOrders
from spacetraders_agent.orders.source import FileOrdersSource

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "orders" / "agent-1.yaml"

VALID = textwrap.dedent(
    f"""
    apiVersion: {API_VERSION}
    kind: ShipOrders
    metadata:
      name: agent-2
    spec:
      shipSymbol: AGENT-2
      miner:
        extractWaypoint: X1-AB12-B7
        sellMarket: X1-AB12-B6
    """
)


def write(dir_: Path, name: str, text: str) -> Path:
    path = dir_ / name
    path.write_text(text)
    return path


def test_example_file_is_valid():
    result = FileOrdersSource(EXAMPLE.parent).load()
    assert result.errors == {}
    assert "AGENT-1" in result.orders


def test_defaults_are_filled(tmp_path):
    write(tmp_path, "a.yaml", VALID)
    orders = FileOrdersSource(tmp_path).load().orders["AGENT-2"]
    assert orders.spec.priority_class == "revenue"
    assert orders.spec.miner.unload_at_cargo_fraction == 0.9
    assert orders.spec.miner.contract is None


def test_contract_block(tmp_path):
    text = VALID + "    contract:\n      contractId: c-123\n"
    write(tmp_path, "a.yaml", text)
    miner = FileOrdersSource(tmp_path).load().orders["AGENT-2"].spec.miner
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
        "spec": {"shipSymbol": "X", "miner": {"extractWaypoint": "A-B-C", "sellMarket": "A-B-D"}},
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
    assert "AGENT-2" in source.load().orders
    path.write_text("spec: [broken")
    result = source.load()
    assert "a.yaml" in result.errors
    assert "AGENT-2" in result.orders


def test_duplicate_ship_is_ignored(tmp_path):
    write(tmp_path, "a.yaml", VALID)
    write(tmp_path, "b.yaml", VALID.replace("agent-2", "agent-2b"))
    result = FileOrdersSource(tmp_path).load()
    assert list(result.orders) == ["AGENT-2"]
    assert "b.yaml" in result.errors


def test_spec_hash_changes_with_spec_only(tmp_path):
    a = ShipOrders.model_validate(
        {
            "apiVersion": API_VERSION,
            "kind": "ShipOrders",
            "metadata": {"name": "x", "labels": {"a": "1"}},
            "spec": {"shipSymbol": "X", "miner": {"extractWaypoint": "A-B-C", "sellMarket": "A-B-D"}},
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
    assert first["AGENT-2"].spec.paused is False
    path.write_text(VALID.replace("shipSymbol: AGENT-2", "shipSymbol: AGENT-2\n  paused: true"))
    second = await asyncio.wait_for(anext(stream), timeout=5)
    assert second["AGENT-2"].spec.paused is True
    await stream.aclose()
