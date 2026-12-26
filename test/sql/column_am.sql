\set ON_ERROR_STOP on
CREATE EXTENSION IF NOT EXISTS dugres;
SET max_parallel_maintenance_workers = 0;
CREATE TABLE de_am (id bigint PRIMARY KEY, value bigint NOT NULL, payload text,
                    CHECK (value >= 0)) USING colstore;
INSERT INTO de_am VALUES (1, 10, 'first'), (2, 20, 'second');
CREATE UNIQUE INDEX de_am_value ON de_am(value);
CREATE INDEX de_am_expression ON de_am((lower(payload))) WHERE value >= 20;
UPDATE de_am SET id = 11, value = 110, payload = 'updated' WHERE id = 1;
SET enable_seqscan = off;
DO $$
BEGIN
    IF EXISTS (SELECT FROM de_am WHERE id = 1 OR value = 10) THEN
        RAISE EXCEPTION 'Indexed update retained an obsolete key';
    END IF;
    IF (SELECT payload FROM de_am WHERE id = 11) IS DISTINCT FROM 'updated' THEN
        RAISE EXCEPTION 'Indexed update did not reconstruct the logical row';
    END IF;
    IF (SELECT id FROM de_am WHERE lower(payload) = 'updated' AND value >= 20) <> 11 THEN
        RAISE EXCEPTION 'Expression or partial index differs';
    END IF;
END $$;
RESET enable_seqscan;
INSERT INTO de_am VALUES (11, 999, 'conflict') ON CONFLICT (id)
DO UPDATE SET payload = 'upserted';
BEGIN;
UPDATE de_am SET value = 500 WHERE id = 11;
SAVEPOINT before_delete;
DELETE FROM de_am;
ROLLBACK TO SAVEPOINT before_delete;
ROLLBACK;
COPY de_am FROM STDIN WITH (FORMAT csv);
3,30,third
4,40,fourth
\.
VACUUM (FREEZE, ANALYZE) de_am;
DO $$
BEGIN
    IF (SELECT array_agg(id ORDER BY id) FROM de_am) <> ARRAY[2,3,4,11]::bigint[] THEN
        RAISE EXCEPTION 'Column directory differs after rollback, COPY or freezing';
    END IF;
    IF (SELECT payload FROM de_am WHERE id = 11) IS DISTINCT FROM 'upserted' THEN
        RAISE EXCEPTION 'Committed upsert did not survive freezing';
    END IF;
    BEGIN
        INSERT INTO de_am VALUES (5, -1, 'bad');
        RAISE EXCEPTION 'Logical CHECK constraint was skipped';
    EXCEPTION WHEN check_violation THEN NULL;
    END;
END $$;
ALTER TABLE de_am ADD COLUMN added text DEFAULT 'default';
DO $$ BEGIN
    IF EXISTS (SELECT FROM de_am WHERE added IS DISTINCT FROM 'default') THEN
        RAISE EXCEPTION 'Added-column default was not reconstructed';
    END IF;
END $$;
DO $$ BEGIN
    BEGIN
        ALTER TABLE de_am ALTER COLUMN payload TYPE varchar;
        RAISE EXCEPTION 'Binary-coercible type alteration was accepted';
    EXCEPTION WHEN feature_not_supported THEN NULL;
    END;
    IF (SELECT payload FROM de_am WHERE id = 11) IS DISTINCT FROM 'upserted' THEN
        RAISE EXCEPTION 'Rejected type alteration damaged stored payload';
    END IF;
END $$;
TRUNCATE de_am;
INSERT INTO de_am VALUES (1, 1, 'recycled', 'new');
DO $$ BEGIN
    IF (SELECT payload FROM de_am) IS DISTINCT FROM 'recycled' THEN
        RAISE EXCEPTION 'TID recycling read an obsolete segment';
    END IF;
END $$;
DO $$ BEGIN
    BEGIN
        CREATE TEMP TABLE de_am_rejected_temp(id integer) USING colstore;
        RAISE EXCEPTION 'Temporary colstore storage was accepted';
    EXCEPTION WHEN feature_not_supported THEN NULL;
    END;
    BEGIN
        CREATE UNLOGGED TABLE de_am_rejected_unlogged(id integer) USING colstore;
        RAISE EXCEPTION 'Unlogged colstore storage was accepted';
    EXCEPTION WHEN feature_not_supported THEN NULL;
    END;
END $$;
DROP TABLE de_am;
SELECT 'Column directory and logical index checks passed' AS result;
