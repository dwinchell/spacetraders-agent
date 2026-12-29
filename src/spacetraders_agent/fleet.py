"""Fleet supervisor: keeps one behavior coroutine running per ShipOrders."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any, Callable

from spacetraders_agent.behaviors.contractor import Contractor
from spacetraders_agent.behaviors.explorer import Explorer
from spacetraders_agent.behaviors.hauler import Hauler
from spacetraders_agent.behaviors.merchant import Merchant
from spacetraders_agent.behaviors.miner import Miner
from spacetraders_agent.behaviors.parked import ParkedShip
from spacetraders_agent.contracts import ContractBook
from spacetraders_agent.loading import LoadingZone
from spacetraders_agent.orders.models import ShipOrders
from spacetraders_agent.orders.source import OrdersSource, Snapshot, handover_notes
from spacetraders_agent.starmap import StarMap

log = logging.getLogger(__name__)


class Fleet:
    def __init__(
        self,
        source: OrdersSource,
        scheduler: Any,
        store: Any,
        surveys: Any,
        prices: Any = None,
        starmap: StarMap | None = None,
        *,
        miner_factory: Callable[..., Any] = Miner,
        merchant_factory: Callable[..., Any] = Merchant,
        parked_factory: Callable[..., Any] = ParkedShip,
        explorer_factory: Callable[..., Any] = Explorer,
        contractor_factory: Callable[..., Any] = Contractor,
        hauler_factory: Callable[..., Any] = Hauler,
        restart_backoff: float = 60.0,
    ) -> None:
        self.source = source
        self.scheduler = scheduler
        self.store = store
        self.surveys = surveys
        self.prices = prices  # None = each behavior opens the cache in ``store`` itself
        self.starmap = starmap  # None = opened when the first explorer needs it
        self.miner_factory = miner_factory
        self.merchant_factory = merchant_factory
        self.parked_factory = parked_factory
        self.explorer_factory = explorer_factory
        self.contractor_factory = contractor_factory
        self.hauler_factory = hauler_factory
        self.zone = LoadingZone()  # where haulers and the ships that load them meet
        self.restart_backoff = restart_backoff
        self._running: dict[str, tuple[str, asyncio.Task[None]]] = {}

    @property
    def running_ships(self) -> dict[str, str]:
        """Ship symbol -> spec hash of the orders it is running."""
        return {ship: h for ship, (h, task) in self._running.items() if not task.done()}

    async def run(self) -> None:
        try:
            async for snapshot in self.source.watch():
                await self.reconcile(snapshot)
        finally:
            await self.stop_all()

    async def reconcile(self, snapshot: Snapshot) -> None:
        for ship in list(self._running):
            if ship not in snapshot:
                await self._stop(ship, "orders removed")
                self.store.set_status(ship, phase="Unmanaged", message="no orders for this ship")

        # A ship taken off a contract no longer brings the goods it had planned to.
        # A paused one still counts, because what it has aboard is paid for.
        ContractBook(self.store.connection).keep_only(
            {ship: o.spec.contract.contract_id for ship, o in snapshot.items() if o.spec.contract is not None}
        )

        for note in handover_notes(snapshot):
            log.warning(note)

        for ship, orders in snapshot.items():
            spec_hash = orders.spec_hash()
            current = self._running.get(ship)
            if orders.spec.paused:
                if current is not None:
                    await self._stop(ship, "paused")
                self.store.set_status(ship, phase="Paused", message="", observed_generation=spec_hash)
                continue
            if current is not None and current[0] == spec_hash and not current[1].done():
                continue
            if current is not None:
                # Safe at any point: the new behavior starts with a resync and
                # works from the ship's real state.
                await self._stop(ship, "orders changed")
            self._start(ship, orders, spec_hash)

    def _start(self, ship: str, orders: ShipOrders, spec_hash: str) -> None:
        log.info("starting %s for %s (generation %s)", orders.spec.roles, ship, spec_hash)
        task = asyncio.create_task(self._supervise(orders), name=f"{orders.spec.roles}-{ship}")
        self._running[ship] = (spec_hash, task)

    def _behavior(self, orders: ShipOrders) -> Any:
        if orders.spec.explore is not None:
            if self.starmap is None:  # one for all explorers: it keeps them out of each other's way
                self.starmap = StarMap(self.store.connection)
            return self.explorer_factory(orders, self.scheduler, self.store, self.prices, self.starmap)
        if orders.spec.trade is not None:
            return self.merchant_factory(orders, self.scheduler, self.store, self.prices)
        if orders.spec.park is not None:
            return self.parked_factory(orders, self.scheduler, self.store, self.prices)
        if orders.spec.contract is not None:
            return self.contractor_factory(orders, self.scheduler, self.store, self.prices)
        if orders.spec.haul is not None:
            return self.hauler_factory(orders, self.scheduler, self.store, self.prices, self.zone)
        return self.miner_factory(orders, self.scheduler, self.store, self.surveys, self.prices, self.zone)

    async def _supervise(self, orders: ShipOrders) -> None:
        ship = orders.spec.ship_symbol
        while True:
            try:
                behavior = self._behavior(orders)
                await behavior.run()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep other ships running
                log.exception("behavior for %s crashed; restarting in %.0fs", ship, self.restart_backoff)
                self.store.set_status(ship, phase="Error", message=f"crashed: {exc}")
                await asyncio.sleep(self.restart_backoff)

    async def _stop(self, ship: str, reason: str) -> None:
        entry = self._running.pop(ship, None)
        if entry is None:
            return
        log.info("stopping %s: %s", ship, reason)
        task = entry[1]
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def stop_all(self) -> None:
        for ship in list(self._running):
            await self._stop(ship, "shutting down")
