# scd2-history-loader

Keep the full history of a table that keeps changing, and prove the history is right.

A customer moves from Austin to Denver. Most tables just overwrite the city, and the fact that they ever lived in Austin is gone. That breaks questions like "what were sales by customer city last quarter?" because last quarter's orders now look like they came from Denver.

**Slowly Changing Dimension Type 2 (SCD2)** fixes that. Instead of overwriting, you close the old row and add a new one, each with the dates it was true:

| customer_id | city   | valid_from          | valid_to            | is_current |
|-------------|--------|---------------------|---------------------|------------|
| 12          | Austin | 2026-12-01 09:00:00 | 2026-12-03 14:10:00 | 0          |
| 12          | Denver | 2026-12-03 14:10:00 | 9999-12-31 00:00:00 | 1          |

This project is a small, offline SCD2 loader in plain Python and SQLite (no dependencies), fed by messy daily extracts, with the checks you would want before trusting a history table in a warehouse.

## What it handles

Each day a CSV extract arrives with the customers that changed (`customer_id, name, email, city, tier, updated_at, op`). The generator makes these files deliberately messy, the way real feeds are:

- **Late rows**: a change from Dec 5 that only arrives in Dec 8's file. It is placed by its `updated_at`, between the versions around it, not stacked on top.
- **Duplicates**: the same row twice, or re-sent the next day with extra spaces and different capitals. Values are tidied and fingerprinted with a hash, so formatting alone never makes a new version.
- **Touches**: `updated_at` moves but the values don't. No new version.
- **Conflicts**: same customer, same moment, two different values in one file. The last row in the file wins.
- **Deletes**: the customer gets a final "deleted" version, so every customer still has exactly one current row. They can come back later. A delete that arrives before the customer's first row waits until that row turns up.
- **Bad rows**: unreadable ids, times or op codes are rejected with a reason instead of crashing the load.

## The checks

| Check | What it guards against |
|-------|------------------------|
| `one_current_row_per_key` | Two "current" rows, so joins double count |
| `valid_ranges` | A version that ends before it starts |
| `no_overlaps` | Two versions true at the same moment |
| `no_gaps` | A moment where the customer has no version at all |
| `current_row_is_open_ended` | A current row with an end date, or an old row without one |
| `no_redundant_versions` | Back-to-back versions with identical values |
| Idempotency | Re-running a file changes nothing (0 rows written) |
| Matches the source | Every real change in the source's history is found at that exact moment, and the old value one second before |
| Any load order | Loading the files shuffled gives an identical history |

The first six are plain SQL queries in `scd2/checks.py`, the same ones you would schedule against a warehouse.

## Architecture and flow

### Architecture diagram

The parts of the project and how data moves between them, from the generated extracts to the SQLite history table, the checks and the command line.

```mermaid
flowchart TB
    subgraph Inputs["Inputs"]
        GEN["generate and write_dataset<br/>generate.py, seeded"]
        EXT[("extract_YYYY-MM-DD.csv<br/>one messy file per day")]
        TRUTH[("truth_events.csv<br/>the real history")]
    end

    subgraph Ingest["Ingestion, loader.py"]
        PARSE["parse_rows<br/>tidy, hash, reject bad rows"]
        STAGE["stage<br/>drop duplicates, last row wins"]
        APPLY["apply_changes<br/>one transaction per file"]
    end

    subgraph Store["Storage, dim.db SQLite, schema.py"]
        direction LR
        LOG[("change_log<br/>one row per customer and moment")]
        AUDIT[("load_audit<br/>file hash and counts")]
    end

    subgraph Core["Core logic, loader.py"]
        SYNC["_sync_key and build_timeline<br/>rebuild touched customers by updated_at"]
    end

    subgraph Hist["History table, dim.db SQLite"]
        DIM[("dim_customer<br/>SCD2 history table")]
    end

    subgraph Checks["Checks, checks.py"]
        direction LR
        RUN["run_checks<br/>six SQL rules"]
        IDEM["check_idempotent<br/>re-run writes 0 rows"]
        REC["reconcile_with_truth<br/>point-in-time lookups"]
    end

    subgraph Out["Interfaces"]
        Q["as_of, as_of_table, history<br/>queries.py"]
        CLI["scd2 CLI, cli.py<br/>generate, load, check, history, as-of, demo"]
        CI["GitHub Actions CI<br/>pytest, demo, CLI round trip"]
    end

    SF["sql/snowflake_scd2.sql<br/>stream, MERGE, task"]

    GEN --> EXT
    GEN --> TRUTH
    EXT --> PARSE
    PARSE --> STAGE
    STAGE --> APPLY
    APPLY -- "new changes only" --> LOG
    APPLY -- "one row per load" --> AUDIT
    LOG --> SYNC
    SYNC -- "write only the differences" --> DIM
    DIM --> RUN
    DIM --> IDEM
    DIM --> REC
    TRUTH --> REC
    DIM --> Q
    RUN --> CLI
    IDEM --> CLI
    REC --> CLI
    Q --> CLI
    CLI --> CI
    SF -. "same pattern in Snowflake, reference only" .-> DIM
```

The generator writes one messy CSV per day plus `truth_events.csv`, the answer key of what really happened. The loader parses, tidies and stages each file, then adds only new changes to `change_log` and records the load in `load_audit`. For every customer that got something new, the timeline is rebuilt from the full log in time order and only the rows that differ are written to `dim_customer`. The checks, the point-in-time queries and the CLI all read from `dim_customer`, and CI runs the tests, the demo and a generate, load and check round trip.

### Step-by-step flow

What happens when one daily extract is loaded and then checked.

```mermaid
flowchart TD
    S(["Start: daily extract CSV"]) --> P["Read each row"]
    P --> D1{"Customer id, time and op readable?"}
    D1 -- "no" --> REJ["Reject the row with a reason"]
    D1 -- "yes" --> T["Tidy values and fingerprint them with a hash"]
    REJ --> ST["Stage: group rows by customer and updated_at"]
    T --> ST
    ST --> D2{"Same moment, different values?"}
    D2 -- "yes" --> W["Last row in the file wins"]
    D2 -- "no" --> D3
    W --> D3{"Already in change_log with the same hash?"}
    D3 -- "yes" --> SK["Skip it, already loaded"]
    D3 -- "no" --> UP["Upsert into change_log"]
    SK --> D4{"Any customer got a new change?"}
    UP --> D4
    D4 -- "no" --> NOOP["0 rows written, the re-run is a no-op"]
    D4 -- "yes" --> RB["Rebuild each touched customer from the log in time order, merging back-to-back identical versions"]
    RB --> WR["Write only the rows that differ to dim_customer"]
    NOOP --> AU["Record counts in load_audit and commit"]
    WR --> AU
    AU --> CH["scd2 check: six SQL rules, plus truth_events.csv if given"]
    CH --> D5{"Every check passes?"}
    D5 -- "yes" --> OK(["Exit 0"])
    D5 -- "no" --> BAD(["Exit 1, CI goes red"])
```

Rows with an unreadable id, time or op code are set aside with a reason instead of stopping the load. A change already held in `change_log` with the same hash is skipped, which is why running the same file twice writes 0 rows. Only customers with a new change are rebuilt, and the rebuild always sorts the full log by `updated_at`, so late rows land in the right place whatever order the files arrive in. `scd2 check` exits with 1 if any check fails, which is what turns CI red.

## Run it

```bash
python -m pip install -e ".[test]"
scd2 demo
```

The demo generates 10 days of extracts for 40 fictional customers, loads them, re-runs the last file, runs every check, compares with the source's real history, reloads everything in a random order, and prints one customer's history:

```
3. Re-ran extract_2026-12-10.csv: 0 rows written (idempotent)

4. Checks on the history table:
  PASS       one_current_row_per_key: Every customer has exactly one current row.
  PASS       valid_ranges: Every version starts before it ends.
  PASS       no_overlaps: No two versions of a customer cover the same moment.
  PASS       no_gaps: Each version ends exactly where the next one starts.
  PASS       current_row_is_open_ended: The current row, and only the current row, has no end date.
  PASS       no_redundant_versions: Two back-to-back versions never hold the same values.

5. Compared with the source's real history: 276/276 point-in-time lookups match
6. Loaded the same files in a random order: history is identical
```

Step by step:

```bash
scd2 generate --out data --days 10 --customers 40 --seed 7
scd2 load --db dim.db data/extract_*.csv
scd2 check --db dim.db --truth data/truth_events.csv
scd2 history 10 --db dim.db                   # every version of customer 10
scd2 as-of 2026-12-03 --customer 10 --db dim.db  # what they looked like at the end of Dec 3
scd2 as-of 2026-12-03 --db dim.db             # the whole table as of that day
python -m pytest -q
```

## How a load works

1. **Parse** each row, rejecting the ones that can't be read.
2. **Tidy and fingerprint**: squash spaces, lower-case email and tier, hash the values.
3. **Stage**: drop exact duplicates; settle same-moment conflicts (last row wins).
4. **Log**: store each new change in `change_log`, keyed by (customer, `updated_at`). A change already in the log is skipped, which is what makes re-runs safe.
5. **Rebuild** the timeline for each customer that got something new: sort their changes by time, merge back-to-back identical ones, then set `valid_to` to the next version's start and `is_current` on the last one.
6. **Write only the difference** from what is in the table, in one transaction, keeping existing surrogate keys where it can. Every load is recorded in `load_audit`.

Because step 5 always rebuilds from the full log in time order, the result does not depend on the order files arrive in.

## The Snowflake version

[`sql/snowflake_scd2.sql`](sql/snowflake_scd2.sql) shows the warehouse pattern (written for reference, not run against a Snowflake account here):

- extracts land in a raw table, and a **stream** tracks which rows are new;
- a **MERGE** closes the current row and inserts the new one in a single statement, using the "union the changes twice" trick:

```sql
SELECT customer_id AS merge_key, * FROM changed   -- matches the current row: close it
UNION ALL
SELECT NULL        AS merge_key, * FROM changed   -- never matches: insert as the new current row
```

- only the NULL-key copy may insert (`WHEN NOT MATCHED AND s.merge_key IS NULL`), so a brand-new customer is inserted once;
- a **task** runs it whenever the stream has data;
- the same checks, as Snowflake SQL.

### Late rows in Snowflake

The plain MERGE covers in-order changes and skips late rows. Ways to handle them:

1. **Rebuild affected keys** from a raw change-history table (like `change_log` here), computing `valid_to` with `LEAD(updated_at) OVER (PARTITION BY customer_id ORDER BY updated_at)`. Simple and correct; surrogate keys change for those customers.
2. **Split the version** whose range contains the late timestamp and insert the late version between. This is what the Python loader does, keeping surrogate keys stable.
3. **A dynamic table** defined over the full change history, which Snowflake keeps refreshed. Easiest to reason about; the costs are recomputation and target lag.

## Layout

```
scd2/
  loader.py     parse, tidy, stage, log, rebuild timeline, write differences
  checks.py     the six SQL checks, idempotency, comparison with the source history
  queries.py    as_of, as_of_table, history
  generate.py   seeded fictional extracts with late rows, duplicates, conflicts, deletes
  schema.py     dim_customer, change_log, load_audit
  cli.py        scd2 generate | load | check | history | as-of | demo
sql/snowflake_scd2.sql
tests/          53 tests
```

All data is generated and fictional. MIT licensed.
