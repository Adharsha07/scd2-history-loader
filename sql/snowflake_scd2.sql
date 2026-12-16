-- ============================================================================
-- SCD Type 2 in Snowflake: the same idea as the Python loader, warehouse-style.
--
-- Written for reference and not run against a Snowflake account in this repo.
-- Object names (raw, dim, transform_wh) are placeholders.
-- ============================================================================

-- 1. Landing table: each daily extract is appended here (COPY INTO, Snowpipe...).
CREATE TABLE IF NOT EXISTS raw.customer_extract (
    customer_id  NUMBER,
    name         STRING,
    email        STRING,
    city         STRING,
    tier         STRING,
    updated_at   TIMESTAMP_NTZ,
    op           STRING,            -- 'U' upsert, 'D' delete
    _file_name   STRING,
    _loaded_at   TIMESTAMP_LTZ DEFAULT CURRENT_TIMESTAMP()
);

-- 2. A stream remembers which landing rows have not been processed yet.
--    Reading it inside a DML statement that commits moves its offset forward,
--    so each row is merged once.
CREATE STREAM IF NOT EXISTS raw.customer_extract_stream
    ON TABLE raw.customer_extract
    APPEND_ONLY = TRUE;

-- 3. The history (dimension) table.
CREATE TABLE IF NOT EXISTS dim.dim_customer (
    customer_sk  NUMBER AUTOINCREMENT,
    customer_id  NUMBER        NOT NULL,
    name         STRING,
    email        STRING,
    city         STRING,
    tier         STRING,
    row_hash     STRING        NOT NULL,
    valid_from   TIMESTAMP_NTZ NOT NULL,
    valid_to     TIMESTAMP_NTZ NOT NULL,   -- '9999-12-31' while current
    is_current   BOOLEAN       NOT NULL,
    is_deleted   BOOLEAN       NOT NULL
);

-- 4. The classic SCD2 MERGE, wrapped in a procedure so a task can call it.
--    Each changed customer appears twice in the source:
--      merge_key = customer_id -> matches the current row and closes it
--      merge_key = NULL        -> never matches, so it is inserted as the new current row
--    This handles the everyday case: changes that arrive in order.
--    Late rows (updated_at before the current version started) are filtered
--    out here and need a backfill step; see "Late rows in Snowflake" in README.md.
CREATE OR REPLACE PROCEDURE dim.merge_dim_customer()
RETURNS STRING
LANGUAGE SQL
AS
$$
BEGIN
    MERGE INTO dim.dim_customer d
    USING (
        WITH src AS (
            SELECT
                customer_id,
                REGEXP_REPLACE(TRIM(name), '\\s+', ' ')  AS name,
                LOWER(TRIM(email))                       AS email,
                REGEXP_REPLACE(TRIM(city), '\\s+', ' ')  AS city,
                LOWER(TRIM(tier))                        AS tier,
                updated_at,
                UPPER(op)                                AS op,
                IFF(UPPER(op) = 'D', 'DELETED',
                    SHA2(CONCAT_WS('|', REGEXP_REPLACE(TRIM(name), '\\s+', ' '), LOWER(TRIM(email)),
                                           REGEXP_REPLACE(TRIM(city), '\\s+', ' '), LOWER(TRIM(tier))), 256)
                ) AS row_hash
            FROM raw.customer_extract_stream
            -- Duplicates and same-moment conflicts: keep one row per customer,
            -- the newest change (and the last-loaded row on a tie).
            QUALIFY ROW_NUMBER() OVER (
                PARTITION BY customer_id ORDER BY updated_at DESC, _loaded_at DESC) = 1
        ),
        changed AS (
            SELECT s.*
            FROM src s
            LEFT JOIN dim.dim_customer d
                   ON d.customer_id = s.customer_id AND d.is_current
            WHERE (d.customer_id IS NULL AND s.op <> 'D')                         -- brand new customer
               OR (d.customer_id IS NOT NULL
                   AND d.row_hash <> s.row_hash                                   -- values really changed
                   AND s.updated_at > d.valid_from)                               -- and not a late row
        )
        SELECT customer_id AS merge_key, * FROM changed
        UNION ALL
        SELECT NULL        AS merge_key, * FROM changed
    ) s
    ON d.customer_id = s.merge_key AND d.is_current
    WHEN MATCHED THEN UPDATE SET
        d.valid_to   = s.updated_at,
        d.is_current = FALSE
    -- Only the NULL-key copy inserts. A brand-new customer also appears with a
    -- real key that matches nothing, and must not be inserted twice.
    WHEN NOT MATCHED AND s.merge_key IS NULL THEN INSERT
        (customer_id, name, email, city, tier, row_hash, valid_from, valid_to, is_current, is_deleted)
    VALUES
        (s.customer_id,
         IFF(s.op = 'D', NULL, s.name), IFF(s.op = 'D', NULL, s.email),
         IFF(s.op = 'D', NULL, s.city), IFF(s.op = 'D', NULL, s.tier),
         s.row_hash, s.updated_at, '9999-12-31'::TIMESTAMP_NTZ, TRUE, s.op = 'D');
    RETURN 'rows affected: ' || SQLROWCOUNT;
END;
$$;

-- 5. Run it automatically whenever new rows land.
CREATE OR REPLACE TASK dim.load_dim_customer
    WAREHOUSE = transform_wh
    SCHEDULE  = '60 MINUTE'
    WHEN SYSTEM$STREAM_HAS_DATA('raw.customer_extract_stream')
AS
    CALL dim.merge_dim_customer();

ALTER TASK dim.load_dim_customer RESUME;

-- 6. Point-in-time question: what did customer 12 look like at the end of Dec 3?
SELECT *
FROM dim.dim_customer
WHERE customer_id = 12
  AND valid_from <= '2026-12-03 23:59:59'
  AND valid_to   >  '2026-12-03 23:59:59';

-- 7. The same checks the Python project runs, as warehouse queries.
-- Exactly one current row per customer
SELECT customer_id FROM dim.dim_customer
GROUP BY customer_id HAVING COUNT_IF(is_current) <> 1;

-- No gaps or overlaps: each version ends where the next starts
SELECT customer_id, valid_from, valid_to, next_from
FROM (SELECT customer_id, valid_from, valid_to,
             LEAD(valid_from) OVER (PARTITION BY customer_id ORDER BY valid_from) AS next_from
      FROM dim.dim_customer)
WHERE next_from IS NOT NULL AND next_from <> valid_to;

-- No back-to-back versions with the same values
SELECT customer_id, valid_from
FROM dim.dim_customer
QUALIFY LAG(row_hash) OVER (PARTITION BY customer_id ORDER BY valid_from) = row_hash;
