import json
import os
import re
import sqlite3
import stat
from collections import defaultdict
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from romper.usage import quota
from romper.usage.model import (
    AGENTS,
    COUNT_FIELDS,
    Batch,
    Counts,
    Quota,
    QuotaWindow,
    iso,
    parse_time,
    utc_now,
)
from romper.usage.prices import PriceTable

DATABASE = Path("/var/lib/romper/usage/usage.sqlite3")
MACHINE = re.compile(r"(?:host|sync-[a-zA-Z0-9][a-zA-Z0-9_-]{0,63})")
SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    machine TEXT NOT NULL, agent TEXT NOT NULL, event_id TEXT NOT NULL,
    model TEXT NOT NULL, timestamp TEXT,
    input INTEGER NOT NULL, output INTEGER NOT NULL,
    cache_read INTEGER NOT NULL, cache_write INTEGER NOT NULL,
    observed_at TEXT NOT NULL, conflict_at TEXT,
    PRIMARY KEY(machine, agent, event_id)
);
CREATE INDEX IF NOT EXISTS events_time ON events(timestamp, machine, agent, model);
CREATE TABLE IF NOT EXISTS coverage (
    machine TEXT NOT NULL, agent TEXT NOT NULL, status TEXT NOT NULL,
    reason TEXT NOT NULL, observed_at TEXT NOT NULL,
    PRIMARY KEY(machine, agent)
);
CREATE TABLE IF NOT EXISTS quotas (
    machine TEXT NOT NULL, agent TEXT NOT NULL, data TEXT NOT NULL,
    observed_at TEXT NOT NULL, PRIMARY KEY(machine, agent)
);
CREATE TABLE IF NOT EXISTS plans (
    agent TEXT PRIMARY KEY, monthly_usd TEXT NOT NULL
);
"""


def _quota_data(value: Quota) -> dict:
    return {
        "agent": value.agent,
        "status": value.status,
        "source": value.source,
        "observed_at": iso(value.observed_at),
        "reason": value.reason,
        "windows": [
            {
                "name": window.name,
                "used_percent": window.used_percent,
                "resets_at": iso(window.resets_at),
            }
            for window in value.windows
        ],
    }


def _quota_value(data: dict) -> Quota:
    return Quota(
        data["agent"],
        data["status"],
        data["source"],
        parse_time(data["observed_at"]),
        tuple(
            QuotaWindow(
                item["name"], item["used_percent"], parse_time(item["resets_at"])
            )
            for item in data["windows"]
        ),
        data["reason"],
    )


def _month(now: datetime) -> tuple[datetime, datetime]:
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (
        start.replace(year=start.year + 1, month=1)
        if start.month == 12
        else start.replace(month=start.month + 1)
    )
    return start, end


def _boundary(value: str | None, default: datetime) -> datetime:
    if value is None:
        return default
    if len(value) == 10:
        return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)
    try:
        return parse_time(value)
    except OverflowError as error:
        raise ValueError("report boundary is out of range") from error


def _zero() -> dict:
    return dict.fromkeys(COUNT_FIELDS, 0) | {
        "priced_usd": Decimal(0),
        "unpriced": False,
    }


def _add(total: dict, row: dict) -> None:
    for field in COUNT_FIELDS:
        total[field] += row[field]
    if row["cost"] is None:
        total["unpriced"] = total["unpriced"] or any(
            row[field] for field in COUNT_FIELDS
        )
    else:
        total["priced_usd"] += Decimal(row["cost"])


def _money(total: dict, complete: bool = True) -> dict:
    return total | {
        "priced_usd": str(total["priced_usd"]),
        "cost_usd": str(total["priced_usd"])
        if complete and not total["unpriced"]
        else None,
    }


def _priced(row: sqlite3.Row, prices: PriceTable) -> dict:
    result = dict(row)
    result["cost"] = (
        prices.price(
            result["model"], Counts(*(result[field] for field in COUNT_FIELDS))
        )
        if result["timestamp"] is not None
        else None
    )
    return result


class Ledger:
    def __init__(self, path: Path = DATABASE, *, read_only: bool = False):
        self.path = Path(path)
        self.read_only = read_only
        self.prices = PriceTable()

    @contextmanager
    def _connection(self, *, write: bool = False):
        if write and self.read_only:
            raise ValueError("ledger is read-only")
        if self.path.is_symlink():
            raise ValueError("ledger cannot be a symbolic link")
        if write:
            self.path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
            # Never open the ledger path here: closing any descriptor on it
            # drops the locks of this process's live connections (#79). A new
            # ledger is created under a name no other writer can guess and
            # published with a link, so the only descriptor ever opened on the
            # path is SQLite's. An existing ledger wins the link.
            staged = self.path.with_name(
                f".{self.path.name}.{os.getpid()}.{os.urandom(8).hex()}"
            )
            os.close(os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o640))
            try:
                with suppress(FileExistsError):
                    os.link(staged, self.path)
            finally:
                os.unlink(staged)
            info = os.lstat(self.path)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
                raise ValueError("ledger must be owned by its writer")
            os.chmod(self.path, 0o640, follow_symlinks=False)
            connection = sqlite3.connect(self.path, timeout=10)
        else:
            connection = sqlite3.connect(
                self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10
            )
            connection.execute("PRAGMA query_only=ON")
        connection.row_factory = sqlite3.Row
        try:
            if write:
                connection.executescript(SCHEMA)
                connection.execute("BEGIN IMMEDIATE")
                columns = {
                    row["name"]
                    for row in connection.execute("PRAGMA table_info(events)")
                }
                if "conflict_at" not in columns:
                    connection.execute("ALTER TABLE events ADD COLUMN conflict_at TEXT")
                    connection.execute(
                        """UPDATE events SET conflict_at=(
                        SELECT observed_at FROM coverage
                        WHERE coverage.machine=events.machine AND coverage.agent=events.agent
                        AND reason='conflicting-accounting-records')"""
                    )
            else:
                connection.execute("BEGIN")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def ingest(self, machine: str, batch: Batch) -> dict:
        if not MACHINE.fullmatch(machine):
            raise ValueError("invalid machine identity")
        outcome = {"inserted": 0, "updated": 0, "unchanged": 0}
        with self._connection(write=True) as connection:
            for record in batch.records:
                key = (machine, record.agent, record.event_id)
                old = connection.execute(
                    "SELECT * FROM events WHERE machine=? AND agent=? AND event_id=?",
                    key,
                ).fetchone()
                timestamp = (
                    iso(record.timestamp) if record.timestamp is not None else None
                )
                counts = record.counts.values()
                if old is not None:
                    if record.observed_at < parse_time(old["observed_at"]):
                        outcome["unchanged"] += 1
                        continue
                    previous = tuple(old[field] for field in COUNT_FIELDS)
                    same_time = old["timestamp"] == timestamp
                    if (
                        record.agent == "claude"
                        and old["timestamp"] is not None
                        and timestamp is not None
                    ):
                        timestamp = min(old["timestamp"], timestamp)
                        same_time = True
                    if old["model"] != record.model or not same_time:
                        connection.execute(
                            "UPDATE events SET conflict_at=max(coalesce(conflict_at,?),?) WHERE machine=? AND agent=? AND event_id=?",
                            (iso(record.observed_at), iso(record.observed_at), *key),
                        )
                        outcome["unchanged"] += 1
                        continue
                    if counts == previous and timestamp == old["timestamp"]:
                        if record.observed_at > parse_time(old["observed_at"]):
                            connection.execute(
                                """UPDATE events SET observed_at=?,
                                conflict_at=CASE WHEN conflict_at<? THEN NULL ELSE conflict_at END
                                WHERE machine=? AND agent=? AND event_id=?""",
                                (
                                    iso(record.observed_at),
                                    iso(record.observed_at),
                                    *key,
                                ),
                            )
                        outcome["unchanged"] += 1
                        continue
                    if not all(
                        new >= prior
                        for prior, new in zip(previous, counts, strict=True)
                    ):
                        if not all(
                            prior >= new
                            for prior, new in zip(previous, counts, strict=True)
                        ):
                            connection.execute(
                                "UPDATE events SET conflict_at=max(coalesce(conflict_at,?),?) WHERE machine=? AND agent=? AND event_id=?",
                                (
                                    iso(record.observed_at),
                                    iso(record.observed_at),
                                    *key,
                                ),
                            )
                        outcome["unchanged"] += 1
                        continue
                    outcome["updated"] += 1
                else:
                    outcome["inserted"] += 1
                connection.execute(
                    """INSERT INTO events (
                    machine,agent,event_id,model,timestamp,input,output,
                    cache_read,cache_write,observed_at) VALUES (?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(machine,agent,event_id) DO UPDATE SET
                    timestamp=excluded.timestamp,input=excluded.input,output=excluded.output,
                    cache_read=excluded.cache_read,cache_write=excluded.cache_write,
                    observed_at=excluded.observed_at,
                    conflict_at=CASE WHEN events.conflict_at<excluded.observed_at
                    THEN NULL ELSE events.conflict_at END""",
                    (
                        *key,
                        record.model,
                        timestamp,
                        *counts,
                        iso(record.observed_at),
                    ),
                )
            conflicts = {
                row["agent"]
                for row in connection.execute(
                    "SELECT DISTINCT agent FROM events WHERE machine=? AND conflict_at IS NOT NULL",
                    (machine,),
                )
            }
            for status in batch.coverage:
                old = connection.execute(
                    "SELECT observed_at FROM coverage WHERE machine=? AND agent=?",
                    (machine, status.agent),
                ).fetchone()
                if old is None or status.observed_at >= parse_time(old["observed_at"]):
                    partial = status.agent in conflicts
                    connection.execute(
                        "INSERT OR REPLACE INTO coverage VALUES (?,?,?,?,?)",
                        (
                            machine,
                            status.agent,
                            "partial" if partial else status.status,
                            "conflicting-accounting-records"
                            if partial
                            else status.reason,
                            iso(status.observed_at),
                        ),
                    )
            for agent in conflicts:
                connection.execute(
                    "UPDATE coverage SET status='partial',reason='conflicting-accounting-records' WHERE machine=? AND agent=?",
                    (machine, agent),
                )
            for value in batch.quotas:
                old = connection.execute(
                    "SELECT observed_at FROM quotas WHERE machine=? AND agent=?",
                    (machine, value.agent),
                ).fetchone()
                if old is None or value.observed_at >= parse_time(old["observed_at"]):
                    connection.execute(
                        "INSERT OR REPLACE INTO quotas VALUES (?,?,?,?)",
                        (
                            machine,
                            value.agent,
                            json.dumps(_quota_data(value), separators=(",", ":")),
                            iso(value.observed_at),
                        ),
                    )
        return outcome

    def refresh(self, home: Path, *, now: datetime | None = None) -> dict:
        from romper.usage.parsers import collect

        return self.ingest("host", collect(home, now=now))

    def set_plan(self, agent: str, monthly_usd: Decimal) -> None:
        if (
            agent not in AGENTS
            or not monthly_usd.is_finite()
            or monthly_usd < 0
            or monthly_usd > 1000000
        ):
            raise ValueError("invalid plan price")
        with self._connection(write=True) as connection:
            connection.execute(
                "INSERT OR REPLACE INTO plans VALUES (?,?)", (agent, str(monthly_usd))
            )

    def report(
        self,
        *,
        period: str = "day",
        start: str | None = None,
        end: str | None = None,
        machine: str | None = None,
        agent: str | None = None,
        model: str | None = None,
        now: datetime | None = None,
    ) -> dict:
        now = now or utc_now()
        if period not in ("hour", "day", "month") or (
            agent is not None and agent not in AGENTS
        ):
            raise ValueError("invalid report selection")
        if machine is not None and not MACHINE.fullmatch(machine):
            raise ValueError("invalid machine selection")
        month_start, month_end = _month(now)
        lower, upper = _boundary(start, month_start), _boundary(end, month_end)
        if lower >= upper:
            raise ValueError("report start must precede end")
        with self._connection() as connection:
            parameters = []
            filters = []
            for key, value in (
                ("machine", machine),
                ("agent", agent),
                ("model", model),
            ):
                if value is not None:
                    filters.append(f"{key}=?")
                    parameters.append(value)
            where = " WHERE " + " AND ".join(filters) if filters else ""
            selected_where = " WHERE " + " AND ".join(
                [*filters, "(timestamp IS NULL OR (timestamp>=? AND timestamp<?))"]
            )
            rows = [
                _priced(row, self.prices)
                for row in connection.execute(
                    "SELECT * FROM events" + selected_where,
                    (*parameters, iso(lower), iso(upper)),
                )
            ]
            metadata_filters = []
            metadata_parameters = []
            for key, value in (("machine", machine), ("agent", agent)):
                if value is not None:
                    metadata_filters.append(f"{key}=?")
                    metadata_parameters.append(value)
            metadata_where = (
                " WHERE " + " AND ".join(metadata_filters) if metadata_filters else ""
            )
            coverage = [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM coverage"
                    + metadata_where
                    + " ORDER BY machine,agent",
                    metadata_parameters,
                )
            ]
            machine_names = {
                row["machine"]
                for row in connection.execute(
                    "SELECT DISTINCT machine FROM events" + where, parameters
                )
            } | {row["machine"] for row in coverage}
            if not machine_names:
                machine_names = {machine or "host"}
            present = {(item["machine"], item["agent"]) for item in coverage}
            for name in sorted(machine_names):
                for item in (agent,) if agent else AGENTS:
                    if (name, item) not in present:
                        coverage.append(
                            {
                                "machine": name,
                                "agent": item,
                                "status": "unavailable",
                                "reason": "no-observation",
                                "observed_at": None,
                            }
                        )
            complete = {
                (row["machine"], row["agent"]): row["status"] == "complete"
                for row in coverage
            }
            quotas = []
            for row in connection.execute(
                "SELECT * FROM quotas" + metadata_where + " ORDER BY machine,agent",
                metadata_parameters,
            ):
                quotas.append(
                    {"machine": row["machine"]}
                    | _quota_data(
                        quota.current(_quota_value(json.loads(row["data"])), now)
                    )
                )
            quota_keys = {(item["machine"], item["agent"]) for item in quotas}
            for name in sorted(machine_names):
                for item in (agent,) if agent else AGENTS:
                    if (name, item) not in quota_keys:
                        quotas.append(
                            {
                                "machine": name,
                                "agent": item,
                                "status": "unknown",
                                "source": "unknown",
                                "observed_at": None,
                                "reason": "unavailable",
                                "windows": [],
                            }
                        )
            plans = {
                row["agent"]: Decimal(row["monthly_usd"])
                for row in connection.execute("SELECT * FROM plans")
            }
            value_rows = [
                _priced(row, self.prices)
                for row in connection.execute(
                    "SELECT * FROM events WHERE timestamp>=? AND timestamp<?",
                    (iso(month_start), iso(month_end)),
                )
            ]
            value_coverage = [
                dict(row) for row in connection.execute("SELECT * FROM coverage")
            ]

        grouped = defaultdict(_zero)
        unallocated = defaultdict(_zero)
        total = _zero()
        for row in rows:
            if row["timestamp"] is None:
                _add(unallocated[(row["machine"], row["agent"], row["model"])], row)
                continue
            at = parse_time(row["timestamp"])
            if period == "hour":
                bucket = at.replace(minute=0, second=0, microsecond=0)
            elif period == "day":
                bucket = at.replace(hour=0, minute=0, second=0, microsecond=0)
            else:
                bucket = at.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            _add(
                grouped[(iso(bucket), row["machine"], row["agent"], row["model"])], row
            )
            _add(total, row)
        buckets = []
        for (at, name, provider, model_id), counts in sorted(grouped.items()):
            buckets.append(
                {
                    "period_start": at,
                    "machine": name,
                    "agent": provider,
                    "model": model_id,
                }
                | _money(counts, complete.get((name, provider), False))
            )
        untimed = [
            {"machine": name, "agent": provider, "model": model_id}
            | _money(counts, False)
            for (name, provider, model_id), counts in sorted(unallocated.items())
        ]
        value = []
        for provider in (agent,) if agent else AGENTS:
            aggregate = _zero()
            statuses = {
                row["machine"]: row["status"]
                for row in value_coverage
                if row["agent"] == provider
            }
            for row in value_rows:
                if row["agent"] == provider:
                    _add(aggregate, row)
                    statuses.setdefault(row["machine"], "unavailable")
            exact = (
                bool(statuses)
                and all(status == "complete" for status in statuses.values())
                and not aggregate["unpriced"]
            )
            monthly = plans.get(provider)
            priced = aggregate["priced_usd"]
            value.append(
                {
                    "agent": provider,
                    "month": month_start.strftime("%Y-%m"),
                    "monthly_usd": str(monthly) if monthly is not None else None,
                    "api_equivalent_usd": str(priced) if exact else None,
                    "ratio": str(priced / monthly) if exact and monthly else None,
                }
            )
        return {
            "period": period,
            "start": iso(lower),
            "end": iso(upper),
            "price_revision": self.prices.revision,
            "buckets": buckets,
            "totals": _money(total, all(complete.values())),
            "unallocated": untimed,
            "coverage": coverage,
            "quotas": quotas,
            "value": value,
        }
