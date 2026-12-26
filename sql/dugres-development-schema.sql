-- SPDX-License-Identifier: MIT
-- Checked, atomic development-schema reconciliation. No release version bump.
-- Run as the existing extension owner before allowing application connections.
BEGIN;
SET LOCAL search_path = pg_catalog, pg_temp;
SELECT pg_advisory_xact_lock(1146439506, 1145392212);
DO $dugres_development_schema$
DECLARE
    extension_oid oid;
    extension_owner oid;
    extension_namespace name;
    private_namespace oid;
    segments_oid oid;
    delta_oid oid;
    expected_oid oid;
    flush_oid oid;
    expected_flush_oid oid;
    pending_oid oid;
    expected_pending_oid oid;
    actual_definition jsonb;
    expected_definition jsonb;
BEGIN
    SELECT e.oid,e.extowner,n.nspname INTO extension_oid,extension_owner,extension_namespace
      FROM pg_extension e JOIN pg_namespace n ON n.oid=e.extnamespace
     WHERE e.extname='dugres' AND e.extversion='0.2.0';
    IF extension_oid IS NULL OR extension_owner<>(SELECT oid FROM pg_roles WHERE rolname=current_user)
       OR NOT (SELECT rolsuper FROM pg_roles WHERE rolname=current_user) THEN
        RAISE EXCEPTION 'DUGRES development schema requires the existing extension owner and supported storage schema';
    END IF;
    SELECT oid INTO private_namespace FROM pg_namespace WHERE nspname='dugres_internal' AND nspowner=extension_owner;
    IF private_namespace IS NULL OR NOT EXISTS (
        SELECT FROM pg_depend WHERE classid='pg_namespace'::regclass AND objid=private_namespace
         AND refclassid='pg_extension'::regclass AND refobjid=extension_oid AND deptype='e'
    ) OR EXISTS (
        SELECT FROM pg_namespace n, LATERAL aclexplode(coalesce(n.nspacl,acldefault('n',n.nspowner))) a
         WHERE n.oid=private_namespace AND (a.grantee<>extension_owner OR a.grantor<>extension_owner)
    ) THEN
        RAISE EXCEPTION 'DUGRES private schema ownership, membership or privileges do not match';
    END IF;
    SELECT c.oid INTO segments_oid FROM pg_class c
     WHERE c.relnamespace=private_namespace AND c.relname='segments' AND c.relowner=extension_owner
       AND c.relkind='r' AND c.relpersistence='p' AND c.relam=(SELECT oid FROM pg_am WHERE amname='heap')
       AND NOT c.relrowsecurity AND NOT c.relforcerowsecurity;
    IF segments_oid IS NULL OR NOT EXISTS (
        SELECT FROM pg_depend WHERE classid='pg_class'::regclass AND objid=segments_oid
         AND refclassid='pg_extension'::regclass AND refobjid=extension_oid AND deptype='e'
    ) OR EXISTS (
        SELECT FROM pg_class c, LATERAL aclexplode(coalesce(c.relacl,acldefault('r',c.relowner))) a
         WHERE c.oid=segments_oid AND (a.grantee<>extension_owner OR a.grantor<>extension_owner)
    ) OR EXISTS (SELECT FROM pg_attribute WHERE attrelid=segments_oid AND attacl IS NOT NULL)
       OR EXISTS (SELECT FROM pg_trigger WHERE tgrelid=segments_oid)
       OR EXISTS (SELECT FROM pg_rewrite WHERE ev_class=segments_oid) THEN
        RAISE EXCEPTION 'DUGRES recovery-anchor catalog ownership, membership or privileges do not match';
    END IF;
    EXECUTE 'LOCK TABLE dugres_internal.segments IN ACCESS EXCLUSIVE MODE';
    CREATE TEMP TABLE dugres_expected_segments (
        table_oid oid NOT NULL,
        segment_id text NOT NULL CHECK (segment_id ~ '^[0-9a-f]{32}$'),
        nrows integer NOT NULL CHECK (nrows>0),
        anchor bytea NOT NULL,
        PRIMARY KEY (table_oid,segment_id)
    ) ON COMMIT DROP;
    SELECT jsonb_agg(jsonb_build_array(attname,atttypid,atttypmod,attnotnull,attcollation,attisdropped,attgenerated,attidentity,atthasdef) ORDER BY attnum)
      INTO actual_definition FROM pg_attribute WHERE attrelid=segments_oid AND attnum>0;
    SELECT jsonb_agg(jsonb_build_array(attname,atttypid,atttypmod,attnotnull,attcollation,attisdropped,attgenerated,attidentity,atthasdef) ORDER BY attnum)
      INTO expected_definition FROM pg_attribute WHERE attrelid='pg_temp.dugres_expected_segments'::regclass AND attnum>0;
    IF actual_definition IS DISTINCT FROM expected_definition THEN
        RAISE EXCEPTION 'DUGRES recovery-anchor catalog columns do not match';
    END IF;
    SELECT jsonb_agg(jsonb_build_array(contype,pg_get_constraintdef(oid,true),convalidated,condeferrable,condeferred,connoinherit) ORDER BY contype,pg_get_constraintdef(oid,true))
      INTO actual_definition FROM pg_constraint WHERE conrelid=segments_oid;
    SELECT jsonb_agg(jsonb_build_array(contype,pg_get_constraintdef(oid,true),convalidated,condeferrable,condeferred,connoinherit) ORDER BY contype,pg_get_constraintdef(oid,true))
      INTO expected_definition FROM pg_constraint WHERE conrelid='pg_temp.dugres_expected_segments'::regclass;
    IF actual_definition IS DISTINCT FROM expected_definition THEN
        RAISE EXCEPTION 'DUGRES recovery-anchor catalog constraints do not match';
    END IF;
    CREATE TEMP TABLE dugres_expected_delta (
        table_oid oid NOT NULL,
        row_id text NOT NULL CHECK (row_id ~ '^[0-9a-f]{32}$'),
        payload bytea,
        segment_id text,
        segment_row integer,
        PRIMARY KEY (table_oid,row_id),
        CHECK ((payload IS NOT NULL AND segment_id IS NULL AND segment_row IS NULL) OR
               (payload IS NULL AND segment_id IS NOT NULL AND segment_row IS NOT NULL AND
                segment_id ~ '^[0-9a-f]{32}$' AND segment_row>=0 AND segment_row<65536))
    ) ON COMMIT DROP;
    CREATE INDEX dugres_expected_pending ON dugres_expected_delta(table_oid,row_id) WHERE payload IS NOT NULL;
    expected_oid := 'pg_temp.dugres_expected_delta'::regclass;
    expected_pending_oid := 'pg_temp.dugres_expected_pending'::regclass;
    SELECT oid INTO delta_oid FROM pg_class WHERE relnamespace=private_namespace AND relname='delta_rows';
    IF delta_oid IS NULL THEN
        CREATE TABLE dugres_internal.delta_rows (
            table_oid oid NOT NULL,
            row_id text NOT NULL CHECK (row_id ~ '^[0-9a-f]{32}$'),
            payload bytea,
            segment_id text,
            segment_row integer,
            PRIMARY KEY (table_oid,row_id),
            CHECK ((payload IS NOT NULL AND segment_id IS NULL AND segment_row IS NULL) OR
                   (payload IS NULL AND segment_id IS NOT NULL AND segment_row IS NOT NULL AND
                    segment_id ~ '^[0-9a-f]{32}$' AND segment_row>=0 AND segment_row<65536))
        ) USING heap;
        REVOKE ALL ON dugres_internal.delta_rows FROM PUBLIC;
        ALTER EXTENSION dugres ADD TABLE dugres_internal.delta_rows;
        delta_oid := 'dugres_internal.delta_rows'::regclass;
    END IF;
    IF NOT EXISTS (
        SELECT FROM pg_class c JOIN pg_depend d ON d.classid='pg_class'::regclass AND d.objid=c.oid
         WHERE c.oid=delta_oid AND c.relowner=extension_owner AND c.relkind='r' AND c.relpersistence='p'
           AND c.relam=(SELECT oid FROM pg_am WHERE amname='heap') AND NOT c.relrowsecurity AND NOT c.relforcerowsecurity
           AND d.refclassid='pg_extension'::regclass AND d.refobjid=extension_oid AND d.deptype='e'
    ) OR EXISTS (
        SELECT FROM pg_class c, LATERAL aclexplode(coalesce(c.relacl,acldefault('r',c.relowner))) a
         WHERE c.oid=delta_oid AND (a.grantee<>extension_owner OR a.grantor<>extension_owner)
    ) OR EXISTS (SELECT FROM pg_attribute WHERE attrelid=delta_oid AND attacl IS NOT NULL)
       OR EXISTS (SELECT FROM pg_trigger WHERE tgrelid=delta_oid)
       OR EXISTS (SELECT FROM pg_rewrite WHERE ev_class=delta_oid)
       OR EXISTS (SELECT FROM pg_inherits WHERE inhrelid=delta_oid OR inhparent=delta_oid) THEN
        RAISE EXCEPTION 'DUGRES pending catalog ownership, membership, access method or privileges do not match';
    END IF;
    SELECT jsonb_agg(jsonb_build_array(attname,atttypid,atttypmod,attnotnull,attcollation,attisdropped,attgenerated,attidentity,atthasdef) ORDER BY attnum)
      INTO actual_definition FROM pg_attribute WHERE attrelid=delta_oid AND attnum>0;
    SELECT jsonb_agg(jsonb_build_array(attname,atttypid,atttypmod,attnotnull,attcollation,attisdropped,attgenerated,attidentity,atthasdef) ORDER BY attnum)
      INTO expected_definition FROM pg_attribute WHERE attrelid=expected_oid AND attnum>0;
    IF actual_definition IS DISTINCT FROM expected_definition THEN
        RAISE EXCEPTION 'DUGRES pending catalog columns do not match';
    END IF;
    SELECT jsonb_agg(jsonb_build_array(contype,pg_get_constraintdef(oid,true),convalidated,condeferrable,condeferred,connoinherit) ORDER BY contype,pg_get_constraintdef(oid,true))
      INTO actual_definition FROM pg_constraint WHERE conrelid=delta_oid;
    SELECT jsonb_agg(jsonb_build_array(contype,pg_get_constraintdef(oid,true),convalidated,condeferrable,condeferred,connoinherit) ORDER BY contype,pg_get_constraintdef(oid,true))
      INTO expected_definition FROM pg_constraint WHERE conrelid=expected_oid;
    IF actual_definition IS DISTINCT FROM expected_definition THEN
        RAISE EXCEPTION 'DUGRES pending catalog constraints do not match';
    END IF;
    SELECT oid INTO pending_oid FROM pg_class WHERE relnamespace=private_namespace AND relname='delta_rows_pending';
    IF pending_oid IS NULL THEN
        CREATE INDEX delta_rows_pending ON dugres_internal.delta_rows(table_oid,row_id) WHERE payload IS NOT NULL;
        pending_oid := 'dugres_internal.delta_rows_pending'::regclass;
    END IF;
    SELECT jsonb_agg(jsonb_build_array(c.relam,i.indisunique,i.indisprimary,i.indisvalid,i.indisready,i.indislive,i.indcheckxmin,
               i.indnkeyatts,i.indnatts,i.indkey::smallint[],i.indclass::oid[],i.indcollation::oid[],i.indoption::smallint[],
               pg_get_expr(i.indexprs,i.indrelid,true),pg_get_expr(i.indpred,i.indrelid,true)) ORDER BY i.indisprimary)
      INTO actual_definition FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid WHERE i.indrelid=delta_oid;
    SELECT jsonb_agg(jsonb_build_array(c.relam,i.indisunique,i.indisprimary,i.indisvalid,i.indisready,i.indislive,i.indcheckxmin,
               i.indnkeyatts,i.indnatts,i.indkey::smallint[],i.indclass::oid[],i.indcollation::oid[],i.indoption::smallint[],
               pg_get_expr(i.indexprs,i.indrelid,true),pg_get_expr(i.indpred,i.indrelid,true)) ORDER BY i.indisprimary)
      INTO expected_definition FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid WHERE i.indrelid=expected_oid;
    IF actual_definition IS DISTINCT FROM expected_definition OR NOT EXISTS (
        SELECT FROM pg_index WHERE indexrelid=pending_oid AND indrelid=delta_oid
    ) THEN
        RAISE EXCEPTION 'DUGRES pending catalog indexes do not match';
    END IF;
    EXECUTE 'CREATE FUNCTION pg_temp.dugres_expected_flush(regclass,integer DEFAULT 4096) RETURNS integer AS ''$libdir/dugres'',''dugres_flush'' LANGUAGE C STRICT VOLATILE PARALLEL UNSAFE';
    expected_flush_oid := 'pg_temp.dugres_expected_flush(regclass,integer)'::regprocedure;
    SELECT p.oid INTO flush_oid FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
     WHERE n.nspname=extension_namespace AND p.proname='dugres_flush' AND p.proargtypes='2205 23'::oidvector;
    IF flush_oid IS NULL THEN
        EXECUTE format('CREATE FUNCTION %I.dugres_flush(regclass,integer DEFAULT 4096) RETURNS integer AS ''$libdir/dugres'',''dugres_flush'' LANGUAGE C STRICT VOLATILE PARALLEL UNSAFE',extension_namespace);
        EXECUTE format('ALTER EXTENSION dugres ADD FUNCTION %I.dugres_flush(regclass,integer)',extension_namespace);
        SELECT p.oid INTO flush_oid FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
         WHERE n.nspname=extension_namespace AND p.proname='dugres_flush' AND p.proargtypes='2205 23'::oidvector;
    END IF;
    IF EXISTS (SELECT FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                WHERE n.nspname=extension_namespace AND p.proname='dugres_flush' AND p.oid<>flush_oid) THEN
        RAISE EXCEPTION 'DUGRES flush function has conflicting overloads';
    END IF;
    SELECT jsonb_build_array(prolang,prokind,prosecdef,proleakproof,proisstrict,proretset,provolatile,proparallel,pronargs,pronargdefaults,
               prorettype,proargtypes::oid[],proallargtypes,proargmodes,proargnames,pg_get_expr(proargdefaults,0),prosrc,probin,proconfig,procost,prorows)
      INTO actual_definition FROM pg_proc WHERE oid=flush_oid;
    SELECT jsonb_build_array(prolang,prokind,prosecdef,proleakproof,proisstrict,proretset,provolatile,proparallel,pronargs,pronargdefaults,
               prorettype,proargtypes::oid[],proallargtypes,proargmodes,proargnames,pg_get_expr(proargdefaults,0),prosrc,probin,proconfig,procost,prorows)
      INTO expected_definition FROM pg_proc WHERE oid=expected_flush_oid;
    IF actual_definition IS DISTINCT FROM expected_definition OR NOT EXISTS (
        SELECT FROM pg_proc p JOIN pg_depend d ON d.classid='pg_proc'::regclass AND d.objid=p.oid
         WHERE p.oid=flush_oid AND p.proowner=extension_owner AND d.refclassid='pg_extension'::regclass
           AND d.refobjid=extension_oid AND d.deptype='e'
    ) OR EXISTS (
        SELECT FROM pg_proc p, LATERAL aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
         WHERE p.oid=flush_oid AND (a.grantor<>extension_owner OR a.grantee NOT IN (0,extension_owner)
                                   OR a.privilege_type<>'EXECUTE' OR (a.grantee=0 AND a.is_grantable))
    ) THEN
        RAISE EXCEPTION 'DUGRES flush function definition, membership, ownership or privileges do not match';
    END IF;
    EXECUTE format('COMMENT ON FUNCTION %I.dugres_flush(regclass,integer) IS %L',extension_namespace,
        'Seal one bounded WAL pending batch for an owned colstore table; custom and domain types retain pending storage until a byte-preserving merge is implemented.');
    DROP FUNCTION pg_temp.dugres_expected_flush(regclass,integer);
END;
$dugres_development_schema$;
COMMIT;
