from datetime import datetime, timedelta, timezone

from spacetraders_agent.api.models import Market, Waypoint
from spacetraders_agent.main import main, preflight
from spacetraders_agent.prices import PriceCache
from spacetraders_agent.starmap import StarMap
from spacetraders_agent.state.store import Store

NOW = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
LATER = NOW + timedelta(hours=1)
PLACE, GATE = "X1-AA1-P1", "X1-AA1-G"


def wp(symbol, *traits, kind="PLANET", chart=None, building=False):
    data = {"symbol": symbol, "type": kind, "x": 1, "y": 2, "traits": [{"symbol": t} for t in traits], "chart": chart}
    return Waypoint.model_validate({**data, "isUnderConstruction": building})


def filled(store=None):
    starmap = StarMap((store or Store(":memory:")).connection)
    places = [wp(PLACE, "UNCHARTED"), wp(GATE, "MARKETPLACE", kind="JUMP_GATE", building=True)]
    starmap.record_system("X1-AA1", "RED_STAR", 3, 4, places, NOW, "SHIP-1")
    return starmap


def test_everything_survives_a_restart():
    store = Store(":memory:")
    starmap = filled(store)
    starmap.record_gate(GATE, ["X1-BB2-G"], NOW)
    starmap.mark_explored("X1-AA1", NOW)
    again = StarMap(store.connection)
    assert (again.systems, again.links) == (starmap.systems, starmap.links)
    assert again.systems["X1-AA1"].gate.under_construction


def test_a_chart_replaces_uncharted_and_a_later_list_keeps_the_rest():
    starmap = filled()
    assert starmap.place(PLACE).unknown and not starmap.place(PLACE).charted
    starmap.record_places([wp(PLACE, "VOLCANIC")], LATER)
    place = starmap.place(PLACE)
    assert place.charted and place.traits == {"VOLCANIC"}
    starmap.mark_explored("X1-AA1", NOW)
    filled_again = starmap.record_system("X1-AA1", "RED_STAR", 3, 4, [wp(PLACE, "VOLCANIC")], LATER)
    assert filled_again.explored_ts is not None and GATE in filled_again.places


def test_a_scan_shows_traits_without_charting():
    starmap = filled()
    scanned = [wp(PLACE, "MARKETPLACE"), wp(GATE, "MARKETPLACE", kind="JUMP_GATE", chart={"submittedBy": "X"})]
    starmap.record_places([w.model_copy(update={"is_under_construction": None}) for w in scanned], NOW, scanned=True)
    place = starmap.place(PLACE)
    assert place.traits == {"MARKETPLACE"} and not place.charted and not place.unknown
    assert starmap.place(GATE).charted and starmap.place(GATE).under_construction
    # The next list hides the traits again; what the scan showed is kept.
    starmap.record_places([wp(PLACE, "UNCHARTED")], LATER)
    assert starmap.place(PLACE).traits == {"MARKETPLACE"}


def test_hops_are_counted_along_the_gates():
    starmap = StarMap(Store(":memory:").connection)
    chain = {"X1-A1": ["X1-B1"], "X1-B1": ["X1-A1", "X1-C1"], "X1-C1": ["X1-B1", "X1-D1"], "X1-D1": ["X1-C1"]}
    for system, links in chain.items():
        starmap.record_system(system, "RED_STAR", 0, 0, [wp(f"{system}-G", kind="JUMP_GATE")], NOW)
        starmap.record_gate(f"{system}-G", [f"{to}-G" for to in links], NOW)
    assert starmap.hops_from("X1-A1", 2) == {"X1-A1": 0, "X1-B1": 1, "X1-C1": 2}
    assert starmap.hops_from("X1-UNKNOWN", 2) == {"X1-UNKNOWN": 0}


def test_claims_are_seen_by_others_only():
    starmap = filled()
    starmap.claim("SHIP-1", place=PLACE, system="X1-AA1")
    assert starmap.claimed_by("SHIP-1", "place") == PLACE
    assert starmap.claimed_by_others("SHIP-1", "place") == frozenset()
    assert starmap.claimed_by_others("SHIP-2", "place") == {PLACE}
    starmap.claim("SHIP-1", place=GATE)
    assert starmap.claimed_by_others("SHIP-2", "system") == frozenset()
    starmap.release("SHIP-1")
    assert starmap.claimed_by_others("SHIP-2", "place") == frozenset()


def test_clear_forgets_the_old_universe():
    store = Store(":memory:")
    starmap = filled(store)
    starmap.record_gate(GATE, [], NOW)
    starmap.claim("SHIP-1", place=PLACE)
    starmap.clear()
    assert not starmap.systems and not starmap.links and not starmap.claimed_by_others("SHIP-2", "place")
    assert not StarMap(store.connection).systems


class Server:
    async def submit(self, task):
        return {"get_status": {"resetDate": "2026-12-29"}, "get_player": {"symbol": "CALLSIGN"}}[task.op]


async def test_a_server_reset_empties_the_map():
    store = Store(":memory:")
    starmap = filled(store)
    await preflight(Server(), store, starmap)
    assert starmap.systems  # first run: nothing to compare with
    store.set_meta("reset_date", "2026-12-15")
    await preflight(Server(), store, starmap)
    assert not starmap.systems


def test_map_command_finds_places(tmp_path, capsys):
    db = tmp_path / "state.db"
    assert main(["map", "--db", str(db)]) == 0
    assert "the map is empty" in capsys.readouterr().out
    store = Store(db)
    starmap = filled(store)
    starmap.record_places([wp("X1-AA1-C40", kind="GAS_GIANT")], NOW)
    starmap.record_gate(GATE, ["X1-BB2-G"], NOW)
    market = Market.model_validate({"symbol": GATE, "imports": [{"symbol": "HYDROCARBON"}]})
    PriceCache(store.connection).record(market, NOW)
    store.close()

    def lines(*args):
        assert main(["map", *args, "--db", str(db)]) == 0
        return capsys.readouterr().out.splitlines()

    [system] = lines()
    assert "3 places, 1 uncharted" in system and "gate unfinished to X1-BB2" in system
    assert len(lines("X1-AA1")) == 3 and len(lines("X1-AA1", "--type", "PLANET")) == 1
    assert lines("--type", "GAS_GIANT")[0].startswith("X1-AA1-C40")
    assert lines("--imports", "HYDROCARBON")[0].startswith(GATE)
    assert lines("X1-AA1", "--uncharted")[0].startswith(PLACE)
    assert lines("--trait", "SHIPYARD") == ["nothing on the map matches"]
