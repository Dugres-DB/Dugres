\set ON_ERROR_STOP on
-- Run against PostgreSQL 18 with the extension and companion engine installed.
CREATE EXTENSION IF NOT EXISTS dugres;
SET max_parallel_workers_per_gather = 0;
SET enable_indexscan = off;
SET enable_bitmapscan = off;
SET jit = off;
SET dugres.enabled = on;

CREATE TEMP TABLE de_plan_input (g integer, v integer, b bigint, note text);
INSERT INTO de_plan_input VALUES
    (1, 10, 9223372036854775807, 'a'),
    (1, NULL, 9223372036854775807, 'a'),
    (2, -7, -4, 'b'), (2, 3, NULL, 'b'),
    (NULL, 6, 9, 'c'), (NULL, NULL, NULL, 'c');

SET dugres.enabled = off;
CREATE TEMP TABLE de_plan_expected AS
SELECT g, count(*), count(v) AS nonnull, sum(v), sum(b) AS wide_sum,
       min(v), max(v), min(b) AS low_bigint, max(b) AS high_bigint
FROM de_plan_input
WHERE (v >= -7 OR v IS NULL) AND g IS DISTINCT FROM 999
GROUP BY g;
SET dugres.enabled = on;
-- IS DISTINCT FROM is intentionally outside the offload whitelist. Its native
-- equivalent below exercises the engine's three-valued comparison/null logic.
CREATE TEMP TABLE de_plan_actual AS
SELECT g, count(*), count(v) AS nonnull, sum(v), sum(b) AS wide_sum,
       min(v), max(v), min(b) AS low_bigint, max(b) AS high_bigint
FROM de_plan_input
WHERE (v >= -7 OR v IS NULL) AND (g <> 999 OR g IS NULL)
GROUP BY g;

DO $$
DECLARE p json;
BEGIN
    IF EXISTS ((TABLE de_plan_expected EXCEPT ALL TABLE de_plan_actual)
               UNION ALL (TABLE de_plan_actual EXCEPT ALL TABLE de_plan_expected)) THEN
        RAISE EXCEPTION 'Engine grouped integer SQL differs from PostgreSQL';
    END IF;
    EXECUTE 'EXPLAIN (ANALYZE, VERBOSE, FORMAT JSON, COSTS OFF) SELECT g, count(*), count(v), sum(v), sum(b), min(v), max(v) FROM de_plan_input WHERE v >= -7 OR v IS NULL GROUP BY g ORDER BY g'
        INTO p;
    IF p::text NOT LIKE '%DugresAggregate%' OR
       p::text NOT LIKE '%engine: PostgreSQL TableAM scan%' THEN
        RAISE EXCEPTION 'Standard aggregate did not execute through the engine: %', p;
    END IF;
    IF (SELECT sum(b) FROM de_plan_input WHERE g = 1) <>
       18446744073709551614::numeric THEN
        RAISE EXCEPTION 'SUM(bigint) lost exact decimal128 output';
    END IF;
    IF (SELECT count(*) FROM de_plan_input WHERE v IS NULL) <> 2 OR
       (SELECT count(v) FROM de_plan_input WHERE g = 1) <> 1 THEN
        RAISE EXCEPTION 'Count/null semantics differ';
    END IF;
    IF (SELECT sum(v) FROM de_plan_input WHERE v > 100) IS NOT NULL OR
       (SELECT count(*) FROM de_plan_input WHERE v > 100) <> 0 THEN
        RAISE EXCEPTION 'Empty aggregate semantics differ';
    END IF;
    EXECUTE 'EXPLAIN (ANALYZE, FORMAT JSON) SELECT avg(v) FROM de_plan_input' INTO p;
    IF p::text NOT LIKE '%streaming vexd partial aggregates%' OR
       (SELECT avg(v) FROM de_plan_input) <> 3::numeric THEN
        RAISE EXCEPTION 'Partial AVG did not retain PostgreSQL numeric division: %', p;
    END IF;
    EXECUTE 'EXPLAIN (FORMAT JSON) SELECT note, count(*) FROM de_plan_input GROUP BY note' INTO p;
    IF p::text LIKE '%DugresAggregate%' THEN
        RAISE EXCEPTION 'Unsupported text grouping did not retain PostgreSQL';
    END IF;
    EXECUTE 'EXPLAIN (FORMAT JSON) SELECT count(*) FROM de_plan_input WHERE random() >= 0' INTO p;
    IF p::text LIKE '%DugresAggregate%' THEN
        RAISE EXCEPTION 'Volatile qualification was offloaded';
    END IF;
END $$;

-- Preserve Sorted Agg's parent-visible group ordering, including NULL placement.
SET enable_hashagg = off;
DO $$
DECLARE p json; r record; seen integer[] := ARRAY[]::integer[];
BEGIN
    FOR r IN SELECT g, sum(v) FROM de_plan_input GROUP BY g ORDER BY g DESC NULLS FIRST LOOP
        seen := array_append(seen, coalesce(r.g, -99));
    END LOOP;
    IF seen <> ARRAY[-99, 2, 1] THEN
        RAISE EXCEPTION 'Sorted engine aggregate changed group ordering: %', seen;
    END IF;
    EXECUTE 'EXPLAIN (ANALYZE, FORMAT JSON, COSTS OFF) SELECT g, sum(v) FROM de_plan_input GROUP BY g ORDER BY g DESC NULLS FIRST'
        INTO p;
    IF p::text NOT LIKE '%engine: PostgreSQL TableAM scan%' THEN
        RAISE EXCEPTION 'Sorted aggregate did not execute through the engine: %', p;
    END IF;
END $$;
RESET enable_hashagg;

-- Logical tuple extraction must see our writes and respect rolled-back changes.
BEGIN;
UPDATE de_plan_input SET v = v + 100 WHERE g = 1;
SAVEPOINT de_plan_save;
DELETE FROM de_plan_input WHERE g = 2;
ROLLBACK TO SAVEPOINT de_plan_save;
DO $$
BEGIN
    IF (SELECT sum(v) FROM de_plan_input) <> 112 OR
       (SELECT count(*) FROM de_plan_input) <> 6 THEN
        RAISE EXCEPTION 'Offload violated the PostgreSQL MVCC snapshot';
    END IF;
END $$;
ROLLBACK;

-- Bounded global batches stream past their per-exchange row limit.
CREATE TEMP TABLE de_plan_large AS
SELECT i::integer AS v FROM generate_series(1, 33000) AS i;
DO $$
DECLARE p json;
BEGIN
    EXECUTE 'EXPLAIN (ANALYZE, FORMAT JSON, COSTS OFF) SELECT count(*) FROM de_plan_large'
        INTO p;
    IF p::text NOT LIKE '%streaming vexd partial aggregates%' OR
       p::text NOT LIKE '%"DUGRES Input Batches": 2%' THEN
        RAISE EXCEPTION 'Large global source did not stream two bounded batches: %', p;
    END IF;
    IF (SELECT count(*) FROM de_plan_large) <> 33000 THEN
        RAISE EXCEPTION 'Streaming global aggregate returned a partial result';
    END IF;
END $$;

-- Rtable permissions and row security continue to be checked by PostgreSQL.
CREATE TABLE de_plan_secure (g integer, v integer);
INSERT INTO de_plan_secure SELECT g, v FROM de_plan_input;
CREATE ROLE de_plan_reader;
GRANT SELECT ON de_plan_secure TO de_plan_reader;
ALTER TABLE de_plan_secure ENABLE ROW LEVEL SECURITY;
CREATE POLICY de_plan_policy ON de_plan_secure TO de_plan_reader USING (g = 1);
SET ROLE de_plan_reader;
DO $$
DECLARE p json;
BEGIN
    EXECUTE 'EXPLAIN (ANALYZE, FORMAT JSON, COSTS OFF) SELECT count(*) FROM de_plan_secure' INTO p;
    IF p::text LIKE '%DugresAggregate%' THEN
        RAISE EXCEPTION 'RLS qualification was offloaded';
    END IF;
    IF (SELECT count(*) FROM de_plan_secure) <> 2 THEN
        RAISE EXCEPTION 'Row security result changed';
    END IF;
END $$;
RESET ROLE;
REVOKE SELECT ON de_plan_secure FROM de_plan_reader;
SET ROLE de_plan_reader;
DO $$
BEGIN
    BEGIN
        PERFORM count(*) FROM de_plan_secure;
        RAISE EXCEPTION 'Permission-denied relation was readable';
    EXCEPTION WHEN insufficient_privilege THEN
        NULL;
    END;
END $$;
RESET ROLE;
DROP TABLE de_plan_secure;
DROP ROLE de_plan_reader;

CREATE TABLE de_plan_column (g integer, v integer, b bigint) USING colstore;
INSERT INTO de_plan_column SELECT g, v, b FROM de_plan_input;
DO $$
DECLARE p json;
BEGIN
    EXECUTE 'EXPLAIN (ANALYZE, FORMAT JSON, COSTS OFF) SELECT g, count(*), sum(v), sum(b) FROM de_plan_column GROUP BY g'
        INTO p;
    IF p::text NOT LIKE '%engine: PostgreSQL TableAM scan%' THEN
        RAISE EXCEPTION 'Column TableAM tuples did not reach the engine: %', p;
    END IF;
END $$;
DROP TABLE de_plan_column, de_plan_large, de_plan_actual, de_plan_expected, de_plan_input;
RESET enable_indexscan;
RESET enable_bitmapscan;
RESET max_parallel_workers_per_gather;
RESET jit;
SELECT 'Planner CustomScan checks passed' AS result;
