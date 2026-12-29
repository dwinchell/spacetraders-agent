"""Where ShipOrders come from.

``FileOrdersSource`` reads one ShipOrders object per YAML file in a directory
and polls for changes. A ``K8sOrdersSource`` that watches the custom resource
will implement the same protocol later.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator, Protocol

import yaml
from pydantic import ValidationError

from spacetraders_agent.orders.models import ShipOrders

log = logging.getLogger(__name__)

Snapshot = dict[str, ShipOrders]  # keyed by ship symbol


class OrdersSource(Protocol):
    def watch(self) -> AsyncIterator[Snapshot]:
        """Yield the full set of orders now, then again whenever it changes."""
        ...


@dataclass
class LoadResult:
    orders: Snapshot = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)  # file name -> problem


def handover_notes(orders: Snapshot) -> list[str]:
    """Orders that are valid on their own but leave a hauler and the ships that load it apart."""
    haulers = [o.spec for o in orders.values() if o.spec.haul is not None]
    givers = [o.spec for o in orders.values() if o.spec.gather is not None and o.spec.gather.transfer_to_hauler]
    notes = []
    for spec in givers:
        here = [h.haul for h in haulers if h.haul and h.haul.waypoint == spec.work_waypoint]
        if not here:
            notes.append(
                f"{spec.ship_symbol} transfers its cargo to haulers at {spec.work_waypoint}, but no haul orders name"
                " that waypoint; it will stop when its hold is full"
            )
            continue
        assert spec.gather is not None
        if all(h.goods for h in here):
            left = [good for good in spec.gather.keep if not any(good in h.goods for h in here)]
            if left:
                notes.append(
                    f"{spec.ship_symbol} keeps {', '.join(left)}, which no hauler at {spec.work_waypoint} lists in goods"
                )
    for spec in haulers:
        if not any(g.work_waypoint == spec.work_waypoint for g in givers):
            notes.append(
                f"{spec.ship_symbol} loads at {spec.work_waypoint}, but no mine or siphon orders there set"
                " transferToHauler; it will wait for cargo"
            )
    return notes


def parse_orders_file(path: Path) -> ShipOrders:
    """Parse one file holding exactly one ShipOrders document."""
    with path.open("r", encoding="utf-8") as fh:
        docs = [doc for doc in yaml.safe_load_all(fh) if doc is not None]
    if len(docs) != 1:
        raise ValueError(f"expected exactly one ShipOrders document, found {len(docs)}")
    if not isinstance(docs[0], dict):
        raise ValueError("document is not a mapping")
    return ShipOrders.model_validate(docs[0])


class FileOrdersSource:
    def __init__(self, directory: str | Path, poll_interval: float = 2.0) -> None:
        self.directory = Path(directory)
        self.poll_interval = poll_interval
        self._last_good: dict[Path, ShipOrders] = {}

    def _files(self) -> list[Path]:
        if not self.directory.is_dir():
            return []
        return sorted(
            p for p in self.directory.iterdir() if p.is_file() and p.suffix in {".yaml", ".yml"}
        )

    def _fingerprint(self) -> tuple[tuple[str, int, int], ...]:
        prints = []
        for p in self._files():
            try:
                st = p.stat()
            except FileNotFoundError:
                continue
            prints.append((p.name, st.st_mtime_ns, st.st_size))
        return tuple(prints)

    def load(self) -> LoadResult:
        """Read every file. A bad file keeps its last good version, if any."""
        result = LoadResult()
        present: set[Path] = set()
        owner: dict[str, str] = {}
        for path in self._files():
            present.add(path)
            try:
                orders = parse_orders_file(path)
                self._last_good[path] = orders
            except (OSError, yaml.YAMLError, ValidationError, ValueError) as exc:
                result.errors[path.name] = str(exc)
                orders = self._last_good.get(path)
                if orders is None:
                    continue
                log.warning("using last valid version of %s", path.name)
            ship = orders.spec.ship_symbol
            if ship in owner:
                result.errors[path.name] = f"ship {ship} is already ordered by {owner[ship]}; ignoring this file"
                continue
            owner[ship] = path.name
            result.orders[ship] = orders
        for gone in set(self._last_good) - present:
            del self._last_good[gone]
        return result

    async def watch(self) -> AsyncIterator[Snapshot]:
        fingerprint = self._fingerprint()
        result = self.load()
        self._log_errors(result)
        last_hashes = {s: o.spec_hash() for s, o in result.orders.items()}
        yield result.orders
        while True:
            await asyncio.sleep(self.poll_interval)
            current = self._fingerprint()
            if current == fingerprint:
                continue
            fingerprint = current
            result = self.load()
            self._log_errors(result)
            hashes = {s: o.spec_hash() for s, o in result.orders.items()}
            if hashes != last_hashes:
                last_hashes = hashes
                log.info("orders changed: %s", sorted(hashes))
                yield result.orders

    @staticmethod
    def _log_errors(result: LoadResult) -> None:
        for name, problem in result.errors.items():
            log.error("invalid orders file %s: %s", name, problem)
