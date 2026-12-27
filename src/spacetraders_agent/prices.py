"""Shared market price cache, kept in SQLite.

The game shows a market's prices only while one of our ships is there, so every
ship, whatever its orders, writes what it sees here and any ship can read it.
Only the latest observation of each market is kept, with the time it was made;
the reader decides how old is too old.

Which goods a market imports, exports and exchanges is visible from anywhere,
so a market can be listed here without any prices.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from spacetraders_agent.api.models import Market

SCHEMA = """
CREATE TABLE IF NOT EXISTS markets (
    waypoint  TEXT PRIMARY KEY,
    imports   TEXT NOT NULL,
    exports   TEXT NOT NULL,
    exchange  TEXT NOT NULL,
    priced_ts REAL,          -- when a ship of ours last saw the prices; NULL = never
    priced_by TEXT
);
CREATE TABLE IF NOT EXISTS market_prices (
    waypoint       TEXT NOT NULL,
    symbol         TEXT NOT NULL,
    type           TEXT NOT NULL,
    trade_volume   INTEGER NOT NULL,
    supply         TEXT NOT NULL,
    purchase_price INTEGER NOT NULL,   -- what we pay
    sell_price     INTEGER NOT NULL,   -- what we are paid
    PRIMARY KEY (waypoint, symbol)
);
"""


@dataclass(frozen=True)
class Price:
    symbol: str
    type: str  # EXPORT | IMPORT | EXCHANGE
    trade_volume: int  # most units one purchase or sale can move
    supply: str
    purchase_price: int
    sell_price: int


@dataclass(frozen=True)
class MarketView:
    """What we know about one market. ``prices`` can be old: check ``age``."""

    waypoint: str
    imports: frozenset[str] = frozenset()
    exports: frozenset[str] = frozenset()
    exchange: frozenset[str] = frozenset()
    prices: dict[str, Price] = field(default_factory=dict)
    age: float | None = None  # seconds since the prices were seen; None = never seen
    priced_by: str | None = None

    @property
    def goods(self) -> frozenset[str]:
        return self.imports | self.exports | self.exchange

    def is_fresh(self, max_age: float) -> bool:
        # A negative age means our clock moved back, so the age is unknown.
        return self.age is not None and 0 <= self.age <= max_age


@dataclass(frozen=True)
class MarketSummary:
    age: float | None  # seconds since a ship of ours saw the prices; None = never
    sells_fuel: bool


def view_of(market: Market) -> MarketView:
    """The view of a market whose response we just received."""
    prices = {
        g.symbol: Price(g.symbol, g.type, g.trade_volume, g.supply, g.purchase_price, g.sell_price)
        for g in market.trade_goods
    }

    def listed(refs: list[Any], kind: str) -> frozenset[str]:
        return frozenset(r.symbol for r in refs) | {p.symbol for p in prices.values() if p.type == kind}

    return MarketView(
        waypoint=market.symbol,
        imports=listed(market.imports, "IMPORT"),
        exports=listed(market.exports, "EXPORT"),
        exchange=listed(market.exchange, "EXCHANGE"),
        prices=prices,
        age=0.0 if prices else None,
    )


class PriceCache:
    """Latest known prices per market, shared by every ship and kept across restarts."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self._db = db
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)
        self._db.commit()

    # -- writes --------------------------------------------------------------

    def record(self, market: Market, now_wall: datetime, seen_by: str | None = None) -> MarketView:
        """Store a get-market response. Without prices, only the goods lists are updated."""
        view = view_of(market)
        lists = [json.dumps(sorted(goods)) for goods in (view.imports, view.exports, view.exchange)]
        with self._db:
            self._db.execute(
                """
                INSERT INTO markets (waypoint, imports, exports, exchange) VALUES (?, ?, ?, ?)
                ON CONFLICT(waypoint) DO UPDATE SET
                    imports = excluded.imports, exports = excluded.exports, exchange = excluded.exchange
                """,
                (view.waypoint, *lists),
            )
            if view.prices:
                self._db.execute(
                    "UPDATE markets SET priced_ts = ?, priced_by = ? WHERE waypoint = ?",
                    (now_wall.timestamp(), seen_by, view.waypoint),
                )
                self._db.execute("DELETE FROM market_prices WHERE waypoint = ?", (view.waypoint,))
                self._db.executemany(
                    "INSERT INTO market_prices VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [
                        (view.waypoint, p.symbol, p.type, p.trade_volume, p.supply, p.purchase_price, p.sell_price)
                        for p in view.prices.values()
                    ],
                )
        return view

    def record_trade(self, waypoint: str, transaction: dict[str, Any]) -> None:
        """Move a cached price to what a trade just got.

        A trade changes the market's price, and a ship may leave without
        reading the market again. The price it traded at is closer to the new
        one than the price from before.
        """
        column = {"PURCHASE": "purchase_price", "SELL": "sell_price"}.get(str(transaction.get("type")))
        price = transaction.get("pricePerUnit")
        if column is None or price is None:
            return
        with self._db:
            self._db.execute(
                f"UPDATE market_prices SET {column} = ? WHERE waypoint = ? AND symbol = ?",
                (int(price), waypoint, transaction.get("tradeSymbol")),
            )

    def clear(self) -> None:
        """Forget everything, for a server reset: the new game has new markets."""
        with self._db:
            self._db.execute("DELETE FROM market_prices")
            self._db.execute("DELETE FROM markets")

    # -- reads ---------------------------------------------------------------

    def view(self, waypoint: str, now_wall: datetime) -> MarketView | None:
        """What we know about a market, or None if no ship has ever looked it up."""
        row = self._db.execute("SELECT * FROM markets WHERE waypoint = ?", (waypoint,)).fetchone()
        return self._view(row, now_wall) if row is not None else None

    def views(self, now_wall: datetime) -> list[MarketView]:
        rows = self._db.execute("SELECT * FROM markets ORDER BY waypoint").fetchall()
        return [self._view(row, now_wall) for row in rows]

    def summaries(self, now_wall: datetime) -> dict[str, MarketSummary]:
        """Every known market with how old its prices are, without the prices themselves."""
        rows = self._db.execute("SELECT waypoint, priced_ts, imports, exports, exchange FROM markets")
        return {
            r["waypoint"]: MarketSummary(
                age=None if r["priced_ts"] is None else now_wall.timestamp() - r["priced_ts"],
                sells_fuel=any('"FUEL"' in r[column] for column in ("imports", "exports", "exchange")),
            )
            for r in rows
        }

    def _view(self, row: sqlite3.Row, now_wall: datetime) -> MarketView:
        prices = self._db.execute(
            "SELECT symbol, type, trade_volume, supply, purchase_price, sell_price FROM market_prices"
            " WHERE waypoint = ? ORDER BY symbol",
            (row["waypoint"],),
        )
        return MarketView(
            waypoint=row["waypoint"],
            imports=frozenset(json.loads(row["imports"])),
            exports=frozenset(json.loads(row["exports"])),
            exchange=frozenset(json.loads(row["exchange"])),
            prices={p["symbol"]: Price(**dict(p)) for p in prices},
            age=None if row["priced_ts"] is None else now_wall.timestamp() - row["priced_ts"],
            priced_by=row["priced_by"],
        )
