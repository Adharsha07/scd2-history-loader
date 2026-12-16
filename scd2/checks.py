"""Checks that a history table is trustworthy.

Each check is a SQL query that returns the rows that break a rule. An empty
result means the rule holds. These are the same queries you would schedule
against a warehouse table.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

from scd2.schema import OPEN_END, dim_rows

CHECKS = {
    "one_current_row_per_key": (
        "Every customer has exactly one current row.",
        """
        SELECT customer_id, SUM(is_current) AS current_rows
        FROM dim_customer GROUP BY customer_id HAVING SUM(is_current) <> 1
        """,
    ),
    "valid_ranges": (
        "Every version starts before it ends.",
        "SELECT customer_sk, customer_id, valid_from, valid_to FROM dim_customer WHERE valid_from >= valid_to",
    ),
    "no_overlaps": (
        "No two versions of a customer cover the same moment.",
        """
        SELECT a.customer_id, a.valid_from, a.valid_to, b.valid_from AS other_from, b.valid_to AS other_to
        FROM dim_customer a JOIN dim_customer b
          ON a.customer_id = b.customer_id AND a.customer_sk < b.customer_sk
         AND a.valid_from < b.valid_to AND b.valid_from < a.valid_to
        """,
    ),
    "no_gaps": (
        "Each version ends exactly where the next one starts.",
        """
        SELECT customer_id, valid_from, valid_to, next_from FROM (
            SELECT customer_id, valid_from, valid_to,
                   LEAD(valid_from) OVER (PARTITION BY customer_id ORDER BY valid_from) AS next_from
            FROM dim_customer)
        WHERE next_from IS NOT NULL AND next_from <> valid_to
        """,
    ),
    "current_row_is_open_ended": (
        "The current row, and only the current row, has no end date.",
        f"""
        SELECT customer_sk, customer_id, is_current, valid_to FROM dim_customer
        WHERE (is_current = 1) <> (valid_to = '{OPEN_END}')
        """,
    ),
    "no_redundant_versions": (
        "Two back-to-back versions never hold the same values.",
        """
        SELECT customer_id, valid_from FROM (
            SELECT customer_id, valid_from, row_hash,
                   LAG(row_hash) OVER (PARTITION BY customer_id ORDER BY valid_from) AS prev_hash
            FROM dim_customer)
        WHERE prev_hash = row_hash
        """,
    ),
}


def run_checks(conn: sqlite3.Connection) -> dict:
    """name -> list of offending rows (empty list = pass)."""
    return {
        name: [dict(r) for r in conn.execute(sql).fetchall()]
        for name, (_, sql) in CHECKS.items()
    }


def check_idempotent(conn: sqlite3.Connection, load) -> tuple:
    """Run `load()` again and confirm the history did not move.

    Returns (passed, report).
    """
    before = dim_rows(conn)
    report = load()
    after = dim_rows(conn)
    return before == after and report.rows_written == 0, report


def reconcile_with_truth(conn: sqlite3.Connection, truth_events: list) -> list:
    """Compare the history with the source's real change log.

    For every real change, asks the table "what did this customer look like
    at that exact moment, and one second before?" and checks the answer.
    Returns a list of mismatches.
    """
    from scd2.queries import as_of

    by_key: dict = {}
    for e in sorted(truth_events, key=lambda e: (e["customer_id"], e["ts"])):
        by_key.setdefault(e["customer_id"], []).append(e)

    mismatches = []
    for key, events in by_key.items():
        prev_state = None  # None = the customer did not exist yet
        for e in events:
            state = "DELETED" if e["attrs"] is None else tuple(e["attrs"])
            just_before = (datetime.strptime(e["ts"], "%Y-%m-%d %H:%M:%S") - timedelta(seconds=1)).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            for at, expected in ((e["ts"], state), (just_before, prev_state)):
                got = _state(as_of(conn, key, at))
                if got != expected:
                    mismatches.append({"customer_id": key, "at": at, "expected": expected, "got": got})
            prev_state = state
    return mismatches


def _state(row):
    if row is None:
        return None
    if row["is_deleted"]:
        return "DELETED"
    return (row["name"], row["email"], row["city"], row["tier"])
