\set ON_ERROR_STOP on

CREATE EXTENSION IF NOT EXISTS dugres;

DO $$
BEGIN
    IF dugres_version() IS DISTINCT FROM 'DUGRES development' THEN
        RAISE EXCEPTION 'Unexpected version';
    END IF;
    IF dugres_status()->>'storage' IS DISTINCT FROM 'immutable-column-segments' THEN
        RAISE EXCEPTION 'Storage status must identify immutable column segments';
    END IF;
    IF dugres_sum(ARRAY[1, NULL, -2, 10]::bigint[]) IS DISTINCT FROM 9::bigint THEN
        RAISE EXCEPTION 'Engine sum mismatch';
    END IF;
    IF dugres_count(ARRAY[1, NULL, -2, 10]::bigint[]) IS DISTINCT FROM 3::bigint THEN
        RAISE EXCEPTION 'Engine count mismatch';
    END IF;
    IF dugres_sum(ARRAY[]::bigint[]) IS NOT NULL THEN
        RAISE EXCEPTION 'Empty sum must be NULL';
    END IF;
    IF dugres_sum(ARRAY[NULL, NULL]::bigint[]) IS NOT NULL THEN
        RAISE EXCEPTION 'All-NULL sum must be NULL';
    END IF;
    IF dugres_count(ARRAY[]::bigint[]) IS DISTINCT FROM 0::bigint THEN
        RAISE EXCEPTION 'Empty count must be zero';
    END IF;
    IF dugres_sum(ARRAY['-9223372036854775808']::bigint[]) IS DISTINCT FROM
       '-9223372036854775808'::bigint THEN
        RAISE EXCEPTION 'Signed minimum was not preserved';
    END IF;
    BEGIN
        PERFORM dugres_sum(ARRAY['9223372036854775807', '1']::bigint[]);
        RAISE EXCEPTION 'Overflow was accepted';
    EXCEPTION WHEN external_routine_exception THEN
        NULL;
    END;
END
$$;

SET dugres.socket_path = '/tmp/dugres-test-missing.sock';
DO $$
BEGIN
    BEGIN
        PERFORM dugres_sum(ARRAY[1]::bigint[]);
        RAISE EXCEPTION 'Unavailable engine was silently accepted';
    EXCEPTION WHEN connection_failure THEN
        NULL;
    END;
END
$$;
RESET dugres.socket_path;

CREATE TABLE de_heap (id bigint PRIMARY KEY, value bigint, owner_name text);
CREATE TABLE de_colstore (LIKE de_heap INCLUDING ALL) USING colstore;
INSERT INTO de_heap
SELECT value, CASE WHEN value % 7 = 0 THEN NULL ELSE value * -3 END,
       CASE WHEN value % 2 = 0 THEN 'even' ELSE 'odd' END
FROM generate_series(1, 1000) AS value;
INSERT INTO de_colstore SELECT * FROM de_heap;

BEGIN;
UPDATE de_colstore SET value = value + 100 WHERE id <= 10;
SAVEPOINT before_delete;
DELETE FROM de_colstore WHERE id BETWEEN 11 AND 20;
ROLLBACK TO SAVEPOINT before_delete;
ROLLBACK;

BEGIN;
UPDATE de_colstore SET value = value + 1 WHERE id % 3 = 0;
UPDATE de_heap SET value = value + 1 WHERE id % 3 = 0;
DELETE FROM de_colstore WHERE id % 11 = 0;
DELETE FROM de_heap WHERE id % 11 = 0;
COMMIT;

COPY de_colstore FROM STDIN WITH (FORMAT csv);
1001,55,even
1002,,odd
\.
COPY de_heap FROM STDIN WITH (FORMAT csv);
1001,55,even
1002,,odd
\.

ANALYZE de_colstore;
VACUUM de_colstore;
CREATE INDEX de_colstore_value_idx ON de_colstore(value);

DO $$
DECLARE
    mismatches bigint;
    engine_sum bigint;
    heap_sum bigint;
BEGIN
    SELECT count(*) INTO mismatches FROM (
        (SELECT * FROM de_heap EXCEPT ALL SELECT * FROM de_colstore)
        UNION ALL
        (SELECT * FROM de_colstore EXCEPT ALL SELECT * FROM de_heap)
    ) AS differences;
    IF mismatches <> 0 THEN
        RAISE EXCEPTION 'Heap and column table differ';
    END IF;
    SELECT dugres_sum(array_agg(value)), sum(value)::bigint
    INTO engine_sum, heap_sum FROM de_colstore;
    IF engine_sum IS DISTINCT FROM heap_sum THEN
        RAISE EXCEPTION 'C++ engine and native sum differ';
    END IF;
    IF (SELECT count(*) FROM de_colstore c JOIN de_heap h USING (id)) <>
       (SELECT count(*) FROM de_heap) THEN
        RAISE EXCEPTION 'Mixed access method join mismatch';
    END IF;
    IF (SELECT count(*) FROM (
        SELECT id, row_number() OVER (PARTITION BY owner_name ORDER BY id)
        FROM de_colstore
    ) AS windows) <> (SELECT count(*) FROM de_heap) THEN
        RAISE EXCEPTION 'Native window fallback mismatch';
    END IF;
END
$$;

CREATE ROLE de_rls_reader;
GRANT USAGE ON SCHEMA public TO de_rls_reader;
GRANT SELECT ON de_colstore TO de_rls_reader;
ALTER TABLE de_colstore ENABLE ROW LEVEL SECURITY;
CREATE POLICY owner_filter ON de_colstore FOR SELECT TO de_rls_reader
USING (owner_name = 'even');
SET ROLE de_rls_reader;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM de_colstore WHERE owner_name <> 'even') THEN
        RAISE EXCEPTION 'Row security leaked a hidden row';
    END IF;
    IF (SELECT count(*) FROM de_colstore) = 0 THEN
        RAISE EXCEPTION 'Row security unexpectedly hid all allowed rows';
    END IF;
END
$$;
RESET ROLE;

DROP POLICY owner_filter ON de_colstore;
REVOKE SELECT ON de_colstore FROM de_rls_reader;
REVOKE USAGE ON SCHEMA public FROM de_rls_reader;
DROP ROLE de_rls_reader;
DROP TABLE de_colstore, de_heap;

SELECT 'PostgreSQL and engine integration checks passed' AS result;
