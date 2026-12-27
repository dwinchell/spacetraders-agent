from helpers import (
    DROP,
    FIELD,
    GAS_GIANT,
    MARKET,
    REFINERY,
    contract,
    facts,
    market,
    ship_spec,
    siphon_spec,
    spec,
    survey_spec,
)

from spacetraders_agent.behaviors.miner import Phase, VisitState, decide

SURVEYOR = ("MOUNT_MINING_LASER_I", "MOUNT_SURVEYOR_I")


def d(f, s=None, visit=None, survey=None, c=None, fulfill=True, mode="CRUISE", surveying=None, active=0):
    mine = s or spec()
    if c is not None:
        contract_part = {"contract_id": c.id, "fulfill_when_complete": fulfill}
        mine = spec(**{**mine.model_dump(exclude={"contract"}), "contract": contract_part})
    return decide(f, ship_spec(mine=mine, survey=surveying), visit or VisitState(), survey, active, c, mode)


# -- at the asteroid ---------------------------------------------------------


def test_docked_at_field_orbits_first():
    assert d(facts(status="DOCKED")).action == "orbit"


def test_extracts_after_cooldown():
    step = d(facts(cooldown_ready_at=42.0))
    assert step.action == "extract"
    assert step.not_before == 42.0
    assert step.phase == Phase.EXTRACT


def test_surveys_when_ordered_to_and_no_survey_fits():
    step = d(facts(mounts=SURVEYOR), surveying=survey_spec())
    assert step.action == "survey"
    assert step.phase == Phase.SURVEY


def test_mine_only_never_surveys_even_with_a_surveyor():
    step = d(facts(mounts=SURVEYOR))
    assert step.action == "extract"


def test_survey_and_mine_extracts_when_the_store_is_full():
    step = d(facts(mounts=SURVEYOR), surveying=survey_spec(max_active_surveys=3), active=3)
    assert step.action == "extract"


def test_survey_order_without_surveyor_halts():
    step = d(facts(), surveying=survey_spec())
    assert step.action == "halt"
    assert "surveyor" in step.reason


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


# -- survey only ---------------------------------------------------------------


def survey_only(f, active=0, max_active=10):
    orders = ship_spec(survey=survey_spec(waypoint=FIELD, max_active_surveys=max_active))
    return decide(f, orders, VisitState(), None, active, None, "CRUISE")


def test_survey_only_goes_to_its_asteroid():
    step = survey_only(facts(waypoint=MARKET, mounts=("MOUNT_SURVEYOR_I",)))
    assert step.action == "navigate"
    assert step.args == {"waypoint": FIELD}
    assert step.phase == Phase.GO_TO_ASTEROID


def test_survey_only_surveys_after_cooldown_without_a_mining_laser():
    step = survey_only(facts(mounts=("MOUNT_SURVEYOR_I",), cooldown_ready_at=12.0))
    assert step.action == "survey"
    assert step.not_before == 12.0


def test_survey_only_never_extracts_or_sells():
    step = survey_only(facts(mounts=SURVEYOR, cargo={"IRON_ORE": 30}))
    assert step.action == "survey"


def test_survey_only_rests_when_enough_surveys_are_on_hand():
    step = survey_only(facts(mounts=("MOUNT_SURVEYOR_I",)), active=10, max_active=10)
    assert step.action == "idle"
    assert step.phase == Phase.IDLE


# -- siphon --------------------------------------------------------------------


def siphoner(waypoint=GAS_GIANT, **overrides):
    parts = {"mounts": ("MOUNT_GAS_SIPHON_I",), "modules": ("MODULE_GAS_PROCESSOR_I",), **overrides}
    return facts(waypoint=waypoint, **parts)


def siphon(f, visit=None, c=None, **overrides):
    if c is not None:
        overrides["contract"] = {"contract_id": c.id}
    orders = ship_spec(siphon=siphon_spec(**overrides))
    return decide(f, orders, visit or VisitState(), None, 0, c, "CRUISE")


def test_siphon_goes_to_the_gas_giant():
    step = siphon(siphoner(waypoint=REFINERY))
    assert step.action == "navigate"
    assert step.args == {"waypoint": GAS_GIANT}
    assert step.phase == Phase.GO_TO_GAS_GIANT


def test_siphons_after_cooldown():
    step = siphon(siphoner(cooldown_ready_at=42.0))
    assert step.action == "siphon"
    assert step.not_before == 42.0
    assert step.phase == Phase.SIPHON


def test_siphon_leaves_the_dock_first():
    assert siphon(siphoner(status="DOCKED")).action == "orbit"


def test_siphon_halts_without_the_right_parts():
    step = siphon(siphoner(mounts=("MOUNT_MINING_LASER_I",)))
    assert step.action == "halt" and "gas siphon mount" in step.reason
    step = siphon(siphoner(modules=()))
    assert step.action == "halt" and "gas processor module" in step.reason


def test_siphon_drops_gases_the_orders_do_not_keep():
    step = siphon(siphoner(cargo={"HYDROCARBON": 5, "LIQUID_NITROGEN": 3}))
    assert step.action == "jettison"
    assert step.args == {"symbol": "LIQUID_NITROGEN", "units": 3}


def test_full_siphoner_heads_to_the_refinery():
    step = siphon(siphoner(cargo={"HYDROCARBON": 27}))
    assert step.action == "navigate"
    assert step.args == {"waypoint": REFINERY}
    assert step.phase == Phase.GO_TO_MARKET


def test_siphoner_sells_at_the_refinery_then_refuels():
    visit = VisitState(market=market({"HYDROCARBON": 20, "FUEL": 100}))
    step = siphon(siphoner(waypoint=REFINERY, status="DOCKED", cargo={"HYDROCARBON": 27}), visit=visit)
    assert step.action == "sell"
    assert step.args == {"symbol": "HYDROCARBON", "units": 20}
    step = siphon(siphoner(waypoint=REFINERY, status="DOCKED", fuel=(100, 400)), visit=visit)
    assert step.action == "refuel"


def test_siphoner_delivers_contract_gas_first():
    c = contract(good="LIQUID_HYDROGEN")
    step = siphon(siphoner(cargo={"HYDROCARBON": 17, "LIQUID_HYDROGEN": 10}), c=c)
    assert step.action == "navigate"
    assert step.args == {"waypoint": DROP}
    assert step.phase == Phase.GO_TO_DELIVERY
