"""Where mining and siphoning ships find a hauler to load.

A hauler that is in orbit at its pickup waypoint opens a berth here. Ships that
gather at that waypoint claim the berth, transfer cargo with an API call, and
write down what the hauler received, because the game's response only shows the
hold of the ship that gave the cargo.

A berth takes one transfer at a time: two at once would both count on the same
free space, and the game refuses a second request that touches a ship while
another is running.

This lives in memory only. After a restart every ship reads its real state from
the game, and a hauler that is still at its waypoint opens a new berth.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field

from spacetraders_agent.api.errors import TaskExpired
from spacetraders_agent.api.models import Cargo, CargoItem


@dataclass
class Berth:
    """One hauler that is taking cargo aboard."""

    ship: str
    waypoint: str
    cargo: Cargo  # the hauler's own view of its hold; transfers update it in place
    goods: frozenset[str]  # what it takes; empty = everything
    busy: bool = False  # a transfer to it is running
    stale: bool = False  # a transfer ended in doubt: the hauler must read its hold again
    givers: set[str] = field(default_factory=set)  # ships that loaded it since it opened

    @property
    def room(self) -> int:
        return max(0, self.cargo.capacity - self.cargo.units)

    def takes(self, symbol: str) -> bool:
        return not self.goods or symbol in self.goods

    def _add(self, symbol: str, units: int, giver: str) -> None:
        for item in self.cargo.inventory:
            if item.symbol == symbol:
                item.units += units
                break
        else:
            self.cargo.inventory.append(CargoItem(symbol=symbol, units=units))
        self.cargo.units += units
        self.givers.add(giver)


class LoadingZone:
    """Every open berth, shared by all ships in the fleet."""

    def __init__(self) -> None:
        self._berths: dict[str, Berth] = {}
        self._changed = asyncio.Event()

    # -- the hauler's side ---------------------------------------------------

    def open(self, ship: str, waypoint: str, cargo: Cargo, goods: Iterable[str]) -> Berth:
        berth = Berth(ship, waypoint, cargo, frozenset(goods))
        self._berths[ship] = berth
        self._notify()
        return berth

    async def close(self, berth: Berth) -> None:
        """Take no more cargo, and wait for a transfer that is already running."""
        self.drop(berth)
        while berth.busy:
            await self.wait()

    def drop(self, berth: Berth) -> None:
        if self._berths.get(berth.ship) is berth:
            del self._berths[berth.ship]

    # -- the gathering ship's side -------------------------------------------

    def berths(self, waypoint: str) -> list[Berth]:
        """Haulers ready for a transfer now, the fullest first so that it can leave soonest."""
        ready = [b for b in self._berths.values() if b.waypoint == waypoint and not b.busy and not b.stale and b.room]
        return sorted(ready, key=lambda b: b.room)

    @contextlib.contextmanager
    def loading(self, hauler: str, symbol: str, units: int, giver: str) -> Iterator[Berth]:
        """Hold the hauler's berth for one transfer, and count the cargo if it succeeds."""
        berth = self._berths[hauler]
        assert not berth.busy
        berth.busy = True
        try:
            yield berth
        except TaskExpired:
            raise  # never sent
        except BaseException:
            # Refused, or the answer was lost: either way our picture of the
            # hauler may be wrong.
            berth.stale = True
            raise
        else:
            berth._add(symbol, units, giver)
        finally:
            berth.busy = False
            self._notify()

    # -- both ----------------------------------------------------------------

    async def wait(self, timeout: float | None = None) -> None:
        """Sleep until a berth opens or a transfer ends, or ``timeout`` seconds pass."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._changed.wait(), timeout)

    def _notify(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()
