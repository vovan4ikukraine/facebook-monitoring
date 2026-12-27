from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from fbscan.config import Config
from fbscan.filters import Card, price_drop_reopen
from fbscan.util import iso, parse_iso

DROP_STATUSES = ("sent", "ai_rejected", "ai_passed")


@dataclass
class Listing:
    item_id: str
    url: str
    title: str
    first_price: float | None
    last_price: float | None
    last_seen_price: float | None
    last_opened_price: float | None
    queued_at: str | None
    status: str
    distance_miles: float | None
    telegram_message_id: int | None
    user_label: str
    reject_reason: str | None
    cooldown_until: str | None
    created_at: str
    updated_at: str


@dataclass
class EvaluationRow:
    id: int
    item_id: str
    model: str
    raw_json: str
    net_profit: float | None
    passed_post_filter: bool
    reject_reason: str | None
    created_at: str


@dataclass
class SightingResult:
    item_id: str
    status: str
    is_new: bool


@dataclass
class Trade:
    id: int
    item_id: str | None
    title: str
    buy_price: float | None
    sell_price: float | None
    bought_at: str | None
    sold_at: str | None
    created_at: str
    updated_at: str


_TRADE_COLUMNS = {
    "item_id",
    "title",
    "buy_price",
    "sell_price",
    "bought_at",
    "sold_at",
    "updated_at",
}


@dataclass
class OpenPlan:
    listing: Listing
    is_price_drop: bool


class Database:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._migrate()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _migrate(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS listings (
                item_id TEXT PRIMARY KEY,
                url TEXT,
                title TEXT,
                first_price REAL,
                last_price REAL,
                last_seen_price REAL,
                last_opened_price REAL,
                queued_at TEXT,
                status TEXT NOT NULL,
                distance_miles REAL,
                telegram_message_id INTEGER,
                user_label TEXT NOT NULL DEFAULT '',
                reject_reason TEXT,
                cooldown_until TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_listings_status_queue
                ON listings(status, queued_at);
            CREATE TABLE IF NOT EXISTS evaluations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id TEXT NOT NULL,
                model TEXT,
                raw_json TEXT,
                net_profit REAL,
                passed_post_filter INTEGER NOT NULL,
                reject_reason TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_evaluations_item
                ON evaluations(item_id, id);
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                detail TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cycle_stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                seen INTEGER NOT NULL DEFAULT 0,
                filtered INTEGER NOT NULL DEFAULT 0,
                opened INTEGER NOT NULL DEFAULT 0,
                sent INTEGER NOT NULL DEFAULT 0,
                new_ids INTEGER NOT NULL DEFAULT 0,
                queue_depth INTEGER NOT NULL DEFAULT 0,
                note TEXT
            );
            CREATE TABLE IF NOT EXISTS state (
                key TEXT PRIMARY KEY,
                value TEXT
            );
            CREATE TABLE IF NOT EXISTS location_distances (
                location_key TEXT PRIMARY KEY,
                distance_miles REAL NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS processed_telegram_updates (
                update_id INTEGER PRIMARY KEY,
                processed_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id TEXT,
                title TEXT NOT NULL,
                buy_price REAL,
                sell_price REAL,
                bought_at TEXT,
                sold_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_trades_item ON trades(item_id, id);
            CREATE INDEX IF NOT EXISTS idx_trades_sold ON trades(sold_at, id);
            """
        )
        self._conn.commit()

    def get_state(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        if row is None or row["value"] is None:
            return default
        return str(row["value"])

    def get_location_distance(self, location_key: str) -> float | None:
        key = " ".join(location_key.casefold().split())
        if not key:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT distance_miles FROM location_distances WHERE location_key = ?", (key,)
            ).fetchone()
        return float(row["distance_miles"]) if row is not None else None

    def cache_location_distance(self, location_key: str, distance_miles: float, now: datetime) -> None:
        key = " ".join(location_key.casefold().split())
        if not key or not 0 <= distance_miles <= 300:
            return
        with self._lock:
            self._conn.execute(
                "INSERT INTO location_distances(location_key, distance_miles, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(location_key) DO UPDATE SET distance_miles = excluded.distance_miles, "
                "updated_at = excluded.updated_at",
                (key, float(distance_miles), iso(now)),
            )
            self._conn.commit()

    def claim_telegram_update(self, update_id: int) -> bool:
        """Atomically claim an update so a replay after restart cannot repeat a command."""
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO processed_telegram_updates(update_id, processed_at) VALUES (?, ?)",
                (int(update_id), iso(datetime.now().astimezone())),
            )
            self._conn.commit()
            return cur.rowcount == 1

    def set_state(self, key: str, value: str | None) -> None:
        with self._lock:
            if value is None:
                self._conn.execute("DELETE FROM state WHERE key = ?", (key,))
            else:
                self._conn.execute(
                    "INSERT INTO state(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )
            self._conn.commit()

    def needs_setup(self) -> bool:
        value = self.get_state("needs_setup")
        if value is None:
            return True
        return value == "1"

    def set_needs_setup(self, flag: bool) -> None:
        self.set_state("needs_setup", "1" if flag else "0")

    def paused_until(self) -> datetime | None:
        return parse_iso(self.get_state("paused_until"))

    def set_paused_until(self, moment: datetime | None) -> None:
        self.set_state("paused_until", iso(moment) if moment else None)

    def has_listing(self, item_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM listings WHERE item_id = ?", (item_id,)
            ).fetchone()
        return row is not None

    def get_listing(self, item_id: str) -> Listing | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM listings WHERE item_id = ?", (item_id,)
            ).fetchone()
        return _listing(row) if row else None

    def upsert_sighting(self, card: Card, reject_reason: str | None, now: datetime) -> SightingResult:
        now_s = iso(now)
        price = card.price.value if card.price.ok else None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM listings WHERE item_id = ?", (card.item_id,)
            ).fetchone()
            if row is None:
                status = "rejected_card" if reject_reason else "queued"
                self._conn.execute(
                    """
                    INSERT INTO listings (
                        item_id, url, title, first_price, last_price, last_seen_price,
                        last_opened_price, queued_at, status, distance_miles,
                        telegram_message_id, user_label, reject_reason, cooldown_until,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, NULL, '', ?, NULL, ?, ?)
                    """,
                    (
                        card.item_id,
                        card.url,
                        card.title.strip(),
                        price,
                        price,
                        price,
                        now_s if status == "queued" else None,
                        status,
                        card.distance_miles,
                        reject_reason,
                        now_s,
                        now_s,
                    ),
                )
                self._conn.commit()
                return SightingResult(card.item_id, status, True)

            fields: dict[str, object] = {"updated_at": now_s, "url": card.url}
            if len(card.title.strip()) >= 8:
                fields["title"] = card.title.strip()
            if card.distance_miles is not None:
                fields["distance_miles"] = card.distance_miles
            if price is not None:
                if row["first_price"] is None:
                    fields["first_price"] = price
                previous = row["last_seen_price"]
                if previous is None:
                    fields["last_seen_price"] = price
                    fields["last_price"] = price
                elif abs(price - previous) >= 0.01:
                    fields["last_price"] = previous
                    fields["last_seen_price"] = price

            status = row["status"]
            reason = row["reject_reason"]
            if card.pending_or_sold:
                status = "rejected_card"
                reason = "pending_or_sold"
            elif reject_reason is None:
                if status in (None, "", "rejected_card"):
                    status = "queued"
                    fields["queued_at"] = now_s
                    reason = None
                elif (
                    status == "rejected_detail"
                    and reason == "price_range"
                    and price is not None
                    and row["last_opened_price"] is not None
                    and abs(price - row["last_opened_price"]) >= 0.01
                ):
                    status = "queued"
                    fields["queued_at"] = now_s
                    reason = None
            elif status in (None, "", "queued", "rejected_card") and reject_reason != "price_unparsed":
                status = "rejected_card"
                reason = reject_reason
            fields["status"] = status
            fields["reject_reason"] = reason
            self._write(card.item_id, fields)
            self._conn.commit()
            return SightingResult(card.item_id, str(status), False)

    def open_plans(self, now: datetime, cfg: Config, limit: int) -> list[OpenPlan]:
        now_s = iso(now)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM listings
                WHERE status IN ('queued', 'sent', 'ai_rejected', 'ai_passed')
                  AND (cooldown_until IS NULL OR cooldown_until <= ?)
                """,
                (now_s,),
            ).fetchall()
        drops: list[Listing] = []
        queued: list[Listing] = []
        for row in rows:
            listing = _listing(row)
            if listing.status == "queued":
                queued.append(listing)
            elif listing.status in DROP_STATUSES and price_drop_reopen(
                listing.last_opened_price,
                listing.last_seen_price,
                cfg.reeval_drop_pct,
                cfg.reeval_drop_gbp,
            ):
                drops.append(listing)
        drops.sort(
            key=lambda item: (item.last_opened_price or 0) - (item.last_seen_price or 0),
            reverse=True,
        )
        queued.sort(key=lambda item: item.queued_at or "")
        plans = [OpenPlan(item, True) for item in drops]
        seen = {plan.listing.item_id for plan in plans}
        for item in queued:
            if item.item_id in seen:
                continue
            plans.append(OpenPlan(item, False))
        if limit < 0:
            return plans
        return plans[:limit]

    def count_open_candidates(self, now: datetime, cfg: Config) -> int:
        return len(self.open_plans(now, cfg, limit=-1))

    def pending_sends(self, now: datetime) -> list[Listing]:
        now_s = iso(now)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM listings
                WHERE status = 'ai_passed'
                  AND (cooldown_until IS NULL OR cooldown_until <= ?)
                ORDER BY updated_at ASC
                """,
                (now_s,),
            ).fetchall()
        return [_listing(row) for row in rows]

    def mark_rejected_detail(
        self,
        item_id: str,
        reason: str,
        price: float | None,
        distance: float | None,
        now: datetime,
    ) -> None:
        fields: dict[str, object] = {
            "status": "rejected_detail",
            "reject_reason": reason,
            "updated_at": iso(now),
            "cooldown_until": None,
        }
        if price is not None:
            fields["last_opened_price"] = price
            fields["last_seen_price"] = price
        if distance is not None:
            fields["distance_miles"] = distance
        with self._lock:
            self._write(item_id, fields)
            self._conn.commit()

    def mark_ai(
        self,
        item_id: str,
        status: str,
        price: float | None,
        distance: float | None,
        now: datetime,
        *,
        reject_reason: str | None,
    ) -> None:
        fields: dict[str, object] = {
            "status": status,
            "reject_reason": reject_reason,
            "updated_at": iso(now),
            "cooldown_until": None,
        }
        if price is not None:
            fields["last_opened_price"] = price
            fields["last_seen_price"] = price
        if distance is not None:
            fields["distance_miles"] = distance
        with self._lock:
            self._write(item_id, fields)
            self._conn.commit()

    def mark_sent(self, item_id: str, message_id: int, now: datetime) -> None:
        with self._lock:
            self._write(
                item_id,
                {
                    "status": "sent",
                    "telegram_message_id": message_id,
                    "updated_at": iso(now),
                    "reject_reason": None,
                },
            )
            self._conn.commit()

    def mark_model_failure(self, item_id: str, until: datetime, *, requeue: bool) -> None:
        now_s = iso(until)
        fields: dict[str, object] = {
            "cooldown_until": now_s,
            "updated_at": iso(datetime.now().astimezone()),
        }
        if requeue:
            fields["queued_at"] = fields["updated_at"]
        with self._lock:
            self._write(item_id, fields)
            self._conn.commit()

    def set_user_label(self, item_id: str, label: str) -> bool:
        if label not in {"junk", "taken"}:
            return False
        with self._lock:
            cur = self._conn.execute(
                "UPDATE listings SET user_label = ?, updated_at = ? WHERE item_id = ?",
                (label, iso(datetime.now().astimezone()), item_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def add_trade(
        self,
        *,
        item_id: str | None,
        title: str,
        buy_price: float | None,
        sell_price: float | None,
        bought_at: str | None,
        sold_at: str | None,
        now: datetime,
    ) -> int:
        now_s = iso(now)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO trades (
                    item_id, title, buy_price, sell_price, bought_at, sold_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (item_id, title, buy_price, sell_price, bought_at, sold_at, now_s, now_s),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def update_trade(self, trade_id: int, fields: dict[str, object]) -> bool:
        unknown = set(fields) - _TRADE_COLUMNS
        if unknown:
            raise ValueError(f"unknown trade fields: {sorted(unknown)}")
        if not fields:
            return False
        keys = list(fields)
        sets = ", ".join(f"{key} = ?" for key in keys)
        values = [fields[key] for key in keys]
        values.append(trade_id)
        with self._lock:
            cur = self._conn.execute(f"UPDATE trades SET {sets} WHERE id = ?", values)
            self._conn.commit()
            return cur.rowcount > 0

    def get_trade(self, trade_id: int) -> Trade | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM trades WHERE id = ?", (trade_id,)).fetchone()
        return _trade(row) if row else None

    def find_open_by_item(self, item_id: str) -> Trade | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM trades
                WHERE item_id = ? AND sell_price IS NULL
                ORDER BY id DESC
                LIMIT 1
                """,
                (item_id,),
            ).fetchone()
        return _trade(row) if row else None

    def open_trades(self) -> list[Trade]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM trades WHERE sell_price IS NULL ORDER BY id ASC"
            ).fetchall()
        return [_trade(row) for row in rows]

    def recent_closed(self, limit: int = 40) -> list[Trade]:
        capped = max(1, min(int(limit), 100))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM trades
                WHERE sell_price IS NOT NULL AND buy_price IS NOT NULL
                ORDER BY sold_at DESC, id DESC
                LIMIT ?
                """,
                (capped,),
            ).fetchall()
        return [_trade(row) for row in rows]

    def delete_open_trade(self, trade_id: int) -> Trade | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM trades WHERE id = ? AND sell_price IS NULL",
                (trade_id,),
            ).fetchone()
            if row is None:
                return None
            trade = _trade(row)
            self._conn.execute("DELETE FROM trades WHERE id = ?", (trade_id,))
            self._conn.commit()
            return trade

    def trade_totals(self) -> tuple[int, int, float]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    SUM(CASE WHEN sell_price IS NULL THEN 1 ELSE 0 END) AS holding,
                    SUM(CASE WHEN sell_price IS NOT NULL AND buy_price IS NOT NULL THEN 1 ELSE 0 END) AS closed,
                    COALESCE(SUM(
                        CASE
                            WHEN sell_price IS NOT NULL AND buy_price IS NOT NULL
                            THEN sell_price - buy_price
                            ELSE 0
                        END
                    ), 0) AS cash
                FROM trades
                """
            ).fetchone()
        return int(row["holding"] or 0), int(row["closed"] or 0), float(row["cash"] or 0)

    def closed_stats(self) -> tuple[int, float]:
        _holding, closed, cash = self.trade_totals()
        return closed, cash

    def closed_between(self, start_iso: str, end_iso: str) -> tuple[int, float]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS n, COALESCE(SUM(sell_price - buy_price), 0) AS cash
                FROM trades
                WHERE sold_at >= ? AND sold_at < ?
                  AND buy_price IS NOT NULL AND sell_price IS NOT NULL
                """,
                (start_iso, end_iso),
            ).fetchone()
        return int(row["n"] or 0), float(row["cash"] or 0)

    def listing_by_telegram(self, message_id: int) -> Listing | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM listings WHERE telegram_message_id = ?",
                (message_id,),
            ).fetchone()
        return _listing(row) if row else None

    def add_evaluation(
        self,
        item_id: str,
        model: str,
        raw_json: str,
        net_profit: float | None,
        passed: bool,
        reject_reason: str | None,
        now: datetime,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO evaluations (
                    item_id, model, raw_json, net_profit, passed_post_filter, reject_reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id,
                    model,
                    raw_json,
                    net_profit,
                    1 if passed else 0,
                    reject_reason,
                    iso(now),
                ),
            )
            self._conn.commit()

    def last_evaluation(self, item_id: str) -> EvaluationRow | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM evaluations
                WHERE item_id = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (item_id,),
            ).fetchone()
        if row is None:
            return None
        return EvaluationRow(
            id=row["id"],
            item_id=row["item_id"],
            model=row["model"] or "",
            raw_json=row["raw_json"] or "",
            net_profit=row["net_profit"],
            passed_post_filter=bool(row["passed_post_filter"]),
            reject_reason=row["reject_reason"],
            created_at=row["created_at"],
        )

    def add_event(self, kind: str, detail: str, now: datetime) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO events(kind, detail, created_at) VALUES (?, ?, ?)",
                (kind, detail[:2000], iso(now)),
            )
            self._conn.commit()

    def add_cycle(
        self,
        started: datetime,
        finished: datetime,
        *,
        seen: int,
        filtered: int,
        opened: int,
        sent: int,
        new_ids: int,
        queue_depth: int,
        note: str,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cycle_stats (
                    started_at, finished_at, seen, filtered, opened, sent, new_ids, queue_depth, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    iso(started),
                    iso(finished),
                    seen,
                    filtered,
                    opened,
                    sent,
                    new_ids,
                    queue_depth,
                    note,
                ),
            )
            self._conn.commit()

    def day_totals(self, start_iso: str, end_iso: str) -> dict[str, int]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COALESCE(SUM(seen), 0) AS seen,
                    COALESCE(SUM(filtered), 0) AS filtered,
                    COALESCE(SUM(opened), 0) AS opened,
                    COALESCE(SUM(sent), 0) AS sent
                FROM cycle_stats
                WHERE started_at >= ? AND started_at < ?
                """,
                (start_iso, end_iso),
            ).fetchone()
        return {
            "seen": int(row["seen"]),
            "filtered": int(row["filtered"]),
            "opened": int(row["opened"]),
            "sent": int(row["sent"]),
        }

    def queue_stats(self, now: datetime) -> tuple[int, float | None]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS depth, MIN(queued_at) AS oldest
                FROM listings
                WHERE status = 'queued'
                """
            ).fetchone()
        depth = int(row["depth"])
        oldest = parse_iso(row["oldest"])
        if depth == 0 or oldest is None:
            return depth, None
        return depth, max(0.0, (now - oldest).total_seconds())

    def last_cycle(self) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(
                """
                SELECT * FROM cycle_stats
                WHERE COALESCE(note, '') != 'flush'
                ORDER BY id DESC
                LIMIT 1
                """
            ).fetchone()

    def _write(self, item_id: str, fields: dict[str, object]) -> None:
        keys = list(fields)
        sets = ", ".join(f"{key} = ?" for key in keys)
        values = [fields[key] for key in keys]
        values.append(item_id)
        self._conn.execute(f"UPDATE listings SET {sets} WHERE item_id = ?", values)


def _listing(row: sqlite3.Row) -> Listing:
    return Listing(
        item_id=row["item_id"],
        url=row["url"] or "",
        title=row["title"] or "",
        first_price=row["first_price"],
        last_price=row["last_price"],
        last_seen_price=row["last_seen_price"],
        last_opened_price=row["last_opened_price"],
        queued_at=row["queued_at"],
        status=row["status"],
        distance_miles=row["distance_miles"],
        telegram_message_id=row["telegram_message_id"],
        user_label=row["user_label"] or "",
        reject_reason=row["reject_reason"],
        cooldown_until=row["cooldown_until"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _trade(row: sqlite3.Row) -> Trade:
    return Trade(
        id=row["id"],
        item_id=row["item_id"],
        title=row["title"] or "",
        buy_price=row["buy_price"],
        sell_price=row["sell_price"],
        bought_at=row["bought_at"],
        sold_at=row["sold_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )
