import pytest

from scd2.checks import check_idempotent, reconcile_with_truth, run_checks
from scd2.loader import load_rows
from scd2.schema import OPEN_END

from conftest import row


@pytest.fixture
def loaded(conn):
    load_rows(conn, [row(1, "2026-12-01 09:00:00"),
                     row(1, "2026-12-02 09:00:00", city="Boise"),
                     row(1, "2026-12-03 09:00:00", city="Omaha")])
    return conn


def failing(conn):
    return {name for name, rows in run_checks(conn).items() if rows}


def test_clean_table_passes_everything(loaded):
    assert failing(loaded) == set()


def test_two_current_rows_is_caught(loaded):
    loaded.execute("UPDATE dim_customer SET is_current = 1 WHERE city = 'Boise'")
    assert "one_current_row_per_key" in failing(loaded)


def test_overlap_is_caught(loaded):
    loaded.execute("UPDATE dim_customer SET valid_to = '2026-12-02 12:00:00' WHERE city = 'Austin'")
    assert {"no_overlaps", "no_gaps"} <= failing(loaded)


def test_gap_is_caught(loaded):
    loaded.execute("UPDATE dim_customer SET valid_to = '2026-12-02 06:00:00' WHERE city = 'Austin'")
    assert failing(loaded) == {"no_gaps"}


def test_backwards_range_is_caught(loaded):
    loaded.execute("UPDATE dim_customer SET valid_from = '2026-12-04 00:00:00' WHERE city = 'Boise'")
    assert "valid_ranges" in failing(loaded)


def test_closed_current_row_is_caught(loaded):
    loaded.execute("UPDATE dim_customer SET valid_to = '2026-12-09 00:00:00' WHERE is_current = 1")
    assert "current_row_is_open_ended" in failing(loaded)


def test_redundant_version_is_caught(loaded):
    loaded.execute("""UPDATE dim_customer SET city = 'Austin',
                      row_hash = (SELECT row_hash FROM dim_customer WHERE city = 'Austin')
                      WHERE city = 'Boise'""")
    assert failing(loaded) == {"no_redundant_versions"}


def test_idempotency_check(loaded):
    rows = [row(1, "2026-12-03 09:00:00", city="Omaha")]
    ok, report = check_idempotent(loaded, lambda: load_rows(loaded, rows))
    assert ok and report.rows_written == 0


def test_reconcile_finds_a_wrong_version(loaded):
    truth = [
        {"customer_id": 1, "ts": "2026-12-01 09:00:00", "attrs": ("Asha Okafor", "asha@example.com", "Austin", "gold")},
        {"customer_id": 1, "ts": "2026-12-02 09:00:00", "attrs": ("Asha Okafor", "asha@example.com", "Boise", "gold")},
        {"customer_id": 1, "ts": "2026-12-03 09:00:00", "attrs": ("Asha Okafor", "asha@example.com", "Omaha", "gold")},
    ]
    assert reconcile_with_truth(loaded, truth) == []
    loaded.execute("UPDATE dim_customer SET city = 'Tucson' WHERE city = 'Boise'")
    bad = reconcile_with_truth(loaded, truth)
    assert {b["at"] for b in bad} == {"2026-12-02 09:00:00", "2026-12-03 08:59:59"}


def test_open_end_constant():
    assert OPEN_END.startswith("9999-12-31")
