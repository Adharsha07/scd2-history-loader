import random

import pytest

from scd2.checks import check_idempotent, reconcile_with_truth, run_checks
from scd2.generate import generate, read_truth, write_dataset
from scd2.loader import load_file
from scd2.schema import connect, dim_rows


@pytest.fixture(scope="module")
def dataset(tmp_path_factory):
    out = tmp_path_factory.mktemp("data")
    ds = generate(days=10, customers=40, seed=7)
    paths = write_dataset(ds, out)
    return ds, paths, read_truth(out / "truth_events.csv")


def load_all(paths):
    conn = connect()
    reports = [load_file(conn, p) for p in paths]
    return conn, reports


def test_same_seed_same_files():
    a, b = generate(seed=3), generate(seed=3)
    assert a.files == b.files and a.truth == b.truth
    assert generate(seed=4).files != a.files


def test_files_contain_the_mess_we_claim(dataset):
    _, paths, _ = dataset
    _, reports = load_all(paths)
    total = lambda f: sum(getattr(r, f) for r in reports)
    assert total("exact_duplicates") > 0
    assert total("conflicts_resolved") > 0
    assert total("late_arrivals") > 0
    assert total("already_loaded") > 0
    assert total("no_change") > 0
    assert total("rejected") == 1
    assert total("deletes") > 0
    assert reports[-1].waiting_deletes == 1  # the delete for a customer that never existed


def test_truth_never_repeats_a_state(dataset):
    _, _, truth = dataset
    last = {}
    for e in sorted(truth, key=lambda e: (e["customer_id"], e["ts"])):
        assert last.get(e["customer_id"], "unset") != e["attrs"]
        last[e["customer_id"]] = e["attrs"]


def test_loaded_history_matches_the_source_and_passes_checks(dataset):
    _, paths, truth = dataset
    conn, _ = load_all(paths)
    assert not any(run_checks(conn).values())
    assert reconcile_with_truth(conn, truth) == []
    assert len(dim_rows(conn)) == len(truth)


def test_every_file_is_idempotent(dataset):
    _, paths, _ = dataset
    conn, _ = load_all(paths)
    for p in paths:
        ok, report = check_idempotent(conn, lambda: load_file(conn, p))
        assert ok, p.name


@pytest.mark.parametrize("order_seed", range(8))
def test_any_load_order_gives_the_same_history(dataset, order_seed):
    _, paths, truth = dataset
    reference, _ = load_all(paths)
    shuffled = paths[:]
    random.Random(order_seed).shuffle(shuffled)
    conn, _ = load_all(shuffled)
    assert dim_rows(conn) == dim_rows(reference)
    assert reconcile_with_truth(conn, truth) == []


@pytest.mark.parametrize("seed", [1, 2, 42])
def test_other_seeds_also_reconcile(tmp_path, seed):
    ds = generate(days=12, customers=50, seed=seed)
    paths = write_dataset(ds, tmp_path)
    conn, _ = load_all(paths)
    assert not any(run_checks(conn).values())
    assert reconcile_with_truth(conn, read_truth(tmp_path / "truth_events.csv")) == []


def test_needs_two_days():
    with pytest.raises(ValueError):
        generate(days=1)
