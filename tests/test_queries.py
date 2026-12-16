from scd2.loader import load_rows
from scd2.queries import as_of, as_of_table, parse_at

from conftest import row


def setup(conn):
    load_rows(conn, [row(1, "2026-12-01 09:00:00"),
                     row(1, "2026-12-03 09:00:00", city="Denver"),
                     row(2, "2026-12-01 09:00:00", name="Ben Sato"),
                     row(2, "2026-12-02 12:00:00", op="D")])


def test_as_of_returns_the_version_in_effect(conn):
    setup(conn)
    assert as_of(conn, 1, "2026-12-02")["city"] == "Austin"
    assert as_of(conn, 1, "2026-12-03 08:59:59")["city"] == "Austin"
    assert as_of(conn, 1, "2026-12-03 09:00:00")["city"] == "Denver"


def test_as_of_before_customer_existed_is_none(conn):
    setup(conn)
    assert as_of(conn, 1, "2026-12-01 08:00:00") is None


def test_as_of_after_delete_shows_deleted(conn):
    setup(conn)
    assert as_of(conn, 2, "2026-12-02 11:00:00")["is_deleted"] == 0
    assert as_of(conn, 2, "2026-12-02")["is_deleted"] == 1


def test_as_of_table_leaves_out_deleted_customers(conn):
    setup(conn)
    assert set(as_of_table(conn, "2026-12-01")) == {1, 2}
    assert set(as_of_table(conn, "2026-12-02")) == {1}


def test_bare_date_means_end_of_day():
    assert parse_at("2026-12-01") == "2026-12-01 23:59:59"
    assert parse_at("2026-12-01 10:00:00") == "2026-12-01 10:00:00"
