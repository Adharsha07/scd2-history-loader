"""Tables used by the loader.

dim_customer is the history table. Each row is one *version* of a customer:
the values it had from valid_from (inclusive) up to valid_to (exclusive).
The newest version of each customer has is_current = 1 and an open end
(valid_to = OPEN_END). A deleted customer keeps a final "tombstone" version
with is_deleted = 1, so every key always has exactly one current row.
"""

import sqlite3

OPEN_END = "9999-12-31 00:00:00"
ATTRS = ("name", "email", "city", "tier")
DELETED_HASH = "DELETED"

DDL = """
CREATE TABLE IF NOT EXISTS dim_customer (
    customer_sk      INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id      INTEGER NOT NULL,
    name             TEXT,
    email            TEXT,
    city             TEXT,
    tier             TEXT,
    row_hash         TEXT    NOT NULL,
    valid_from       TEXT    NOT NULL,
    valid_to         TEXT    NOT NULL,
    is_current       INTEGER NOT NULL CHECK (is_current IN (0, 1)),
    is_deleted       INTEGER NOT NULL DEFAULT 0 CHECK (is_deleted IN (0, 1)),
    inserted_load_id INTEGER NOT NULL,
    updated_load_id  INTEGER,
    UNIQUE (customer_id, valid_from)
);
CREATE INDEX IF NOT EXISTS ix_dim_customer_key ON dim_customer (customer_id, valid_from);
CREATE INDEX IF NOT EXISTS ix_dim_customer_current ON dim_customer (customer_id, is_current);

-- Every distinct change ever received, one row per (customer, moment).
-- The history table is rebuilt from this log for the customers a load
-- touches, which is what makes the result independent of arrival order.
CREATE TABLE IF NOT EXISTS change_log (
    customer_id   INTEGER NOT NULL,
    ts            TEXT    NOT NULL,
    row_hash      TEXT    NOT NULL,
    name          TEXT,
    email         TEXT,
    city          TEXT,
    tier          TEXT,
    is_deleted    INTEGER NOT NULL,
    load_id       INTEGER NOT NULL,
    PRIMARY KEY (customer_id, ts)
);

CREATE TABLE IF NOT EXISTS load_audit (
    load_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    source_name    TEXT NOT NULL,
    source_sha256  TEXT NOT NULL,
    loaded_at      TEXT NOT NULL,
    rows_written   INTEGER NOT NULL DEFAULT 0,
    stats_json     TEXT
);
"""


def connect(path: str = ":memory:") -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(DDL)
    return conn


def dim_rows(conn: sqlite3.Connection) -> list:
    """The history table as plain tuples, without surrogate or load ids.

    Used to compare two loads: if this list is identical, the history is
    identical.
    """
    cur = conn.execute(
        """
        SELECT customer_id, valid_from, valid_to, row_hash, is_current, is_deleted,
               name, email, city, tier
        FROM dim_customer
        ORDER BY customer_id, valid_from
        """
    )
    return [tuple(r) for r in cur.fetchall()]
