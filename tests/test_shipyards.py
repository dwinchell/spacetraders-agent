from datetime import datetime, timedelta, timezone

from spacetraders_agent.api.models import Shipyard
from spacetraders_agent.main import main
from spacetraders_agent.shipyards import ShipyardCache
from spacetraders_agent.state.store import Store

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
YARD = "X1-AB12-A2"


def yard(types=("SHIP_PROBE", "SHIP_MINING_DRONE"), **prices):
    return Shipyard.model_validate(
        {
            "symbol": YARD,
            "shipTypes": [{"type": t} for t in types],
            "ships": [{"type": t, "supply": "MODERATE", "purchasePrice": p} for t, p in prices.items()],
            "modificationsFee": 0,
        }
    )


def test_prices_are_kept_with_their_age_and_who_saw_them():
    cache = ShipyardCache(Store(":memory:").connection)
    assert cache.view(YARD, NOW) is None
    cache.record(yard(SHIP_PROBE=25_000), NOW, "SHIP-1")
    view = cache.view(YARD, NOW + timedelta(minutes=5))
    assert view.types == {"SHIP_PROBE", "SHIP_MINING_DRONE"}
    assert view.prices["SHIP_PROBE"].price == 25_000
    assert (view.age, view.priced_by) == (300, "SHIP-1")


def test_a_yard_seen_from_afar_keeps_the_last_prices():
    cache = ShipyardCache(Store(":memory:").connection)
    cache.record(yard(), NOW)
    assert cache.view(YARD, NOW).age is None
    cache.record(yard(SHIP_PROBE=25_000), NOW)
    cache.record(yard(), NOW + timedelta(minutes=9))
    assert cache.view(YARD, NOW + timedelta(minutes=9)).prices["SHIP_PROBE"].price == 25_000
    assert cache.view(YARD, NOW + timedelta(minutes=9)).age == 540


def test_new_prices_replace_old_ones_and_a_reset_clears_everything():
    cache = ShipyardCache(Store(":memory:").connection)
    cache.record(yard(SHIP_PROBE=25_000, SHIP_MINING_DRONE=40_000), NOW)
    cache.record(yard(SHIP_PROBE=26_000), NOW)
    assert {t: p.price for t, p in cache.view(YARD, NOW).prices.items()} == {"SHIP_PROBE": 26_000}
    cache.clear()
    assert cache.views(NOW) == []


def test_command_lists_prices_and_types_without_one(tmp_path, capsys):
    path = tmp_path / "state.db"
    store = Store(path)
    ShipyardCache(store.connection).record(yard(SHIP_PROBE=25_000), datetime.now(timezone.utc), "SHIP-1")
    store.close()
    assert main(["shipyards", "--db", str(path)]) == 0
    probe, drone = capsys.readouterr().out.splitlines()
    assert probe.split() == [YARD, "SHIP_PROBE", "25000", "cr", "MODERATE", "0", "min", "ago", "by", "SHIP-1"]
    assert "SHIP_MINING_DRONE" in drone and "price not seen" in drone
    main(["shipyards", "--db", str(path), "--type", "SHIP_EXPLORER"])
    assert "no shipyards stored" in capsys.readouterr().out
