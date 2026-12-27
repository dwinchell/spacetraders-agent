from datetime import datetime, timezone

from spacetraders_agent.state.store import Store
from spacetraders_agent.surveys import SurveyStore, describe

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)


def raw(sig, deposits, size="SMALL", expiration="2026-12-24T13:00:00Z", waypoint="X1-AB12-B7"):
    return {
        "signature": sig,
        "symbol": waypoint,
        "deposits": [{"symbol": d} for d in deposits],
        "expiration": expiration,
        "size": size,
    }


def test_best_prefers_wanted_share_then_size():
    s = SurveyStore(Store(":memory:").connection)
    s.add([raw("A", ["IRON_ORE", "QUARTZ_SAND"], "LARGE"), raw("B", ["IRON_ORE", "IRON_ORE"], "SMALL")])
    assert s.best("X1-AB12-B7", {"IRON_ORE"}, 0.5, NOW)["signature"] == "B"


def test_expired_surveys_are_retired_not_offered():
    s = SurveyStore(Store(":memory:").connection)
    s.add([raw("OLD", ["IRON_ORE"], expiration="2026-12-24T12:00:30Z")])  # inside the 60 s margin
    assert s.best("X1-AB12-B7", {"IRON_ORE"}, 0.1, NOW) is None
    assert s.entries(include_retired=True)[0].status == "expired"


def test_surveys_are_kept_across_restarts(tmp_path):
    db = tmp_path / "state.db"
    store = Store(db)
    SurveyStore(store.connection).add([raw("A", ["IRON_ORE"])], surveyed_by="AGENT-2")
    store.close()
    again = SurveyStore(Store(db).connection)
    assert again.active_count("X1-AB12-B7", NOW) == 1
    assert again.entries()[0].surveyed_by == "AGENT-2"


def test_describe_counts_deposits():
    assert describe(raw("A", ["IRON_ORE", "QUARTZ_SAND", "IRON_ORE"], "MODERATE")) == "MODERATE IRON_ORE 2, QUARTZ_SAND 1"
