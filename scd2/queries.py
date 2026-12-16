"""Point-in-time questions: what did a customer look like at a given moment?"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Optional

from scd2.loader import normalize_ts


def parse_at(value: str) -> str:
    """A bare date means the end of that day; a date and time is taken as given."""
    value = value.strip()
    if len(value) == 10:
        datetime.strptime(value, "%Y-%m-%d")
        return value + " 23:59:59"
    return normalize_ts(value)


_AS_OF_SQL = """
    SELECT * FROM dim_customer
    WHERE customer_id = ? AND valid_from <= ? AND valid_to > ?
"""


def as_of(conn: sqlite3.Connection, customer_id: int, at: str) -> Optional[dict]:
    """The version in effect at `at`, or None if the customer did not exist yet.

    A deleted customer comes back as a row with is_deleted = 1.
    """
    at = parse_at(at)
    row = conn.execute(_AS_OF_SQL, (customer_id, at, at)).fetchone()
    return dict(row) if row else None


def as_of_table(conn: sqlite3.Connection, at: str) -> dict:
    """Every customer that existed (and was not deleted) at `at`, keyed by id."""
    at = parse_at(at)
    cur = conn.execute(
        """SELECT customer_id, name, email, city, tier FROM dim_customer
           WHERE valid_from <= ? AND valid_to > ? AND is_deleted = 0
           ORDER BY customer_id""",
        (at, at),
    )
    return {r["customer_id"]: (r["name"], r["email"], r["city"], r["tier"]) for r in cur}


def history(conn: sqlite3.Connection, customer_id: int) -> list:
    cur = conn.execute(
        "SELECT * FROM dim_customer WHERE customer_id = ? ORDER BY valid_from", (customer_id,)
    )
    return [dict(r) for r in cur.fetchall()]
