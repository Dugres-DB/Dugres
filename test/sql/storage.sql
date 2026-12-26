\set ON_ERROR_STOP on
-- Byte-level immutable-file fixtures use the direct producer. The default
-- pending producer is exercised by delta_store_acceptance.py and SQL clients.
SET dugres.delta_store=off;

-- Compare PostgreSQL Datums after type binary I/O, including TOAST and values
-- whose in-memory representation is not an integer Datum (date and numeric).
CREATE TABLE de_storage_heap (
    id bigint, removed text, i2 smallint, i4 integer, i8 bigint,
    amount numeric, day date, moment timestamptz, enabled boolean,
    note text, payload bytea, document jsonb, items integer[], all_null integer
);
CREATE TABLE de_storage_col (LIKE de_storage_heap) USING colstore;
ALTER TABLE de_storage_heap DROP COLUMN removed;
ALTER TABLE de_storage_col DROP COLUMN removed;
INSERT INTO de_storage_heap
SELECT n,
       (ARRAY[-32768,-129,-128,-1,0,127,128,32767,NULL]::smallint[])[n % 9 + 1],
       (ARRAY[-2147483648,-32769,-32768,32767,32768,2147483647,NULL]::integer[])[n % 7 + 1],
       (ARRAY['-9223372036854775808','-2147483649','2147483648','9223372036854775807',NULL]::bigint[])[n % 5 + 1],
       (ARRAY['NaN','Infinity','-Infinity','123456789012345678901234567890.000001',NULL]::numeric[])[n % 5 + 1],
       (ARRAY['-infinity','infinity','0001-01-01 BC','2000-02-29',NULL]::date[])[n % 5 + 1],
       (ARRAY['-infinity','infinity','2000-02-29 12:34:56.123456+00',NULL]::timestamptz[])[n % 4 + 1],
       CASE WHEN n % 3 = 0 THEN NULL ELSE n % 2 = 0 END,
       CASE WHEN n % 7 = 0 THEN NULL ELSE repeat('TOAST value ' || n || ' ', CASE WHEN n = 1 THEN 100000 ELSE 6000 END) END,
       decode(repeat(md5(n::text), 120), 'hex'),
       jsonb_build_object('row', n, 'enabled', n % 2 = 0, 'missing', NULL),
       ARRAY[n, NULL, -n], NULL
FROM generate_series(1, 45) AS n;
INSERT INTO de_storage_col SELECT * FROM de_storage_heap;
ALTER TABLE de_storage_heap ADD COLUMN added text DEFAULT 'historical default';
ALTER TABLE de_storage_col ADD COLUMN added text DEFAULT 'historical default';
INSERT INTO de_storage_heap (id, note, added) VALUES (46, 'new schema', 'new value');
INSERT INTO de_storage_col (id, note, added) VALUES (46, 'new schema', 'new value');

DO $$
DECLARE anchor_value bytea;
        detail jsonb;
BEGIN
    IF EXISTS (
        (SELECT * FROM de_storage_heap EXCEPT ALL SELECT * FROM de_storage_col)
        UNION ALL
        (SELECT * FROM de_storage_col EXCEPT ALL SELECT * FROM de_storage_heap)
    ) THEN
        RAISE EXCEPTION 'Typed column storage differs from heap Datums';
    END IF;
    FOR anchor_value IN
        SELECT anchor FROM dugres_internal.segments WHERE table_oid = 'de_storage_col'::regclass
    LOOP
        detail := dugres_segment_info(anchor_value);
        IF (detail->>'rows')::integer < 1 OR (detail->>'columns')::integer NOT IN (14,15) THEN
            RAISE EXCEPTION 'Invalid column segment information: %', detail;
        END IF;
        BEGIN
            PERFORM dugres_segment_info(set_byte(anchor_value, octet_length(anchor_value) - 1,
                                                get_byte(anchor_value, octet_length(anchor_value) - 1) # 1));
            RAISE EXCEPTION 'Segment checksum corruption was accepted';
        EXCEPTION WHEN data_corrupted THEN NULL;
        END;
        BEGIN
            PERFORM dugres_segment_info(substring(anchor_value FROM 1 FOR 64));
            RAISE EXCEPTION 'Truncated segment was accepted';
        EXCEPTION WHEN data_corrupted THEN NULL;
        END;
        -- A failed parse must not poison the backend's next valid parse.
        PERFORM dugres_segment_info(anchor_value);
    END LOOP;
    IF anchor_value IS NULL THEN
        RAISE EXCEPTION 'Column rows did not produce transactional recovery anchors';
    END IF;
END
$$;

-- Exercise RLE expansion and NULL placeholders in a single COPY batch.
CREATE TABLE de_storage_runs (value integer) USING colstore;
COPY de_storage_runs FROM STDIN;
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
\N
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
7
\.
DO $$
BEGIN
    IF (SELECT count(*) FROM de_storage_runs) <> 64 OR
       (SELECT count(value) FROM de_storage_runs) <> 63 OR
       (SELECT sum(value) FROM de_storage_runs) <> 441 THEN
        RAISE EXCEPTION 'Integer runs or NULL values were not restored';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM dugres_internal.segments s,
             LATERAL jsonb_array_elements(dugres_segment_info(s.anchor)->'column_blocks') b
        WHERE s.table_oid = 'de_storage_runs'::regclass AND b->>'encoding' = '2'
    ) THEN
        RAISE EXCEPTION 'COPY did not produce a run-length encoded integer column';
    END IF;
END
$$;

SET dugres.segment_cache_mb = 1;
DO $$
BEGIN
    IF EXISTS (
        (SELECT * FROM de_storage_heap EXCEPT ALL SELECT * FROM de_storage_col)
        UNION ALL
        (SELECT * FROM de_storage_col EXCEPT ALL SELECT * FROM de_storage_heap)
    ) THEN
        RAISE EXCEPTION 'Small cache changed row values';
    END IF;
    IF (SELECT coalesce(sum(total_bytes), 0) > 1024 * 1024
        FROM pg_backend_memory_contexts
        WHERE name IN ('DUGRES decoded segment cache', 'DUGRES recovery candidate')) THEN
        RAISE EXCEPTION 'Retained decoded cache exceeds its configured bound';
    END IF;
END
$$;
RESET dugres.segment_cache_mb;
-- Domain receive constraints can run nested colstore queries. The outer
-- decoded segment must stay alive while a nested read changes the cache.
CREATE FUNCTION de_storage_domain_check(text) RETURNS boolean
LANGUAGE plpgsql VOLATILE AS $$
BEGIN
    PERFORM value FROM de_storage_runs LIMIT 1;
    PERFORM set_config('dugres.segment_cache_mb', '1', true);
    RETURN true;
END
$$;
CREATE DOMAIN de_storage_domain AS text CHECK (de_storage_domain_check(VALUE));
CREATE TABLE de_storage_domain_rows (payload de_storage_domain, tail bigint) USING colstore;
INSERT INTO de_storage_domain_rows VALUES (repeat('domain datum ', 6000), 99);
DO $$
BEGIN
    IF NOT (SELECT payload = repeat('domain datum ', 6000) AND tail = 99
            FROM de_storage_domain_rows) THEN
        RAISE EXCEPTION 'Nested domain receive changed the outer row';
    END IF;
END
$$;
DROP TABLE de_storage_domain_rows;
DROP DOMAIN de_storage_domain;
DROP FUNCTION de_storage_domain_check(text);
DROP TABLE de_storage_runs, de_storage_col, de_storage_heap;
RESET dugres.delta_store;
