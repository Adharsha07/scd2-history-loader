from scd2.checks import run_checks
from scd2.loader import load_rows, normalize_ts
from scd2.queries import history
from scd2.schema import OPEN_END, dim_rows

from conftest import row


def versions(conn, cid):
    return [(v["valid_from"], v["valid_to"], v["city"], v["is_current"], v["is_deleted"])
            for v in history(conn, cid)]


def assert_clean(conn):
    assert not any(run_checks(conn).values()), run_checks(conn)


def test_new_customer_gets_one_open_current_row(conn):
    r = load_rows(conn, [row(1, "2026-12-01 09:00:00")])
    assert versions(conn, 1) == [("2026-12-01 09:00:00", OPEN_END, "Austin", 1, 0)]
    assert r.new_versions == 1 and r.rows_written == 1


def test_change_closes_old_version_and_opens_new_one(conn):
    load_rows(conn, [row(1, "2026-12-01 09:00:00")])
    load_rows(conn, [row(1, "2026-12-02 10:00:00", city="Denver")])
    assert versions(conn, 1) == [
        ("2026-12-01 09:00:00", "2026-12-02 10:00:00", "Austin", 0, 0),
        ("2026-12-02 10:00:00", OPEN_END, "Denver", 1, 0),
    ]
    assert_clean(conn)


def test_same_values_with_different_spacing_or_case_is_not_a_change(conn):
    load_rows(conn, [row(1, "2026-12-01 09:00:00")])
    r = load_rows(conn, [row(1, "2026-12-02 10:00:00", name="  Asha   Okafor ",
                             email="ASHA@EXAMPLE.COM", city=" Austin ", tier="Gold")])
    assert len(versions(conn, 1)) == 1
    assert r.no_change == 1 and r.rows_written == 0


def test_exact_duplicates_are_dropped(conn):
    r = load_rows(conn, [row(1, "2026-12-01 09:00:00")] * 3)
    assert r.exact_duplicates == 2 and len(versions(conn, 1)) == 1


def test_conflict_at_same_moment_keeps_last_row_in_file(conn):
    r = load_rows(conn, [row(1, "2026-12-01 09:00:00", city="Boise"),
                         row(1, "2026-12-01 09:00:00", city="Austin")])
    assert r.conflicts_resolved == 1
    assert versions(conn, 1)[0][2] == "Austin"


def test_several_changes_in_one_file_all_become_versions(conn):
    load_rows(conn, [row(1, "2026-12-01 12:00:00", city="Omaha"),
                     row(1, "2026-12-01 09:00:00", city="Austin"),
                     row(1, "2026-12-01 10:00:00", city="Denver")])
    assert [v[2] for v in versions(conn, 1)] == ["Austin", "Denver", "Omaha"]
    assert_clean(conn)


def test_late_row_slots_in_between_existing_versions(conn):
    load_rows(conn, [row(1, "2026-12-01 09:00:00")])
    load_rows(conn, [row(1, "2026-12-05 09:00:00", city="Omaha")])
    r = load_rows(conn, [row(1, "2026-12-03 09:00:00", city="Denver")])
    assert r.late_arrivals == 1
    assert versions(conn, 1) == [
        ("2026-12-01 09:00:00", "2026-12-03 09:00:00", "Austin", 0, 0),
        ("2026-12-03 09:00:00", "2026-12-05 09:00:00", "Denver", 0, 0),
        ("2026-12-05 09:00:00", OPEN_END, "Omaha", 1, 0),
    ]
    assert_clean(conn)


def test_late_row_matching_next_version_moves_its_start_and_keeps_its_key(conn):
    load_rows(conn, [row(1, "2026-12-01 09:00:00")])
    load_rows(conn, [row(1, "2026-12-05 09:00:00", city="Omaha")])
    sk = history(conn, 1)[1]["customer_sk"]
    r = load_rows(conn, [row(1, "2026-12-03 09:00:00", city="Omaha")])
    assert r.extended_back == 1 and r.new_versions == 0
    v = history(conn, 1)[1]
    assert (v["customer_sk"], v["valid_from"]) == (sk, "2026-12-03 09:00:00")
    assert_clean(conn)


def test_touch_row_is_remembered_for_later_late_arrivals(conn):
    # 09:00 Austin, 11:00 touched (still Austin). Later we learn of a move to Denver at 10:00.
    # The touch tells us Austin was back in force at 11:00.
    load_rows(conn, [row(1, "2026-12-01 09:00:00"), row(1, "2026-12-01 11:00:00")])
    assert len(versions(conn, 1)) == 1
    load_rows(conn, [row(1, "2026-12-01 10:00:00", city="Denver")])
    assert [v[2] for v in versions(conn, 1)] == ["Austin", "Denver", "Austin"]
    assert_clean(conn)


def test_delete_leaves_a_current_tombstone_and_customer_can_come_back(conn):
    load_rows(conn, [row(1, "2026-12-01 09:00:00")])
    r = load_rows(conn, [row(1, "2026-12-02 09:00:00", op="D")])
    assert r.deletes == 1
    assert versions(conn, 1)[-1] == ("2026-12-02 09:00:00", OPEN_END, None, 1, 1)
    load_rows(conn, [row(1, "2026-12-04 09:00:00", city="Boise")])
    assert versions(conn, 1)[-1] == ("2026-12-04 09:00:00", OPEN_END, "Boise", 1, 0)
    assert_clean(conn)


def test_delete_that_arrives_before_the_customer_waits_for_it(conn):
    r = load_rows(conn, [row(1, "2026-12-03 09:00:00", op="D")])
    assert history(conn, 1) == [] and r.waiting_deletes == 1
    r = load_rows(conn, [row(1, "2026-12-01 09:00:00")])
    assert versions(conn, 1) == [
        ("2026-12-01 09:00:00", "2026-12-03 09:00:00", "Austin", 0, 0),
        ("2026-12-03 09:00:00", OPEN_END, None, 1, 1),
    ]
    assert r.waiting_deletes == 0


def test_delete_for_unknown_customer_creates_nothing(conn):
    load_rows(conn, [row(9999, "2026-12-01 09:00:00", op="D")])
    assert history(conn, 9999) == []
    assert_clean(conn)


def test_unreadable_rows_are_rejected_with_a_reason(conn):
    r = load_rows(conn, [row("abc", "2026-12-01 09:00:00"),
                         row(1, "not a date"),
                         row(2, "2026-12-01 09:00:00", op="X"),
                         row(3, "2026-12-01 09:00:00")])
    assert r.rejected == 3 and len(r.rejected_rows) == 3
    assert "unknown op" in r.rejected_rows[2]["reason"]
    assert len(dim_rows(conn)) == 1


def test_rerunning_the_same_rows_writes_nothing(conn):
    rows = [row(1, "2026-12-01 09:00:00"), row(1, "2026-12-02 09:00:00", city="Boise"),
            row(2, "2026-12-01 09:00:00"), row(2, "2026-12-03 09:00:00", op="D")]
    load_rows(conn, rows)
    before = dim_rows(conn)
    r = load_rows(conn, rows)
    assert r.rows_written == 0 and r.already_loaded == 4
    assert dim_rows(conn) == before


def test_correction_at_same_moment_updates_in_place(conn):
    load_rows(conn, [row(1, "2026-12-01 09:00:00"), row(1, "2026-12-02 09:00:00", city="Boise")])
    r = load_rows(conn, [row(1, "2026-12-02 09:00:00", city="Omaha")])
    assert r.corrected_in_place == 1
    assert [v[2] for v in versions(conn, 1)] == ["Austin", "Omaha"]


def test_correction_that_undoes_a_change_merges_versions(conn):
    load_rows(conn, [row(1, "2026-12-01 09:00:00"), row(1, "2026-12-02 09:00:00", city="Boise")])
    r = load_rows(conn, [row(1, "2026-12-02 09:00:00", city="Austin")])
    assert r.collapsed == 1
    assert versions(conn, 1) == [("2026-12-01 09:00:00", OPEN_END, "Austin", 1, 0)]
    assert_clean(conn)


def test_timestamps_are_normalised_to_utc_seconds():
    assert normalize_ts("2026-12-01") == "2026-12-01 00:00:00"
    assert normalize_ts("2026-12-01T09:30:00") == "2026-12-01 09:30:00"
    assert normalize_ts("2026-12-01T09:30:00-06:00") == "2026-12-01 15:30:00"


def test_load_is_recorded_in_audit_table(conn):
    load_rows(conn, [row(1, "2026-12-01 09:00:00")], source_name="day1.csv")
    audit = conn.execute("SELECT source_name, rows_written FROM load_audit").fetchall()
    assert [tuple(a) for a in audit] == [("day1.csv", 1)]
