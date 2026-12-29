"""Command line entry point.

    spacetraders-agent validate --orders ./orders
    spacetraders-agent run --orders ./orders
    spacetraders-agent status
    spacetraders-agent surveys [--waypoint X1-AB12-B7] [--all]
    spacetraders-agent prices [--waypoint X1-AB12-A1] [--good IRON]
    spacetraders-agent shipyards [--waypoint X1-AB12-A2] [--type SHIP_PROBE]
    spacetraders-agent map [X1-AB12] [--type GAS_GIANT] [--trait SHIPYARD] [--imports HYDROCARBON]
    spacetraders-agent contracts
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import signal
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path

from spacetraders_agent.api import endpoints
from spacetraders_agent.api.client import DEFAULT_BASE_URL, HttpTransport
from spacetraders_agent.api.endpoints import system_of
from spacetraders_agent.api.errors import AuthError, TransportError
from spacetraders_agent.contracts import ContractBook
from spacetraders_agent.costs import CostBook
from spacetraders_agent.fleet import Fleet
from spacetraders_agent.logging_setup import setup_logging
from spacetraders_agent.orders.source import FileOrdersSource, handover_notes
from spacetraders_agent.prices import PriceCache
from spacetraders_agent.sched.scheduler import Scheduler
from spacetraders_agent.shipyards import ShipyardCache
from spacetraders_agent.starmap import StarMap
from spacetraders_agent.state.store import Store
from spacetraders_agent.surveys import SurveyStore, deposit_counts

log = logging.getLogger("spacetraders_agent")

DEFAULT_TOKEN_FILE = Path("~/.config/spacetraders-agent/token").expanduser()
DEFAULT_DB = Path("~/.local/state/spacetraders-agent/state.db").expanduser()
TOKEN_ENV = "SPACETRADERS_TOKEN"


def load_token(token_file: Path) -> str:
    token = os.environ.get(TOKEN_ENV, "").strip()
    if token:
        return token
    if not token_file.exists():
        raise SystemExit(
            f"No SpaceTraders token. Put it in {token_file} (chmod 600) or set {TOKEN_ENV}."
        )
    mode = token_file.stat().st_mode
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        log.warning("token file %s is readable by other users; run chmod 600 on it", token_file)
    token = token_file.read_text(encoding="utf-8").strip()
    if not token:
        raise SystemExit(f"Token file {token_file} is empty.")
    return token


def cmd_validate(args: argparse.Namespace) -> int:
    result = FileOrdersSource(args.orders).load()
    for name, problem in sorted(result.errors.items()):
        print(f"INVALID {name}: {problem}")
    for ship, orders in sorted(result.orders.items()):
        state = "paused" if orders.spec.paused else orders.spec.roles
        print(f"ok      {orders.metadata.name}: {ship} ({state}, generation {orders.spec_hash()})")
    for note in handover_notes(result.orders):
        print(f"note    {note}")
    if not result.orders and not result.errors:
        print(f"no orders files found in {args.orders}")
    return 1 if result.errors else 0


def cmd_status(args: argparse.Namespace) -> int:
    store = Store(args.db)
    print(json.dumps(store.all_status(), indent=2))
    store.close()
    return 0


def cmd_surveys(args: argparse.Namespace) -> int:
    store = Store(args.db)
    surveys = SurveyStore(store.connection)
    rows = surveys.entries(args.waypoint, include_retired=args.all)
    if not rows:
        print("no surveys stored" if args.all else "no usable surveys (use --all to include used-up ones)")
    for s in rows:
        deposits = ", ".join(f"{sym} {n}" for sym, n in deposit_counts(s.raw).most_common())
        print(
            f"{s.signature[:8]}  {s.waypoint:<12} {s.size:<8} {s.status:<9} expires {s.expiration:%m-%d %H:%M}Z"
            f"  by {s.surveyed_by or '?':<12} used {s.uses}x for {s.units_mined} units  [{deposits}]"
        )
    store.close()
    return 0


def cmd_prices(args: argparse.Namespace) -> int:
    store = Store(args.db)
    shown = 0
    for view in PriceCache(store.connection).views(datetime.now(timezone.utc)):
        if (args.waypoint and view.waypoint != args.waypoint) or view.age is None:
            continue
        for p in view.prices.values():
            if args.good and p.symbol != args.good:
                continue
            shown += 1
            print(
                f"{view.waypoint:<14} {p.symbol:<24} {p.type:<8} buy {p.purchase_price:>7}  sell {p.sell_price:>7}"
                f"  volume {p.trade_volume:>4}  {p.supply:<9} {view.age / 60:.0f} min ago by {view.priced_by or '?'}"
            )
    if not shown:
        print("no prices stored")
    store.close()
    return 0


def cmd_shipyards(args: argparse.Namespace) -> int:
    store = Store(args.db)
    shown = 0
    for view in ShipyardCache(store.connection).views(datetime.now(timezone.utc)):
        if args.waypoint and view.waypoint != args.waypoint:
            continue
        unpriced = sorted(view.types - set(view.prices))
        for ship_type in [*view.prices, *unpriced]:  # cheapest first, then those with no known price
            if args.type and ship_type != args.type:
                continue
            shown += 1
            line = f"{view.waypoint:<14} {ship_type:<24} "
            if ship_type in view.prices and view.age is not None:
                p = view.prices[ship_type]
                line += f"{p.price:>9} cr  {p.supply:<9} {view.age / 60:.0f} min ago by {view.priced_by or '?'}"
            else:
                line += "price not seen"
            print(line)
    if not shown:
        print("no shipyards stored")
    store.close()
    return 0


def cmd_map(args: argparse.Namespace) -> int:
    store = Store(args.db)
    starmap = StarMap(store.connection)
    now = datetime.now(timezone.utc)
    markets = {view.waypoint: view for view in PriceCache(store.connection).views(now)}
    shipyards = {view.waypoint: view for view in ShipyardCache(store.connection).views(now)}
    systems = [s for name, s in starmap.systems.items() if args.system in (None, name)]
    shown = 0
    if args.system is None and not (args.type or args.trait or args.imports or args.exports or args.uncharted):
        for s in systems:
            shown += 1
            uncharted = sum(not p.charted for p in s.places.values())
            links = ", ".join(system_of(gate) for gate in starmap.linked_gates(s.symbol))
            gate = "no gate" if s.gate is None else "gate unfinished" if s.gate.under_construction else "gate"
            print(
                f"{s.symbol:<10} {s.type:<13} ({s.x}, {s.y})  {len(s.places)} places, {uncharted} uncharted"
                f"  {'explored' if s.explored_ts else 'not explored'}  {gate}{' to ' + links if links else ''}"
            )
    else:
        for place in (p for s in systems for p in s.places.values()):
            market = markets.get(place.symbol)
            if (
                (args.type and place.type != args.type)
                or (args.trait and args.trait not in place.traits)
                or (args.uncharted and place.charted)
                or (args.imports and (market is None or args.imports not in market.imports))
                or (args.exports and (market is None or args.exports not in market.exports))
            ):
                continue
            shown += 1
            notes = [", ".join(sorted(place.traits))] if place.traits else []
            notes += ["uncharted"] if not place.charted else []
            notes += ["under construction"] if place.under_construction else []
            if market is not None:
                notes += [f"imports {', '.join(sorted(market.imports))}"] if market.imports else []
                notes += [f"exports {', '.join(sorted(market.exports))}"] if market.exports else []
            if place.symbol in shipyards:
                notes.append(f"sells {', '.join(sorted(shipyards[place.symbol].types))}")
            print(f"{place.symbol:<14} {place.type:<22} ({place.x}, {place.y})  {'; '.join(notes)}")
    if not shown:
        empty = "the map is empty; a ship with explore orders fills it"
        print("nothing on the map matches" if starmap.systems else empty)
    store.close()
    return 0


def cmd_contracts(args: argparse.Namespace) -> int:
    store = Store(args.db)
    book = ContractBook(store.connection)
    contracts = book.all()
    if not contracts:
        print("no contracts stored; a ship with contract orders stores the one it works on")
    for c in contracts:
        state = "complete" if c.fulfilled else "accepted" if c.accepted else "not accepted"
        pay, team = c.terms.payment, book.team(c.id, "")
        print(f"{c.id}  {c.type} for {c.faction_symbol}, {state}, deadline {c.terms.deadline:%b %d %H:%M} UTC")
        for d in c.terms.deliver:
            carried = team.others_aboard.get(d.trade_symbol, 0)
            print(
                f"  {d.trade_symbol} to {d.destination_symbol}: {d.units_fulfilled}/{d.units_required} delivered"
                + (f", {carried} on the way" if carried else "")
            )
        print(
            f"  pays {pay.on_accepted} + {pay.on_fulfilled} cr; spent {team.goods_cost} cr on goods"
            f" and {team.fuel_cost} cr on fuel so far"
        )
    store.close()
    return 0


async def preflight(scheduler: Scheduler, store: Store, starmap: StarMap) -> None:
    try:
        status = await scheduler.submit(endpoints.get_status())
    except TransportError as exc:
        raise SystemExit(f"Cannot reach the SpaceTraders API: {exc}") from exc
    reset_date = str(status.get("resetDate", ""))
    known = store.get_meta("reset_date")
    if known and reset_date and known != reset_date:
        log.warning("server reset detected (last reset was %s, now %s); old ships are gone", known, reset_date)
        # The new game has new markets and an empty fleet.
        PriceCache(store.connection).clear()
        CostBook(store.connection).clear()
        ContractBook(store.connection).clear()
        ShipyardCache(store.connection).clear()
        starmap.clear()
    if reset_date:
        store.set_meta("reset_date", reset_date)
    next_reset = (status.get("serverResets") or {}).get("next")
    try:
        player = await scheduler.submit(endpoints.get_player())
    except AuthError as exc:
        raise SystemExit(
            f"The token was refused ({exc.message}). After a server reset, register again on the SpaceTraders dashboard and update the token."
        ) from exc
    log.info(
        "player %s has %s credits and %s ships; next server reset %s",
        player.get("symbol"),
        player.get("credits"),
        player.get("shipCount"),
        next_reset,
    )


async def log_stats(scheduler: Scheduler, store: Store, interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        stats = scheduler.stats.as_dict()
        stats["queue"] = scheduler.queue_depth()
        stats["in_flight"] = scheduler.in_flight
        stats["burst_used"] = scheduler.burst_used
        log.info("scheduler stats", extra={"stats": stats})
        store.record_event(None, "scheduler_stats", stats)


async def run_bot(args: argparse.Namespace) -> int:
    token = load_token(args.token_file)
    transport = HttpTransport(token, base_url=args.base_url)
    store = Store(args.db)
    scheduler = Scheduler(transport, max_in_flight=args.max_in_flight)
    surveys = SurveyStore(store.connection)
    prices = PriceCache(store.connection)
    starmap = StarMap(store.connection)
    source = FileOrdersSource(args.orders, poll_interval=args.poll_interval)
    fleet = Fleet(source, scheduler, store, surveys, prices, starmap)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)

    sched_task = asyncio.create_task(scheduler.run(), name="scheduler")
    tasks: set[asyncio.Task[object]] = {sched_task}
    try:
        await preflight(scheduler, store, starmap)
        tasks.add(asyncio.create_task(fleet.run(), name="fleet"))
        tasks.add(asyncio.create_task(log_stats(scheduler, store, args.stats_interval), name="stats"))
        stop_task = asyncio.create_task(stop.wait(), name="stop")
        done, _ = await asyncio.wait(tasks | {stop_task}, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if task is not stop_task and task.exception() is not None:
                raise task.exception()  # type: ignore[misc]
        log.info("shutting down")
        return 0
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        await transport.aclose()
        store.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="spacetraders-agent", description=__doc__.splitlines()[0])
    parser.add_argument("--log-level", default="INFO")
    parser.add_argument("--plain-logs", action="store_true", help="human-readable logs instead of JSON lines")
    sub = parser.add_subparsers(dest="command", required=True)

    p_validate = sub.add_parser("validate", help="check ShipOrders files without calling the API")
    p_validate.add_argument("--orders", type=Path, default=Path("orders"))
    p_validate.set_defaults(func=cmd_validate)

    p_status = sub.add_parser("status", help="print each ship's last recorded status")
    p_status.add_argument("--db", type=Path, default=DEFAULT_DB)
    p_status.set_defaults(func=cmd_status)

    p_surveys = sub.add_parser("surveys", help="list stored surveys and how much they have yielded")
    p_surveys.add_argument("--db", type=Path, default=DEFAULT_DB)
    p_surveys.add_argument("--waypoint", help="only this asteroid")
    p_surveys.add_argument("--all", action="store_true", help="include expired, exhausted and rejected surveys")
    p_surveys.set_defaults(func=cmd_surveys)

    p_prices = sub.add_parser("prices", help="list the last known market prices, seen by any ship")
    p_prices.add_argument("--db", type=Path, default=DEFAULT_DB)
    p_prices.add_argument("--waypoint", help="only this market")
    p_prices.add_argument("--good", help="only this good, such as IRON")
    p_prices.set_defaults(func=cmd_prices)

    p_yards = sub.add_parser("shipyards", help="list the last known ship prices, seen by any ship")
    p_yards.add_argument("--db", type=Path, default=DEFAULT_DB)
    p_yards.add_argument("--waypoint", help="only this shipyard")
    p_yards.add_argument("--type", help="only this ship type, such as SHIP_PROBE")
    p_yards.set_defaults(func=cmd_shipyards)
    p_map = sub.add_parser("map", help="list the systems and places explorers have found")
    p_map.add_argument("system", nargs="?", help="only this system, such as X1-AB12")
    p_map.add_argument("--db", type=Path, default=DEFAULT_DB)
    p_map.add_argument("--type", help="only this type of place, such as GAS_GIANT")
    p_map.add_argument("--trait", help="only places with this trait, such as SHIPYARD")
    p_map.add_argument("--imports", metavar="GOOD", help="only markets that import this good")
    p_map.add_argument("--exports", metavar="GOOD", help="only markets that export this good")
    p_map.add_argument("--uncharted", action="store_true", help="only places nobody has charted")
    p_map.set_defaults(func=cmd_map)

    p_contracts = sub.add_parser("contracts", help="list the contracts our ships buy for, with progress and costs")
    p_contracts.add_argument("--db", type=Path, default=DEFAULT_DB)
    p_contracts.set_defaults(func=cmd_contracts)

    p_run = sub.add_parser("run", help="run the bot")
    p_run.add_argument("--orders", type=Path, default=Path("orders"))
    p_run.add_argument("--db", type=Path, default=DEFAULT_DB)
    p_run.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE)
    p_run.add_argument("--base-url", default=DEFAULT_BASE_URL)
    p_run.add_argument("--max-in-flight", type=int, default=4)
    p_run.add_argument("--poll-interval", type=float, default=2.0, help="seconds between orders directory checks")
    p_run.add_argument("--stats-interval", type=float, default=60.0)
    p_run.set_defaults(func=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(args.log_level, json_lines=not args.plain_logs)
    if args.command == "run":
        return asyncio.run(run_bot(args))
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
