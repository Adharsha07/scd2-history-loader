"""The SCD Type 2 loader.

A daily extract is a list of change rows: one row per customer that changed,
with the time of the change (updated_at) and an op (U = insert/update,
D = delete). Real extracts are messy, so the loader:

1. Rejects rows it cannot read (bad id, bad time, unknown op).
2. Normalises values (extra spaces, email case) and fingerprints each row
   with a hash, so "same data, different spacing" is not a change.
3. Drops exact duplicates, and settles conflicts (same customer, same
   updated_at, different values) by keeping the last row in the file.
4. Keeps every distinct change it has seen in a change log, keyed by
   (customer, updated_at). A change it already holds is skipped.
5. For each customer that got something new, rebuilds the timeline from
   the log in updated_at order, not file order. A late row slots in
   between existing versions; a delete that arrives before the customer's
   first row waits in the log until that row turns up.
6. Writes only the rows that differ from what is already in the table,
   keeping existing surrogate keys where it can. Re-running a file writes
   nothing, and loading files in any order gives the same history.
"""

from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from scd2.schema import ATTRS, DELETED_HASH, OPEN_END

OPS_UPSERT = {"U", "I"}
OPS_DELETE = {"D"}


@dataclass(frozen=True)
class Change:
    customer_id: int
    ts: str
    attrs: Optional[tuple]  # normalised (name, email, city, tier); None for a delete
    row_hash: str
    seq: int  # position in the input, used to settle conflicts

    @property
    def is_delete(self) -> bool:
        return self.attrs is None


@dataclass
class LoadReport:
    source_name: str = ""
    rows_read: int = 0
    rejected: int = 0
    exact_duplicates: int = 0
    conflicts_resolved: int = 0
    no_change: int = 0
    new_versions: int = 0
    deletes: int = 0
    late_arrivals: int = 0
    extended_back: int = 0
    corrected_in_place: int = 0
    collapsed: int = 0
    already_loaded: int = 0
    waiting_deletes: int = 0
    rows_written: int = 0
    rejected_rows: list = field(default_factory=list)

    def summary(self) -> str:
        return (
            f"{self.source_name}: {self.rows_read} rows read, "
            f"{self.new_versions} new versions ({self.deletes} deletes), "
            f"{self.late_arrivals} late, {self.no_change} no-op, "
            f"{self.already_loaded} already loaded, {self.exact_duplicates} duplicates, "
            f"{self.conflicts_resolved} conflicts, {self.rejected} rejected, "
            f"{self.rows_written} rows written"
        )


# --------------------------------------------------------------------------
# Normalising and hashing
# --------------------------------------------------------------------------

def normalize_ts(value: str) -> str:
    """Accepts '2026-12-01', '2026-12-01 09:30:00' or '2026-12-01T09:30:00'."""
    dt = datetime.fromisoformat(value.strip())
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _squash(value: Optional[str]) -> str:
    return " ".join((value or "").split())


def normalize_attrs(row: dict) -> tuple:
    return (
        _squash(row.get("name")),
        _squash(row.get("email")).lower(),
        _squash(row.get("city")),
        _squash(row.get("tier")).lower(),
    )


def row_hash(attrs: tuple) -> str:
    return hashlib.sha256("\x1f".join(attrs).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# Parsing and staging
# --------------------------------------------------------------------------

def parse_rows(rows: Iterable[dict], report: LoadReport) -> list:
    changes = []
    for seq, row in enumerate(rows):
        report.rows_read += 1
        try:
            customer_id = int(str(row.get("customer_id", "")).strip())
            ts = normalize_ts(str(row.get("updated_at", "")))
            op = str(row.get("op", "U")).strip().upper() or "U"
            if op in OPS_DELETE:
                attrs, h = None, DELETED_HASH
            elif op in OPS_UPSERT:
                attrs = normalize_attrs(row)
                h = row_hash(attrs)
            else:
                raise ValueError(f"unknown op {op!r}")
        except (ValueError, TypeError) as exc:
            report.rejected += 1
            report.rejected_rows.append({"line": seq + 2, "reason": str(exc), "row": dict(row)})
            continue
        changes.append(Change(customer_id, ts, attrs, h, seq))
    return changes


def stage(changes: list, report: LoadReport) -> list:
    """One change per (customer, updated_at), sorted by customer then time."""
    groups: dict = {}
    for c in changes:
        groups.setdefault((c.customer_id, c.ts), []).append(c)
    staged = []
    for key in sorted(groups):
        group = groups[key]
        winner = max(group, key=lambda c: c.seq)  # last row in the file wins
        if len({c.row_hash for c in group}) == 1:
            report.exact_duplicates += len(group) - 1
        else:
            report.conflicts_resolved += 1
            report.exact_duplicates += sum(
                1 for c in group if c is not winner and c.row_hash == winner.row_hash
            )
        staged.append(winner)
    return staged


# --------------------------------------------------------------------------
# Building one customer's timeline
# --------------------------------------------------------------------------

def build_timeline(events: list) -> list:
    """Turn a customer's change log into versions.

    events: dicts with ts, row_hash and values, in any order. Sorted by time,
    back-to-back events with the same values merge into one version (the
    earliest one wins), and deletes before the customer first appears are
    ignored. Each version remembers the event times it absorbed ("members"),
    so an existing row can be matched to it even if its start moved earlier.
    """
    versions = []
    for e in sorted(events, key=lambda e: e["ts"]):
        if not versions and e["is_deleted"]:
            continue  # a delete for a customer that has not appeared yet
        if versions and versions[-1]["row_hash"] == e["row_hash"]:
            versions[-1]["members"].add(e["ts"])
            continue
        v = {k: e[k] for k in ATTRS + ("row_hash", "is_deleted")}
        v["valid_from"] = e["ts"]
        v["members"] = {e["ts"]}
        versions.append(v)
    for i, v in enumerate(versions):
        last = i == len(versions) - 1
        v["valid_to"] = OPEN_END if last else versions[i + 1]["valid_from"]
        v["is_current"] = int(last)
    return versions


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------

_COMPARE = ATTRS + ("row_hash", "valid_from", "valid_to", "is_current", "is_deleted")


def _event(c: Change) -> dict:
    attrs = c.attrs if c.attrs is not None else (None,) * len(ATTRS)
    e = dict(zip(ATTRS, attrs))
    e.update(ts=c.ts, row_hash=c.row_hash, is_deleted=int(c.is_delete))
    return e


def _sync_key(conn, customer_id: int, load_id: int, new_ts: set, report: LoadReport) -> None:
    """Rebuild one customer's versions from the log and write only the differences."""
    log = [dict(r) for r in conn.execute(
        "SELECT * FROM change_log WHERE customer_id = ?", (customer_id,))]
    target = build_timeline(log)
    existing = [dict(r) for r in conn.execute(
        "SELECT * FROM dim_customer WHERE customer_id = ? ORDER BY valid_from", (customer_id,))]
    old_starts = [r["valid_from"] for r in existing]
    latest_start = max(old_starts) if old_starts else None

    # Match each existing row to the version that now contains its start time.
    owner = {ts: i for i, v in enumerate(target) for ts in v["members"]}
    reuse: dict = {}
    to_delete = []
    for row in existing:
        i = owner.get(row["valid_from"])
        if i is None or i in reuse:
            to_delete.append(row)  # row no longer starts a version
        else:
            reuse[i] = row

    for ts in new_ts:
        starts_version = any(v["valid_from"] == ts for v in target)
        if not starts_version:
            report.no_change += 1  # e.g. updated_at moved but the values did not
        if latest_start is not None and ts < latest_start:
            report.late_arrivals += 1

    # Deletes, then updates, then inserts, so UNIQUE(customer_id, valid_from)
    # never sees two rows with the same start.
    for row in to_delete:
        conn.execute("DELETE FROM dim_customer WHERE customer_sk = ?", (row["customer_sk"],))
        report.collapsed += 1
        report.rows_written += 1
    for i, row in reuse.items():
        want = tuple(target[i][k] for k in _COMPARE)
        if want != tuple(row[k] for k in _COMPARE):
            if target[i]["valid_from"] != row["valid_from"]:
                report.extended_back += 1
            elif target[i]["row_hash"] != row["row_hash"]:
                report.corrected_in_place += 1
            conn.execute(
                """UPDATE dim_customer
                   SET name=?, email=?, city=?, tier=?, row_hash=?, valid_from=?,
                       valid_to=?, is_current=?, is_deleted=?, updated_load_id=?
                   WHERE customer_sk=?""",
                want + (load_id, row["customer_sk"]),
            )
            report.rows_written += 1
    for i, v in enumerate(target):
        if i not in reuse:
            conn.execute(
                """INSERT INTO dim_customer
                   (customer_id, name, email, city, tier, row_hash, valid_from,
                    valid_to, is_current, is_deleted, inserted_load_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (customer_id,) + tuple(v[k] for k in _COMPARE) + (load_id,),
            )
            report.new_versions += 1
            report.deletes += v["is_deleted"]
            report.rows_written += 1


def apply_changes(
    conn: sqlite3.Connection,
    changes: list,
    source_name: str = "<memory>",
    source_sha256: str = "",
    report: Optional[LoadReport] = None,
) -> LoadReport:
    report = report or LoadReport()
    report.source_name = source_name
    staged = stage(changes, report)

    with conn:  # one transaction per file: all or nothing
        loaded_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        load_id = conn.execute(
            "INSERT INTO load_audit (source_name, source_sha256, loaded_at) VALUES (?, ?, ?)",
            (source_name, source_sha256, loaded_at),
        ).lastrowid

        # 1. Record new changes in the log. A row we already hold is skipped,
        #    which is why running the same file twice changes nothing.
        new_ts_by_key: dict = {}
        for c in staged:
            e = _event(c)
            old = conn.execute(
                "SELECT row_hash FROM change_log WHERE customer_id = ? AND ts = ?",
                (c.customer_id, c.ts),
            ).fetchone()
            if old is not None and old["row_hash"] == c.row_hash:
                report.already_loaded += 1
                continue
            conn.execute(
                """INSERT INTO change_log (customer_id, ts, row_hash, name, email, city, tier,
                                           is_deleted, load_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (customer_id, ts) DO UPDATE SET
                     row_hash = excluded.row_hash, name = excluded.name, email = excluded.email,
                     city = excluded.city, tier = excluded.tier, is_deleted = excluded.is_deleted,
                     load_id = excluded.load_id""",
                (c.customer_id, c.ts, e["row_hash"], e["name"], e["email"], e["city"],
                 e["tier"], e["is_deleted"], load_id),
            )
            new_ts_by_key.setdefault(c.customer_id, set()).add(c.ts)

        # 2. Rebuild the history only for customers that got something new.
        for customer_id in sorted(new_ts_by_key):
            _sync_key(conn, customer_id, load_id, new_ts_by_key[customer_id], report)

        report.waiting_deletes = conn.execute(
            """SELECT COUNT(DISTINCT l.customer_id) FROM change_log l
               WHERE NOT EXISTS (SELECT 1 FROM dim_customer d WHERE d.customer_id = l.customer_id)"""
        ).fetchone()[0]

        stats = {k: v for k, v in asdict(report).items() if k != "rejected_rows"}
        conn.execute(
            "UPDATE load_audit SET rows_written = ?, stats_json = ? WHERE load_id = ?",
            (report.rows_written, json.dumps(stats), load_id),
        )
    return report


def load_rows(conn: sqlite3.Connection, rows: Iterable[dict], source_name: str = "<memory>") -> LoadReport:
    report = LoadReport()
    changes = parse_rows(rows, report)
    return apply_changes(conn, changes, source_name=source_name, report=report)


def load_file(conn: sqlite3.Connection, path) -> LoadReport:
    path = Path(path)
    data = path.read_bytes()
    report = LoadReport()
    with path.open(newline="", encoding="utf-8") as fh:
        changes = parse_rows(csv.DictReader(fh), report)
    return apply_changes(
        conn,
        changes,
        source_name=path.name,
        source_sha256=hashlib.sha256(data).hexdigest(),
        report=report,
    )
