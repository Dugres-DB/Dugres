-- Private WAL/TOAST recovery anchors; access is mediated by the table AM.
CREATE SCHEMA dugres_internal;
REVOKE ALL ON SCHEMA dugres_internal FROM PUBLIC;
CREATE TABLE dugres_internal.segments (
    table_oid oid NOT NULL,
    segment_id text NOT NULL CHECK (segment_id ~ '^[0-9a-f]{32}$'),
    nrows integer NOT NULL CHECK (nrows > 0),
    anchor bytea NOT NULL,
    PRIMARY KEY (table_oid, segment_id)
) USING heap;
REVOKE ALL ON dugres_internal.segments FROM PUBLIC;

CREATE FUNCTION dugres_version()
RETURNS text
AS 'MODULE_PATHNAME', 'dugres_version'
LANGUAGE C IMMUTABLE PARALLEL SAFE;

CREATE FUNCTION dugres_status()
RETURNS jsonb
AS 'MODULE_PATHNAME', 'dugres_status'
LANGUAGE C VOLATILE PARALLEL UNSAFE;

CREATE FUNCTION dugres_sum(bigint[])
RETURNS bigint
AS 'MODULE_PATHNAME', 'dugres_sum'
LANGUAGE C STRICT VOLATILE PARALLEL UNSAFE;

CREATE FUNCTION dugres_count(bigint[])
RETURNS bigint
AS 'MODULE_PATHNAME', 'dugres_count'
LANGUAGE C STRICT VOLATILE PARALLEL UNSAFE;

CREATE FUNCTION dugres_colstore_handler(internal)
RETURNS table_am_handler
AS 'MODULE_PATHNAME', 'dugres_colstore_handler'
LANGUAGE C STRICT;

CREATE ACCESS METHOD colstore TYPE TABLE HANDLER dugres_colstore_handler;

COMMENT ON ACCESS METHOD colstore IS
'Experimental typed column-segment storage with a native MVCC directory and WAL-logged recovery anchors. Not production-ready.';
COMMENT ON FUNCTION dugres_sum(bigint[]) IS
'Execute a checked signed 64-bit sum through the local C++ engine. NULL elements are ignored.';
COMMENT ON FUNCTION dugres_count(bigint[]) IS
'Count non-NULL array elements through the local C++ engine.';
COMMENT ON FUNCTION dugres_status() IS
'Report this backend bridge status. PostgreSQL plans continue to use the native executor.';


CREATE FUNCTION dugres_segment_info(bytea)
RETURNS jsonb
AS 'MODULE_PATHNAME', 'dugres_segment_info'
LANGUAGE C STRICT VOLATILE PARALLEL RESTRICTED;

COMMENT ON FUNCTION dugres_segment_info(bytea) IS
'Validate an immutable DUGRES recovery anchor and inspect its typed column encodings.';
