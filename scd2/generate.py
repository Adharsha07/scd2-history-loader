"""Fictional daily extracts of a customer table, with realistic mess.

The generator keeps the *true* change history of the source table, then
delivers it as one CSV per day the way real feeds do:

- some changes arrive 1 to 3 days late,
- some rows are sent twice (exactly, or re-sent the next day with extra
  spaces or different capitalisation),
- some rows are "touched" (updated_at moves, values don't),
- a few rows conflict (same customer and time, wrong value first, right
  value later in the file),
- one row is unreadable and one deletes a customer that never existed.

The true history is written to truth_events.csv so the loaded table can be
checked against it. Everything is seeded, so the same seed gives the same
files.
"""

from __future__ import annotations

import csv
import random
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

FIRST = ["Asha", "Ben", "Chen", "Dana", "Eli", "Farah", "Gus", "Hana", "Ivan", "Jade",
         "Kofi", "Lena", "Mateo", "Nia", "Omar", "Priya", "Quinn", "Rosa", "Sami", "Tara"]
LAST = ["Okafor", "Lindqvist", "Moreau", "Tanaka", "Reyes", "Novak", "Haddad", "Kowalski",
        "Brennan", "Sato", "Mensah", "Varga", "Ortiz", "Iyer", "Fischer", "Dube"]
CITIES = ["Austin", "Denver", "Raleigh", "Columbus", "Tucson", "Omaha", "Boise", "Madison",
          "Richmond", "Spokane"]
TIERS = ["bronze", "silver", "gold", "platinum"]
COLUMNS = ["customer_id", "name", "email", "city", "tier", "updated_at", "op"]
FMT = "%Y-%m-%d %H:%M:%S"


@dataclass
class Dataset:
    start: date
    days: int
    files: dict = field(default_factory=dict)  # "YYYY-MM-DD" -> list of row dicts
    truth: list = field(default_factory=list)  # {"customer_id", "ts", "attrs" (tuple or None)}

    @property
    def day_names(self) -> list:
        return sorted(self.files)


def _person(rng: random.Random, customer_id: int) -> tuple:
    first, last = rng.choice(FIRST), rng.choice(LAST)
    return (
        f"{first} {last}",
        f"{first}.{last}{customer_id}@example.com".lower(),
        rng.choice(CITIES),
        rng.choice(TIERS),
    )


def _changed(rng: random.Random, attrs: tuple, customer_id: int) -> tuple:
    name, email, city, tier = attrs
    pick = rng.choice(["city", "city", "tier", "tier", "email", "name"])
    if pick == "city":
        city = rng.choice([c for c in CITIES if c != city])
    elif pick == "tier":
        tier = rng.choice([t for t in TIERS if t != tier])
    elif pick == "email":
        email = email.replace("@example.com", "@mail.example.org") if "@example.com" in email \
            else email.replace("@mail.example.org", "@example.com")
    else:
        first, _ = name.split(" ", 1)
        last = rng.choice([l for l in LAST if l != name.split(" ", 1)[1]])
        name = f"{first} {last}"
    return (name, email, city, tier)


def _row(customer_id, attrs, ts: str) -> dict:
    if attrs is None:
        return {"customer_id": str(customer_id), "name": "", "email": "", "city": "",
                "tier": "", "updated_at": ts, "op": "D"}
    name, email, city, tier = attrs
    return {"customer_id": str(customer_id), "name": name, "email": email, "city": city,
            "tier": tier, "updated_at": ts, "op": "U"}


def _noisy(rng: random.Random, row: dict) -> dict:
    """Same data, different formatting: should not create a new version."""
    out = dict(row)
    if out["op"] == "U":
        out["name"] = "  " + out["name"].replace(" ", "   ") + " "
        out["email"] = out["email"].upper()
        out["city"] = " " + out["city"] + "  "
        out["tier"] = out["tier"].capitalize()
    return out


def generate(days: int = 10, customers: int = 40, seed: int = 7, start: str = "2026-12-01") -> Dataset:
    if days < 2:
        raise ValueError("need at least 2 days")
    rng = random.Random(seed)
    start_day = date.fromisoformat(start)
    ds = Dataset(start=start_day, days=days)
    deliveries = {d: [] for d in range(days)}  # day index -> list of rows
    conflicts = {d: [] for d in range(days)}   # day index -> list of (wrong_row, real_row)

    state: dict = {}  # customer_id -> attrs tuple, or None when deleted
    next_id = 1

    for d in range(days):
        day = start_day + timedelta(days=d)
        plan = []  # (customer_id, attrs or None), in the order they happen

        if d > 0:
            # Touches: updated_at moves before the day's real changes, values stay.
            live = sorted(k for k, v in state.items() if v is not None)
            for i, k in enumerate(rng.sample(live, min(2, len(live)))):
                ts = datetime.combine(day, datetime.min.time()) + timedelta(hours=7, seconds=i)
                deliveries[d].append(_row(k, state[k], ts.strftime(FMT)))

        new_count = customers if d == 0 else rng.randint(1, 3)
        for _ in range(new_count):
            plan.append((next_id, _person(rng, next_id)))
            next_id += 1
        if d > 0:
            live = sorted(k for k, v in state.items() if v is not None)
            for k in rng.sample(live, max(1, len(live) * 15 // 100)):
                first = _changed(rng, state[k], k)
                plan.append((k, first))
                if rng.random() < 0.2:  # a second change the same day
                    plan.append((k, _changed(rng, first, k)))
            if rng.random() < 0.6:
                gone = rng.choice(live)
                plan.append((gone, None))
            deleted = sorted(k for k, v in state.items() if v is None)
            if deleted and d >= 3 and rng.random() < 0.4:
                back = rng.choice(deleted)
                plan.append((back, _person(rng, back)))

        seconds = sorted(rng.sample(range(8 * 3600, 20 * 3600), len(plan)))
        for (k, attrs), sec in zip(plan, seconds):
            ts = (datetime.combine(day, datetime.min.time()) + timedelta(seconds=sec)).strftime(FMT)
            state[k] = attrs
            ds.truth.append({"customer_id": k, "ts": ts, "attrs": attrs})
            row = _row(k, attrs, ts)

            deliver = d
            if d < days - 1 and d > 0 and rng.random() < 0.12:
                deliver = d + rng.randint(1, min(3, days - 1 - d))
            deliveries[deliver].append(row)

            if rng.random() < 0.06:
                deliveries[deliver].append(dict(row))  # exact duplicate
            if deliver + 1 < days and rng.random() < 0.05:
                deliveries[deliver + 1].append(_noisy(rng, row))  # re-sent next day
            if attrs is not None and d > 0 and rng.random() < 0.05:
                wrong = dict(row)
                wrong["city"] = rng.choice([c for c in CITIES if c != attrs[2]])
                conflicts[deliver].append((wrong, row))

    # One unreadable row and one delete for a customer that never existed.
    deliveries[min(2, days - 1)].append({**_row(0, ("X", "x@example.com", "Austin", "gold"),
                                                (start_day + timedelta(days=2)).isoformat() + " 12:00:00"),
                                         "customer_id": "abc"})
    deliveries[min(4, days - 1)].append(_row(9999, None, (start_day + timedelta(days=min(4, days - 1))).isoformat()
                                             + " 12:00:00"))

    for d in range(days):
        rows = deliveries[d]
        rng.shuffle(rows)
        for wrong, real in conflicts[d]:
            pos = rows.index(real)
            rows.insert(rng.randint(0, pos), wrong)  # wrong value earlier, right value last
        ds.files[(start_day + timedelta(days=d)).isoformat()] = rows
    return ds


def write_dataset(ds: Dataset, out_dir) -> list:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    paths = []
    for day in ds.day_names:
        path = out / f"extract_{day}.csv"
        with path.open("w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=COLUMNS)
            w.writeheader()
            w.writerows(ds.files[day])
        paths.append(path)
    with (out / "truth_events.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNS)
        w.writeheader()
        for e in ds.truth:
            w.writerow(_row(e["customer_id"], e["attrs"], e["ts"]))
    return paths


def read_truth(path) -> list:
    events = []
    with Path(path).open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            attrs = None if r["op"] == "D" else (r["name"], r["email"], r["city"], r["tier"])
            events.append({"customer_id": int(r["customer_id"]), "ts": r["updated_at"], "attrs": attrs})
    return events
