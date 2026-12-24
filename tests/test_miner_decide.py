from helpers import DROP, FIELD, MARKET, contract, facts, market, spec

from spacetraders_agent.behaviors.miner import Phase, VisitState, decide


def d(f, s=None, visit=None, survey=None, c=None, fulfill=True, mode="CRUISE"):
    return decide(f, s or spec(), visit or VisitState(), survey, c, fulfill, mode)


# -- at the asteroid ---------------------------------------------------------


def test_docked_at_field_orbits_first():
    assert d(facts(status="DOCKED")).action == "orbit"


def test_extracts_after_cooldown():
    step = d(facts(cooldown_ready_at=42.0))
    assert step.action == "extract"
    assert step.not_before == 42.0
    assert step.phase == Phase.EXTRACT


def test_surveys_when_it_has_a_surveyor_and_no_survey():
    step = d(facts(mounts=("MOUNT_MINING_LASER_I", "MOUNT_SURVEYOR_I")))
    assert step.action == "survey"


def test_survey_off_means_plain_extract():
    step = d(facts(mounts=("MOUNT_MINING_LASER_I", "MOUNT_SURVEYOR_I")), s=spec(survey={"mode": "off"}))
    assert step.action == "extract"


def test_uses_a_cached_survey():
    survey = {"signature": "S1", "symbol": FIELD}
    step = d(facts(), survey=survey)
    assert step.action == "extract_survey"
    assert step.args["survey"] is survey


def test_jettisons_unwanted_goods_at_the_field():
    step = d(facts(cargo={"IRON_ORE": 5, "QUARTZ_SAND": 3}))
    assert step.action == "jettison"
    assert step.args == {"symbol": "QUARTZ_SAND", "units": 3}


def test_empty_keep_means_keep_everything():
    step = d(facts(cargo={"QUARTZ_SAND": 3}), s=spec(keep=[]))
    assert step.action == "extract"


def test_full_hold_heads_to_market():
    step = d(facts(cargo={"IRON_ORE": 27}))  # threshold ceil(30 * 0.9) = 27
    assert step.action == "navigate"
    assert step.args == {"waypoint": MARKET}
    assert step.phase == Phase.GO_TO_MARKET


def test_sets_flight_mode_before_leaving():
    step = d(facts(cargo={"IRON_ORE": 27}, flight_mode="DRIFT"))
    assert step.action == "set_flight_mode"
    assert step.args == {"mode": "CRUISE"}


def test_no_mining_laser_halts():
    assert d(facts(mounts=("MOUNT_SURVEYOR_I",))).action == "halt"


def test_in_transit_waits_for_arrival():
    f = facts(status="IN_TRANSIT")
    f.arrival_at = 99.0
    f.destination = MARKET
    step = d(f)
    assert step.action == "wait"
    assert step.not_before == 99.0


# -- at the market -----------------------------------------------------------


def test_at_market_docks_then_reads_market():
    assert d(facts(waypoint=MARKET, cargo={"IRON_ORE": 27})).action == "dock"
    assert d(facts(waypoint=MARKET, status="DOCKED", cargo={"IRON_ORE": 27})).action == "get_market"


def test_sells_in_trade_volume_chunks():
    visit = VisitState(market=market({"IRON_ORE": 10}))
    step = d(facts(waypoint=MARKET, status="DOCKED", cargo={"IRON_ORE": 27}), visit=visit)
    assert step.action == "sell"
    assert step.args == {"symbol": "IRON_ORE", "units": 10}


def test_sells_whatever_the_price():
    m = market({"IRON_ORE": 50})
    m.trade_goods[0].sell_price = 1
    step = d(facts(waypoint=MARKET, status="DOCKED", cargo={"IRON_ORE": 27}), visit=VisitState(market=m))
    assert step.action == "sell"


def test_refuels_after_selling_when_low():
    visit = VisitState(market=market({"IRON_ORE": 10, "FUEL": 100}))
    step = d(facts(waypoint=MARKET, status="DOCKED", fuel=(100, 400)), visit=visit)
    assert step.action == "refuel"


def test_skips_refuel_when_market_has_no_fuel():
    visit = VisitState(market=market({"IRON_ORE": 10}))
    step = d(facts(waypoint=MARKET, status="DOCKED", fuel=(100, 400)), visit=visit)
    assert step.action == "orbit"  # leaving for the field


def test_jettisons_what_the_market_does_not_buy():
    visit = VisitState(market=market({"IRON_ORE": 10}))
    f = facts(waypoint=MARKET, status="IN_ORBIT", cargo={"COPPER_ORE": 4})
    step = d(f, visit=visit)
    assert step.action == "jettison"
    assert step.args == {"symbol": "COPPER_ORE", "units": 4}


def test_returns_to_field_when_done_at_market():
    visit = VisitState(market=market({"IRON_ORE": 10}))
    step = d(facts(waypoint=MARKET, status="IN_ORBIT"), visit=visit)
    assert step.action == "navigate"
    assert step.args == {"waypoint": FIELD}


def test_never_sells_fuel_cargo():
    visit = VisitState(market=market({"FUEL": 10}))
    step = d(facts(waypoint=MARKET, status="IN_ORBIT", cargo={"FUEL": 2}), visit=visit)
    assert step.action == "navigate"


# -- contracts ---------------------------------------------------------------


def test_contract_goods_are_kept_even_if_not_in_keep():
    c = contract(good="ALUMINUM_ORE")
    step = d(facts(cargo={"ALUMINUM_ORE": 5}), c=c)
    assert step.action == "extract"


def test_full_hold_with_contract_goods_goes_to_delivery_first():
    step = d(facts(cargo={"COPPER_ORE": 20, "IRON_ORE": 7}), c=contract())
    assert step.action == "navigate"
    assert step.args == {"waypoint": DROP}
    assert step.phase == Phase.GO_TO_DELIVERY


def test_delivers_at_destination_up_to_remaining():
    c = contract(required=20, fulfilled=15)
    f = facts(waypoint=DROP, status="DOCKED", cargo={"COPPER_ORE": 12})
    step = d(f, c=c)
    assert step.action == "deliver"
    assert step.args == {"contract_id": "c-1", "symbol": "COPPER_ORE", "units": 5}


def test_docks_before_delivering():
    step = d(facts(waypoint=DROP, cargo={"COPPER_ORE": 12}), c=contract())
    assert step.action == "dock"
    assert step.phase == Phase.DELIVER


def test_fulfills_when_all_delivered():
    step = d(facts(waypoint=DROP, status="DOCKED"), c=contract(required=20, fulfilled=20))
    assert step.action == "fulfill"


def test_no_fulfil_when_disabled():
    step = d(facts(waypoint=DROP, status="DOCKED"), c=contract(required=20, fulfilled=20), fulfill=False)
    assert step.action != "fulfill"


def test_unaccepted_contract_is_ignored():
    step = d(facts(cargo={"COPPER_ORE": 20, "IRON_ORE": 7}), c=contract(accepted=False))
    assert step.args == {"waypoint": MARKET}


def test_market_sells_only_units_beyond_what_the_contract_needs():
    c = contract(required=20, fulfilled=10)  # 10 still needed
    visit = VisitState(market=market({"COPPER_ORE": 50}))
    f = facts(waypoint=MARKET, status="DOCKED", cargo={"COPPER_ORE": 14})
    step = d(f, visit=visit, c=c)
    assert step.action == "sell"
    assert step.args == {"symbol": "COPPER_ORE", "units": 4}


def test_after_delivery_small_leftover_returns_to_field():
    step = d(facts(waypoint=DROP, status="DOCKED", cargo={"IRON_ORE": 3}), c=contract(fulfilled=5))
    assert step.action == "orbit"
    assert FIELD in step.reason


def test_delivery_at_the_sell_market_happens_before_selling():
    c = contract(destination=MARKET)
    visit = VisitState(market=market({"COPPER_ORE": 50, "IRON_ORE": 50}))
    f = facts(waypoint=MARKET, status="DOCKED", cargo={"COPPER_ORE": 10, "IRON_ORE": 17})
    step = d(f, visit=visit, c=c)
    assert step.action == "deliver"
