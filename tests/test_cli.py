import sqlite3

from scd2.cli import main


def test_demo_runs_clean(tmp_path, capsys):
    assert main(["demo", "--out", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "idempotent" in out and "identical" in out and "All good." in out


def test_generate_load_check_history_as_of(tmp_path, capsys):
    data, db = tmp_path / "data", str(tmp_path / "dim.db")
    assert main(["generate", "--out", str(data), "--days", "5", "--customers", "10"]) == 0
    files = sorted(str(p) for p in data.glob("extract_*.csv"))
    assert main(["load", "--db", db, *files]) == 0
    assert "rejected line" in capsys.readouterr().out
    assert main(["check", "--db", db, "--truth", str(data / "truth_events.csv")]) == 0
    assert main(["history", "1", "--db", db]) == 0
    assert main(["as-of", "2026-12-03", "--db", db]) == 0
    assert main(["as-of", "2026-12-03", "--customer", "1", "--db", db]) == 0
    assert main(["as-of", "2026-11-01", "--customer", "1", "--db", db]) == 1
    assert main(["history", "12345", "--db", db]) == 1


def test_check_fails_on_broken_table(tmp_path):
    data, db = tmp_path / "data", str(tmp_path / "dim.db")
    main(["generate", "--out", str(data), "--days", "3", "--customers", "5"])
    main(["load", "--db", db, *sorted(str(p) for p in data.glob("extract_*.csv"))])
    with sqlite3.connect(db) as c:
        c.execute("UPDATE dim_customer SET is_current = 1")
    assert main(["check", "--db", db]) == 1
