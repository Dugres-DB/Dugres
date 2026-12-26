-- SPDX-License-Identifier: MIT
-- Run on the disposable cluster created by tools/build-extensions.sh.
\set ON_ERROR_STOP on
\pset tuples_only on
\pset format unaligned

BEGIN;
SET pgaudit.log = 'none';
CREATE EXTENSION pgaudit;
CREATE EXTENSION vector;
CREATE EXTENSION hypopg;
CREATE EXTENSION pg_cron;
CREATE SCHEMA partman;
CREATE EXTENSION pg_partman SCHEMA partman;
CREATE EXTENSION pgtap;

-- pgAudit requires CREATE EXTENSION before enabling its audit classes.
SET pgaudit.log = 'ddl,write';
SET pgaudit.log_parameter = off;
CREATE SCHEMA dugres_components;
SET search_path = dugres_components, public, pg_catalog;

SELECT plan(14);
SELECT is((SELECT count(*) FROM pg_extension
           WHERE extname IN ('pgaudit', 'vector', 'hypopg', 'pg_cron', 'pg_partman', 'pgtap')),
          6::bigint, 'all six actual upstream extensions load');
SELECT ok(position('pgaudit' IN current_setting('shared_preload_libraries')) > 0,
          'pgAudit is preloaded');
SELECT ok(current_setting('pgaudit.log') LIKE '%ddl%'
          AND current_setting('pgaudit.log') LIKE '%write%',
          'pgAudit enables DDL and write audit classes');
SELECT is((SELECT count(*) FROM pg_event_trigger
           WHERE evtname IN ('pgaudit_ddl_command_end', 'pgaudit_sql_drop')),
          2::bigint, 'pgAudit installs both real DDL event triggers');

CREATE TABLE vectors (id bigint PRIMARY KEY, embedding vector(3) NOT NULL);
INSERT INTO vectors VALUES
    (1, '[0,0,0]'), (2, '[1,2,3]'), (3, '[1,2,6]'), (4, '[9,9,9]');
CREATE INDEX components_vectors_hnsw ON vectors USING hnsw (embedding vector_l2_ops);
ANALYZE vectors;
SELECT is('[1,2,3]'::vector <-> '[1,2,6]'::vector, 3::double precision,
          'pgvector computes an exact L2 distance');

CREATE FUNCTION pg_temp.components_explain(query_text text) RETURNS json
LANGUAGE plpgsql AS $$
DECLARE result json;
BEGIN
    EXECUTE 'EXPLAIN (FORMAT JSON) ' || query_text INTO result;
    RETURN result;
END
$$;
SET LOCAL enable_seqscan = off;
SELECT ok(position('components_vectors_hnsw' IN
              pg_temp.components_explain(
                  'SELECT id FROM dugres_components.vectors '
                  'ORDER BY embedding <-> ''[0,0,0]''::vector LIMIT 1')::text) > 0,
          'pgvector HNSW index participates in an actual plan');

CREATE TABLE hypothetical (id bigint NOT NULL, payload text NOT NULL);
INSERT INTO hypothetical SELECT n, 'payload-' || n FROM generate_series(1,10000) AS n;
ANALYZE hypothetical;
CREATE TEMP TABLE components_hypothetical_index AS
    SELECT * FROM hypopg_create_index('CREATE INDEX ON dugres_components.hypothetical (id)');
SELECT ok((SELECT count(*) = 1 FROM components_hypothetical_index)
          AND NOT EXISTS (SELECT FROM pg_class
                          WHERE oid IN (SELECT indexrelid FROM components_hypothetical_index)),
          'HypoPG creates a hypothetical index without a physical index');
SELECT ok(position((SELECT indexname FROM components_hypothetical_index) IN
              pg_temp.components_explain(
                  'SELECT payload FROM dugres_components.hypothetical WHERE id = 1234')::text) > 0,
          'HypoPG hypothetical index participates in EXPLAIN');
SELECT hypopg_reset();

-- Commit the fixture before scheduling so pg_cron's real background worker
-- can insert into it from its own database session.
CREATE TABLE cron_execution (marker text NOT NULL);
COMMIT;
CREATE TEMP TABLE components_cron_job AS
    SELECT cron.schedule(
        'dugres-components-test', '1 second',
        'INSERT INTO dugres_components.cron_execution(marker) VALUES (''executed-by-pg-cron'')') AS jobid;
SELECT ok(EXISTS (SELECT FROM cron.job
                  WHERE jobid = (SELECT jobid FROM components_cron_job)
                    AND jobname = 'dugres-components-test'
                    AND command LIKE 'INSERT INTO dugres_components.cron_execution%'),
          'pg_cron stores a real scheduled job');
DO $$
DECLARE deadline timestamptz := clock_timestamp() + interval '15 seconds';
BEGIN
    WHILE NOT EXISTS (SELECT FROM cron_execution WHERE marker = 'executed-by-pg-cron')
          AND clock_timestamp() < deadline LOOP
        PERFORM pg_sleep(0.1);
    END LOOP;
END
$$;
SELECT ok(EXISTS (SELECT FROM cron_execution WHERE marker = 'executed-by-pg-cron'),
          'pg_cron background worker executes the scheduled local database job');
CREATE TEMP TABLE components_cron_removed AS
    SELECT cron.unschedule((SELECT jobid FROM components_cron_job)) AS removed;
SELECT ok((SELECT removed FROM components_cron_removed)
          AND NOT EXISTS (SELECT FROM cron.job
                          WHERE jobid = (SELECT jobid FROM components_cron_job)),
          'pg_cron removes the scheduled job');

CREATE TABLE partitioned (id bigint NOT NULL, payload text NOT NULL)
    PARTITION BY RANGE (id);
SELECT partman.create_parent(
    p_parent_table := 'dugres_components.partitioned', p_control := 'id',
    p_interval := '10', p_premake := 2, p_start_partition := '0',
    p_default_table := false, p_jobmon := false);
SELECT ok(EXISTS (SELECT FROM partman.part_config
                  WHERE parent_table = 'dugres_components.partitioned'),
          'pg_partman registers the real partitioned parent');
INSERT INTO partitioned VALUES (1, 'first partition'), (11, 'second partition');
SELECT is((SELECT count(*) FROM partitioned), 2::bigint,
          'pg_partman-created partitions accept routed rows');
SELECT ok((SELECT count(DISTINCT tableoid) = 2
                    AND bool_and(tableoid <> 'dugres_components.partitioned'::regclass)
           FROM partitioned),
          'rows route to two actual child partitions');

CREATE TEMP TABLE components_tap_finish AS SELECT * FROM finish(true);
DO $$
BEGIN
    IF EXISTS (SELECT FROM components_tap_finish) THEN
        RAISE EXCEPTION 'pgTAP plan did not finish cleanly: %',
            (SELECT string_agg(finish, E'\n') FROM components_tap_finish);
    END IF;
END
$$;
RESET pgaudit.log;
