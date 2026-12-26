#include "postgres.h"

#include "access/genam.h"
#include "access/heapam.h"
#include "access/table.h"
#include "catalog/dependency.h"
#include "catalog/index.h"
#include "catalog/indexing.h"
#include "catalog/namespace.h"
#include "catalog/pg_am_d.h"
#include "catalog/pg_class_d.h"
#include "catalog/pg_collation_d.h"
#include "catalog/pg_opfamily_d.h"
#include "catalog/pg_type_d.h"
#include "commands/extension.h"
#include "dugres/column_catalog.h"
#include "miscadmin.h"
#include "utils/builtins.h"
#include "utils/fmgroids.h"
#include "utils/lsyscache.h"
#include "utils/relcache.h"
#include "utils/snapmgr.h"

/*
 * Anchors are normal WAL-logged heap/TOAST data, committed atomically with the
 * directory tuples. Files are an immutable cache of these recovery anchors.
 * C-level access deliberately bypasses SQL ACLs only for this extension-owned
 * catalog. A user with SELECT on a colstore table need not read private data.
 */
static Relation
segment_catalog(LOCKMODE mode)
{
    Oid extension = get_extension_oid("dugres", false);
    Oid namespace = get_namespace_oid("dugres_internal", false);
    Oid oid = get_relname_relid("segments", namespace);
    Relation result;
    TupleDesc desc;
    static const Oid types[] = {OIDOID, TEXTOID, INT4OID, BYTEAOID};
    int i;

    if (!OidIsValid(oid) ||
        getExtensionOfObject(RelationRelationId, oid) != extension)
        ereport(ERROR, (errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
                        errmsg("DUGRES private segment catalog is missing or is not extension-owned")));
    result = table_open(oid, mode);
    desc = RelationGetDescr(result);
    if (result->rd_tableam != GetHeapamTableAmRoutine() ||
        result->rd_rel->relpersistence != RELPERSISTENCE_PERMANENT ||
        result->rd_rel->relrowsecurity || desc->natts != lengthof(types))
        ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
                        errmsg("DUGRES private segment catalog has an invalid definition")));
    for (i = 0; i < lengthof(types); ++i)
        if (TupleDescAttr(desc, i)->attisdropped ||
            TupleDescAttr(desc, i)->atttypid != types[i])
            ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
                            errmsg("DUGRES private segment catalog has an invalid column")));
    return result;
}

/* Keep the validated index locked until the scan ends. This prevents a
 * concurrent rebuild from removing it between validation and beginscan.
 * The heap fallback also covers a missing/invalid primary key, reindex, and
 * conservative HOT-chain safety. Never infer an index's identity from a name. */
static Relation
segment_lookup_index(Relation catalog)
{
    Oid oid;
    Relation index;

    if (IgnoreSystemIndexes)
        return NULL;
    oid = RelationGetPrimaryKeyIndex(catalog, false);
    if (!OidIsValid(oid) || ReindexIsProcessingIndex(oid))
        return NULL;
    index = index_open(oid, AccessShareLock);
    if (index->rd_rel->relam != BTREE_AM_OID ||
        !index->rd_index->indisvalid || !index->rd_index->indisready ||
        !index->rd_index->indislive || !index->rd_index->indisunique ||
        index->rd_index->indcheckxmin ||
        index->rd_index->indnatts != 2 || index->rd_index->indnkeyatts != 2 ||
        index->rd_index->indkey.values[0] != 1 ||
        index->rd_index->indkey.values[1] != 2 ||
        index->rd_opfamily[0] != OID_BTREE_FAM_OID ||
        index->rd_opfamily[1] != TEXT_BTREE_FAM_OID ||
        index->rd_indcollation[1] != DEFAULT_COLLATION_OID)
    {
        index_close(index, AccessShareLock);
        return NULL;
    }
    return index;
}

void
de_segment_register(Relation relation, const DeSegmentRef *segment)
{
    Relation catalog = segment_catalog(RowExclusiveLock);
    Datum values[4];
    bool nulls[4] = {false, false, false, false};
    HeapTuple tuple;

    values[0] = ObjectIdGetDatum(RelationGetRelid(relation));
    values[1] = CStringGetTextDatum(segment->id);
    values[2] = Int32GetDatum(segment->rows);
    values[3] = PointerGetDatum(segment->anchor);
    tuple = heap_form_tuple(RelationGetDescr(catalog), values, nulls);
    CatalogTupleInsert(catalog, tuple);
    heap_freetuple(tuple);
    pfree(DatumGetPointer(values[1]));
    table_close(catalog, NoLock);
}

bytea *
de_segment_lookup_anchor(Relation relation, const char *id)
{
    Relation catalog = segment_catalog(AccessShareLock);
    Relation index = segment_lookup_index(catalog);
    ScanKeyData keys[2];
    SysScanDesc scan;
    HeapTuple tuple;
    bytea *result = NULL;
    text *segment = cstring_to_text(id);

    ScanKeyInit(&keys[0], 1, BTEqualStrategyNumber, F_OIDEQ,
                ObjectIdGetDatum(RelationGetRelid(relation)));
    ScanKeyInit(&keys[1], 2, BTEqualStrategyNumber, F_TEXTEQ,
                PointerGetDatum(segment));
    /*
     * A stub's visibility was checked by the native heap AM. Its anchor was
     * inserted by the same transaction and is immutable, so SnapshotSelf is
     * correct even for old MVCC snapshots and the inserting command itself.
     */
    scan = systable_beginscan(catalog,
                             index != NULL ? RelationGetRelid(index) : InvalidOid,
                             index != NULL, SnapshotSelf, 2, keys);
    tuple = systable_getnext(scan);
    if (HeapTupleIsValid(tuple))
    {
        bool isnull;
        Datum anchor = heap_getattr(tuple, 4, RelationGetDescr(catalog), &isnull);

        if (isnull)
            ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
                            errmsg("DUGRES segment recovery anchor is NULL")));
        result = DatumGetByteaPCopy(anchor);
    }
    systable_endscan(scan);
    if (index != NULL)
        index_close(index, AccessShareLock);
    table_close(catalog, AccessShareLock);
    pfree(segment);
    return result;
}
