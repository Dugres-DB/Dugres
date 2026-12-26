#include "postgres.h"

#include "access/heapam.h"
#include "access/genam.h"
#include "access/table.h"
#include "access/htup_details.h"
#include "access/tableam.h"
#include "catalog/index.h"
#include "catalog/objectaccess.h"
#include "catalog/pg_attribute.h"
#include "catalog/pg_class_d.h"
#include "catalog/pg_class.h"
#include "catalog/pg_type_d.h"
#include "dugres/column_catalog.h"
#include "dugres/column_am.h"
#include "dugres/column_scan.h"
#include "dugres/delta.h"
#include "executor/executor.h"
#include "fmgr.h"
#include "miscadmin.h"
#include "storage/bufmgr.h"
#include "storage/procarray.h"
#include "utils/relcache.h"
#include "utils/memutils.h"
#include "utils/snapmgr.h"
#include "utils/fmgroids.h"

PG_FUNCTION_INFO_V1(dugres_colstore_handler);

/*
 * PostgreSQL heap is only the WAL-logged MVCC/locking/TID directory. Every
 * physical user attribute is NULL; the immutable typed column segment holds
 * the logical row. An opaque versioned footer follows the NULL bitmap (it is
 * not a hidden SQL attribute). Keeping the locator inside each native tuple
 * makes it survive freezing, TID recycling, old snapshots and HOT pruning.
 * All paths that expose attribute values must reconstruct the logical row.
 */
#define DE_LOCATOR_SIZE 44
#define DE_LOCATOR_MAGIC "DUGRSM01"
#define DE_DELTA_MAGIC "DUGRDL01"

static const TableAmRoutine *heap_methods;
static TableAmRoutine column_methods;
static bool methods_ready;
static object_access_hook_type previous_object_access_hook;
static bool object_access_hook_registered;

typedef struct DeColumnScan
{
    TableScanDescData base;
    TableScanDesc heap;
    MemoryContext context;
    bool projected;
    Bitmapset *attributes;
    DeZoneClause *clauses;
    int clause_count;
    DeColumnScanStats stats;
    bool memo_valid;
    char memo_id[33];
    uint32 memo_rows;
    uint64 memo_epoch;
    bool memo_matches;
} DeColumnScan;

/* The heap descriptor must remain at its original address: its ReadStream
 * retains that pointer as callback data. Only its public base is mirrored. */
static TableScanDesc
de_heap_scan(DeColumnScan *scan)
{
    *scan->heap = scan->base;
    return scan->heap;
}

static void
de_scan_sync(DeColumnScan *scan)
{
    scan->base = *scan->heap;
}

bool
de_tableam_is_column(Relation relation)
{
    return methods_ready && relation->rd_tableam == &column_methods;
}

bool
de_column_scan_configure(TableScanDesc descriptor, const Bitmapset *attributes,
                         const DeZoneClause *clauses, int count)
{
    DeColumnScan *scan;
    TupleDesc schema;
    Bitmapset *copied_attributes;
    DeZoneClause *copied_clauses;
    MemoryContext caller;
    int attribute = -1;
    int selected;
    int i;

    if (descriptor == NULL || !de_tableam_is_column(descriptor->rs_rd) ||
        !(descriptor->rs_flags & SO_TYPE_SEQSCAN) || descriptor->rs_parallel != NULL ||
        descriptor->rs_nkeys != 0 || count < 0 || count > 64)
        return false;
    schema = RelationGetDescr(descriptor->rs_rd);
    while ((attribute = bms_next_member(attributes, attribute)) >= 0)
        if (attribute >= schema->natts || TupleDescAttr(schema, attribute)->attisdropped)
            return false;
    for (i = 0; i < count; ++i)
    {
        const DeZoneClause *clause = &clauses[i];
        Form_pg_attribute field;

        if (clause->attribute <= 0 || clause->attribute > schema->natts ||
            clause->operation < DE_ZONE_EQUAL || clause->operation > DE_ZONE_IS_NOT_NULL)
            return false;
        field = TupleDescAttr(schema, clause->attribute - 1);
        if (field->attisdropped || field->atttypid != clause->type ||
            (clause->type != INT2OID && clause->type != INT4OID && clause->type != INT8OID) ||
            !bms_is_member(clause->attribute - 1, attributes))
            return false;
    }
    scan = (DeColumnScan *) descriptor;
    selected = bms_num_members(attributes);
    copied_attributes = bms_copy(attributes);
    copied_clauses = count ? palloc(sizeof(*clauses) * count) : NULL;
    if (count)
        memcpy(copied_clauses, clauses, sizeof(*clauses) * count);
    MemoryContextReset(scan->context);
    caller = MemoryContextSwitchTo(scan->context);
    scan->attributes = bms_copy(copied_attributes);
    scan->clauses = count ? palloc(sizeof(*clauses) * count) : NULL;
    if (count)
        memcpy(scan->clauses, copied_clauses, sizeof(*clauses) * count);
    MemoryContextSwitchTo(caller);
    bms_free(copied_attributes);
    if (copied_clauses)
        pfree(copied_clauses);
    scan->clause_count = count;
    scan->projected = true;
    scan->memo_valid = false;
    memset(&scan->stats, 0, sizeof(scan->stats));
    scan->stats.selected_attributes = selected;
    return true;
}

bool
de_column_scan_stats(TableScanDesc descriptor, DeColumnScanStats *result)
{
    if (descriptor == NULL || !de_tableam_is_column(descriptor->rs_rd))
        return false;
    *result = ((DeColumnScan *) descriptor)->stats;
    return ((DeColumnScan *) descriptor)->projected;
}

static void
de_object_access(ObjectAccessType access, Oid classid, Oid objectid,
                 int subid, void *argument)
{
    /*
     * ATExecAlterColumnType updates pg_attribute before this hook, and does
     * not increment the command counter until after it. The existing open
     * descriptor still describes the old payload, while SnapshotSelf sees
     * the just-written attribute. Catch binary-coercible OID and typmod changes
     * too: they may skip a rewrite and strand existing typed segments. Packed
     * decimal coefficients in particular retain their original precision/scale.
     * Object hooks also work if loading this AM is part of the ALTER itself.
     */
    if (access == OAT_POST_ALTER && classid == RelationRelationId && subid > 0)
    {
        Relation relation = table_open(objectid, NoLock);

        if (relation->rd_tableam == &column_methods &&
            subid <= RelationGetDescr(relation)->natts)
        {
            Relation attributes = table_open(AttributeRelationId, AccessShareLock);
            ScanKeyData keys[2];
            SysScanDesc scan;
            HeapTuple tuple;
            Oid oldtype = TupleDescAttr(RelationGetDescr(relation), subid - 1)->atttypid;
            int32 oldtypmod = TupleDescAttr(RelationGetDescr(relation), subid - 1)->atttypmod;
            bool changed = false;

            ScanKeyInit(&keys[0], Anum_pg_attribute_attrelid, BTEqualStrategyNumber,
                        F_OIDEQ, ObjectIdGetDatum(objectid));
            ScanKeyInit(&keys[1], Anum_pg_attribute_attnum, BTEqualStrategyNumber,
                        F_INT2EQ, Int16GetDatum(subid));
            scan = systable_beginscan(attributes, InvalidOid, false, SnapshotSelf, 2, keys);
            tuple = systable_getnext(scan);
            if (HeapTupleIsValid(tuple))
            {
                Form_pg_attribute attribute = (Form_pg_attribute) GETSTRUCT(tuple);

                changed = !attribute->attisdropped &&
                          (attribute->atttypid != oldtype || attribute->atttypmod != oldtypmod);
            }
            systable_endscan(scan);
            table_close(attributes, AccessShareLock);
            if (changed)
                ereport(ERROR, (errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
                                errmsg("DUGRES colstore does not yet support ALTER COLUMN TYPE"),
                                errhint("Create a new colstore table and copy the logical rows explicitly.")));
        }
        table_close(relation, NoLock);
    }
    if (previous_object_access_hook)
        previous_object_access_hook(access, classid, objectid, subid, argument);
}

void
de_tableam_init(void)
{
    /* Another extension may wrap this hook after shared-preload setup. The
     * table AM handler runs repeatedly; re-registering here would point our
     * predecessor at that wrapper, creating a cycle back into this hook. */
    if (!object_access_hook_registered)
    {
        if (object_access_hook != de_object_access)
        {
            previous_object_access_hook = object_access_hook;
            object_access_hook = de_object_access;
        }
        object_access_hook_registered = true;
    }
}

void
de_tableam_fini(void)
{
    if (object_access_hook == de_object_access)
    {
        object_access_hook = previous_object_access_hook;
        previous_object_access_hook = NULL;
        object_access_hook_registered = false;
    }
}

static void
de_write_check(Relation relation)
{
    if (relation->rd_rel->relpersistence != RELPERSISTENCE_PERMANENT)
        ereport(ERROR, (errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
                        errmsg("DUGRES colstore requires a permanent WAL-logged table")));
    if (OidIsValid(relation->rd_rel->relrewrite))
        ereport(ERROR, (errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
                        errmsg("DUGRES colstore does not yet support table rewrites"),
                        errhint("Create a new colstore table and copy the logical rows explicitly.")));
    if (RelationIsLogicallyLogged(relation))
        ereport(ERROR, (errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
                        errmsg("DUGRES colstore does not yet support logical WAL decoding"),
                        errhint("Use wal_level = replica for this experimental access method.")));
}

static HeapTuple
de_directory_tuple(Relation relation, const DeSegmentRef *segment, uint32 row)
{
    TupleDesc desc = RelationGetDescr(relation);
    Datum *values = palloc0(sizeof(Datum) * Max(desc->natts, 1));
    bool *nulls = palloc(sizeof(bool) * Max(desc->natts, 1));
    HeapTuple tuple;
    char *footer;

    memset(nulls, true, sizeof(bool) * Max(desc->natts, 1));
    tuple = heap_form_tuple(desc, values, nulls);
    tuple = repalloc(tuple, HEAPTUPLESIZE + tuple->t_len + DE_LOCATOR_SIZE);
    tuple->t_data = (HeapTupleHeader) ((char *) tuple + HEAPTUPLESIZE);
    footer = (char *) tuple->t_data + tuple->t_len;
    memcpy(footer, DE_LOCATOR_MAGIC, 8);
    memcpy(footer + 8, segment->id, 32);
    footer[40] = (char) row;
    footer[41] = (char) (row >> 8);
    footer[42] = (char) (row >> 16);
    footer[43] = (char) (row >> 24);
    tuple->t_len += DE_LOCATOR_SIZE;
    tuple->t_tableOid = RelationGetRelid(relation);
    pfree(values);
    pfree(nulls);
    return tuple;
}

static bool
de_expand_scan(Relation relation, TupleTableSlot *slot, DeColumnScan *scan)
{
    HeapTuple stub;
    HeapTuple logical;
    HeapTupleHeaderData header;
    ItemPointerData tid;
    char id[33];
    const unsigned char *footer;
    uint32 row;
    bool should_free;
    bool same_segment;
    bool delta;
    int i;
    int natts;

    stub = ExecFetchSlotHeapTuple(slot, false, &should_free);
    natts = HeapTupleHeaderGetNatts(stub->t_data);
    if (stub->t_len != (uint32) stub->t_data->t_hoff + DE_LOCATOR_SIZE ||
        (stub->t_data->t_infomask & (HEAP_HASVARWIDTH | HEAP_HASEXTERNAL)))
        ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
                        errmsg("invalid DUGRES column directory tuple"),
                        errhint("Legacy heap compatibility tables must be rebuilt before using this access method.")));
    if (natts > RelationGetDescr(relation)->natts ||
        stub->t_data->t_hoff != MAXALIGN(SizeofHeapTupleHeader + (natts ? BITMAPLEN(natts) : 0)) ||
        (natts && !(stub->t_data->t_infomask & HEAP_HASNULL)))
        ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
                        errmsg("invalid DUGRES column directory layout")));
    for (i = 0; i < natts; ++i)
        if (stub->t_data->t_bits[i / 8] & (1U << (i % 8)))
            ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
                            errmsg("DUGRES column directory contains a physical user value")));
    footer = (unsigned char *) stub->t_data + stub->t_data->t_hoff;
    delta = memcmp(footer, DE_DELTA_MAGIC, 8) == 0;
    if (!delta && memcmp(footer, DE_LOCATOR_MAGIC, 8) != 0)
        ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
                        errmsg("invalid DUGRES column directory locator")));
    /* An exact match to this scan's previously validated identifier cannot
     * introduce a malformed identifier. Keep validating every tuple layout,
     * magic and row bound, but avoid parsing the same 32 hex digits per row. */
    same_segment = !delta && scan != NULL && scan->projected && scan->memo_valid &&
                   memcmp(scan->memo_id, footer + 8, 32) == 0;
    if (!same_segment)
    {
        memcpy(id, footer + 8, 32);
        id[32] = '\0';
        for (i = 0; i < 32; ++i)
            if (!((id[i] >= '0' && id[i] <= '9') || (id[i] >= 'a' && id[i] <= 'f')))
                ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
                                errmsg("invalid DUGRES segment identifier")));
    }
    row = (uint32) footer[40] | ((uint32) footer[41] << 8) |
          ((uint32) footer[42] << 16) | ((uint32) footer[43] << 24);
    if (delta)
    {
        if (row != 0)
            ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
                            errmsg("invalid DUGRES pending row locator offset")));
        if (scan != NULL)
            scan->memo_valid = false;
    }
    if (!delta && scan != NULL && scan->projected)
    {
        if (!same_segment || scan->memo_epoch != de_segment_cache_epoch())
        {
            if (same_segment)
                memcpy(id, scan->memo_id, sizeof(id));
            scan->memo_matches = de_segment_zone_check(relation, id, row,
                                  scan->clauses, scan->clause_count,
                                  &scan->memo_rows, &scan->memo_epoch);
            strlcpy(scan->memo_id, id, sizeof(scan->memo_id));
            scan->memo_valid = true;
            if (scan->clause_count)
                ++scan->stats.zone_checks;
            if (!scan->memo_matches)
                ++scan->stats.zone_runs_pruned;
        }
        if (row >= scan->memo_rows)
            ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
                            errmsg("row index outside DUGRES segment bounds")));
        if (!scan->memo_matches)
        {
            ++scan->stats.zone_rows_pruned;
            return false;
        }
        /* No user attributes can be observed by the approved constant-only
         * source projection. The visible, validated directory slot suffices. */
        if (bms_is_empty(scan->attributes))
            return true;
        if (same_segment)
            memcpy(id, scan->memo_id, sizeof(id));
    }
    memcpy(&header, stub->t_data, offsetof(HeapTupleHeaderData, t_bits));
    tid = stub->t_self;
    if (delta)
    {
        de_delta_read(relation, id, scan != NULL && scan->projected,
                       scan != NULL ? scan->attributes : NULL, slot);
        if (scan != NULL && scan->projected)
            ++scan->stats.materialized_rows;
    }
    else if (scan != NULL && scan->projected)
    {
        de_segment_read_tuple_projected(relation, id, row, scan->attributes, slot);
        ++scan->stats.materialized_rows;
    }
    else
        de_segment_read_tuple(relation, id, row, slot);
    logical = ExecFetchSlotHeapTuple(slot, false, &should_free);
    /* Keep native system columns while retaining logical tuple layout bits. */
    logical->t_data->t_choice.t_heap = header.t_choice.t_heap;
    logical->t_data->t_ctid = header.t_ctid;
    logical->t_data->t_infomask =
        (logical->t_data->t_infomask & (HEAP_HASNULL | HEAP_HASVARWIDTH | HEAP_HASEXTERNAL)) |
        (header.t_infomask & ~(HEAP_HASNULL | HEAP_HASVARWIDTH | HEAP_HASEXTERNAL));
    logical->t_data->t_infomask2 =
        (logical->t_data->t_infomask2 & HEAP_NATTS_MASK) |
        (header.t_infomask2 & ~HEAP_NATTS_MASK);
    logical->t_self = tid;
    logical->t_tableOid = RelationGetRelid(relation);
    slot->tts_tid = tid;
    slot->tts_tableOid = RelationGetRelid(relation);
    return true;
}

static void
de_expand(Relation relation, TupleTableSlot *slot)
{
    (void) de_expand_scan(relation, slot, NULL);
}

static TableScanDesc
de_scan_begin(Relation relation, Snapshot snapshot, int nkeys, ScanKey keys,
              ParallelTableScanDesc parallel, uint32 flags)
{
    DeColumnScan *scan;

    if (nkeys)
        ereport(ERROR, (errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
                        errmsg("DUGRES colstore does not support physical heap scan keys")));
    scan = palloc0(sizeof(*scan));
    scan->heap = heap_methods->scan_begin(relation, snapshot, nkeys, keys, parallel, flags);
    scan->base = *scan->heap;
    scan->context = AllocSetContextCreate(CurrentMemoryContext, "DUGRES scan options",
                                          ALLOCSET_SMALL_SIZES);
    return &scan->base;
}

static void
de_scan_end(TableScanDesc descriptor)
{
    DeColumnScan *scan = (DeColumnScan *) descriptor;

    heap_methods->scan_end(de_heap_scan(scan));
    MemoryContextDelete(scan->context);
    pfree(scan);
}

static void
de_scan_rescan(TableScanDesc descriptor, ScanKey keys, bool set_params,
               bool allow_strat, bool allow_sync, bool allow_pagemode)
{
    DeColumnScan *scan = (DeColumnScan *) descriptor;
    uint32 selected = scan->stats.selected_attributes;

    heap_methods->scan_rescan(de_heap_scan(scan), keys, set_params, allow_strat,
                              allow_sync, allow_pagemode);
    de_scan_sync(scan);
    scan->memo_valid = false;
    memset(&scan->stats, 0, sizeof(scan->stats));
    scan->stats.selected_attributes = selected;
}

static void
de_scan_set_tidrange(TableScanDesc descriptor, ItemPointer minimum, ItemPointer maximum)
{
    DeColumnScan *scan = (DeColumnScan *) descriptor;

    heap_methods->scan_set_tidrange(de_heap_scan(scan), minimum, maximum);
    de_scan_sync(scan);
}

static bool
de_scan_next(TableScanDesc scan, ScanDirection direction, TupleTableSlot *slot)
{
    DeColumnScan *column = (DeColumnScan *) scan;
    TableScanDesc heap = de_heap_scan(column);

    while (heap_methods->scan_getnextslot(heap, direction, slot))
    {
        ++column->stats.directory_rows;
        if (de_expand_scan(scan->rs_rd, slot, column))
        {
            de_scan_sync(column);
            return true;
        }
    }
    de_scan_sync(column);
    return false;
}

static bool
de_scan_next_tidrange(TableScanDesc scan, ScanDirection direction, TupleTableSlot *slot)
{
    DeColumnScan *column = (DeColumnScan *) scan;
    bool result = heap_methods->scan_getnextslot_tidrange(de_heap_scan(column), direction, slot);

    de_scan_sync(column);
    if (!result)
        return false;
    de_expand(scan->rs_rd, slot);
    return true;
}

static bool
de_index_fetch(IndexFetchTableData *scan, ItemPointer tid, Snapshot snapshot,
               TupleTableSlot *slot, bool *again, bool *dead)
{
    if (!heap_methods->index_fetch_tuple(scan, tid, snapshot, slot, again, dead))
        return false;
    de_expand(scan->rel, slot);
    return true;
}

static bool
de_fetch(Relation relation, ItemPointer tid, Snapshot snapshot, TupleTableSlot *slot)
{
    if (!heap_methods->tuple_fetch_row_version(relation, tid, snapshot, slot))
        return false;
    de_expand(relation, slot);
    return true;
}

static bool
de_satisfies(Relation relation, TupleTableSlot *slot, Snapshot snapshot)
{
    TupleTableSlot *stub = MakeSingleTupleTableSlot(RelationGetDescr(relation),
                                                   &TTSOpsBufferHeapTuple);
    bool result = heap_methods->tuple_fetch_row_version(relation, &slot->tts_tid,
                                                        snapshot, stub);
    ExecDropSingleTupleTableSlot(stub);
    return result;
}

static void
de_stage_single_row(Relation relation, TupleTableSlot *slot,
                    DeSegmentRef *segment, bool pending)
{
    if (pending)
    {
        de_segment_encode_pending(relation, slot, segment);
        de_delta_store(relation, segment);
    }
    else
    {
        de_segment_seal(relation, &slot, 1, segment);
        de_segment_register(relation, segment);
    }
}

static HeapTuple
de_single_directory_tuple(Relation relation, const DeSegmentRef *segment, bool pending)
{
    HeapTuple tuple = de_directory_tuple(relation, segment, 0);

    if (pending)
        memcpy((char *) tuple->t_data + tuple->t_len - DE_LOCATOR_SIZE,
               DE_DELTA_MAGIC, 8);
    return tuple;
}

static void
de_insert(Relation relation, TupleTableSlot *slot, CommandId cid, int options,
          BulkInsertState bulk)
{
    DeSegmentRef segment;
    HeapTuple tuple;
    bool pending = de_delta_enabled();

    de_write_check(relation);
    de_stage_single_row(relation, slot, &segment, pending);
    tuple = de_single_directory_tuple(relation, &segment, pending);
    heap_insert(relation, tuple, cid, options, bulk);
    slot->tts_tid = tuple->t_self;
    slot->tts_tableOid = RelationGetRelid(relation);
    heap_freetuple(tuple);
    pfree(segment.anchor);
    if (pending)
        de_delta_maybe_flush(relation);
}

static void
de_multi_insert(Relation relation, TupleTableSlot **slots, int count,
                CommandId cid, int options, BulkInsertState bulk)
{
    DeSegmentRef segment;
    TupleTableSlot **stubs;
    int offset;
    int i;

    if (count == 0)
        return;
    de_write_check(relation);
    for (offset = 0; offset < count;)
    {
        int batch = Min(count - offset, (int) de_segment_write_row_limit());

        de_segment_seal(relation, slots + offset, batch, &segment);
        de_segment_register(relation, &segment);
        stubs = palloc(sizeof(*stubs) * batch);
        for (i = 0; i < batch; ++i)
        {
            stubs[i] = MakeSingleTupleTableSlot(RelationGetDescr(relation), &TTSOpsHeapTuple);
            ExecStoreHeapTuple(de_directory_tuple(relation, &segment, i), stubs[i], true);
        }
        heap_multi_insert(relation, stubs, batch, cid, options, bulk);
        for (i = 0; i < batch; ++i)
        {
            slots[offset + i]->tts_tid = stubs[i]->tts_tid;
            slots[offset + i]->tts_tableOid = RelationGetRelid(relation);
            ExecDropSingleTupleTableSlot(stubs[i]);
        }
        pfree(stubs);
        pfree(segment.anchor);
        offset += batch;
    }
}

static void
de_speculative_insert(Relation relation, TupleTableSlot *slot, CommandId cid,
                      int options, BulkInsertState bulk, uint32 token)
{
    DeSegmentRef segment;
    HeapTuple tuple;
    bool pending = de_delta_enabled();

    de_write_check(relation);
    de_stage_single_row(relation, slot, &segment, pending);
    tuple = de_single_directory_tuple(relation, &segment, pending);
    HeapTupleHeaderSetSpeculativeToken(tuple->t_data, token);
    heap_insert(relation, tuple, cid, options | HEAP_INSERT_SPECULATIVE, bulk);
    slot->tts_tid = tuple->t_self;
    slot->tts_tableOid = RelationGetRelid(relation);
    heap_freetuple(tuple);
    pfree(segment.anchor);
}

static void
de_speculative_complete(Relation relation, TupleTableSlot *slot, uint32 token, bool succeeded)
{
    if (succeeded)
    {
        heap_finish_speculative(relation, &slot->tts_tid);
        de_delta_maybe_flush(relation);
    }
    else
        heap_abort_speculative(relation, &slot->tts_tid);
}

static TM_Result
de_delete(Relation relation, ItemPointer tid, CommandId cid, Snapshot snapshot,
          Snapshot crosscheck, bool wait, TM_FailureData *failure, bool changing_part)
{
    de_write_check(relation);
    return heap_methods->tuple_delete(relation, tid, cid, snapshot, crosscheck,
                                       wait, failure, changing_part);
}

static TM_Result
de_update(Relation relation, ItemPointer oldtid, TupleTableSlot *slot,
          CommandId cid, Snapshot snapshot, Snapshot crosscheck, bool wait,
          TM_FailureData *failure, LockTupleMode *lockmode, TU_UpdateIndexes *indexes)
{
    DeSegmentRef segment;
    HeapTuple tuple;
    TM_Result result;
    MemoryContext oldcontext;
    Bitmapset *forced_hot;
    Bitmapset *forced_key;
    List *index_oids;
    bool has_indexes;
    bool pending = de_delta_enabled();

    de_write_check(relation);
    de_stage_single_row(relation, slot, &segment, pending);
    tuple = de_single_directory_tuple(relation, &segment, pending);
    /*
     * PG18 heapam.c HeapDetermineColumnsInfo treats whole-row attnum 0 as
     * modified unconditionally. Directory attributes are NULL, so native
     * attribute comparison cannot detect logical index changes. Add that
     * sentinel to indexed relations' HOT-blocking and key bitmaps before
     * heap_update copies them. Their logical values therefore always get
     * new index entries and the strongest tuple lock. An indexless relation
     * can use native HOT chains; index builds below preserve their root TIDs.
     */
    index_oids = RelationGetIndexList(relation);
    has_indexes = index_oids != NIL;
    list_free(index_oids);
    if (has_indexes)
    {
        forced_hot = RelationGetIndexAttrBitmap(relation, INDEX_ATTR_BITMAP_HOT_BLOCKING);
        forced_key = RelationGetIndexAttrBitmap(relation, INDEX_ATTR_BITMAP_KEY);
        forced_hot = bms_add_member(forced_hot, -FirstLowInvalidHeapAttributeNumber);
        forced_key = bms_add_member(forced_key, -FirstLowInvalidHeapAttributeNumber);
        /* These are permanent AM semantics for this relcache entry. Store the
         * copies in its context and let normal invalidation manage their lifetime.
         * Restoring temporary pointers after heap_update would be unsafe because
         * a tuple-lock wait may process relcache invalidations. */
        oldcontext = MemoryContextSwitchTo(CacheMemoryContext);
        bms_free(relation->rd_hotblockingattr);
        relation->rd_hotblockingattr = bms_copy(forced_hot);
        bms_free(relation->rd_keyattr);
        relation->rd_keyattr = bms_copy(forced_key);
        MemoryContextSwitchTo(oldcontext);
        bms_free(forced_hot);
        bms_free(forced_key);
    }
    result = heap_update(relation, oldtid, tuple, cid, crosscheck, wait,
                         failure, lockmode, indexes);
    if (result == TM_Ok)
    {
        /* A concurrent index drop can leave the relation genuinely indexless
         * while the bitmap getters process relcache invalidations. */
        if (has_indexes && HeapTupleIsHeapOnly(tuple) && *indexes == TU_None)
        {
            index_oids = RelationGetIndexList(relation);
            has_indexes = index_oids != NIL;
            list_free(index_oids);
        }
        if (has_indexes && (*indexes != TU_All || HeapTupleIsHeapOnly(tuple)))
            elog(ERROR, "DUGRES directory update unexpectedly used HOT");
        if (!has_indexes &&
            (*indexes != (HeapTupleIsHeapOnly(tuple) ? TU_None : TU_All)))
            elog(ERROR, "DUGRES indexless update returned inconsistent HOT metadata");
        slot->tts_tid = tuple->t_self;
        slot->tts_tableOid = RelationGetRelid(relation);
    }
    heap_freetuple(tuple);
    pfree(segment.anchor);
    if (result == TM_Ok && pending)
        de_delta_maybe_flush(relation);
    return result;
}

static TM_Result
de_lock(Relation relation, ItemPointer tid, Snapshot snapshot, TupleTableSlot *slot,
        CommandId cid, LockTupleMode mode, LockWaitPolicy policy, uint8 flags,
        TM_FailureData *failure)
{
    TM_Result result = heap_methods->tuple_lock(relation, tid, snapshot, slot,
                                               cid, mode, policy, flags, failure);
    if (result == TM_Ok)
        de_expand(relation, slot);
    return result;
}

static bool
de_analyze_block(TableScanDesc descriptor, ReadStream *stream)
{
    DeColumnScan *scan = (DeColumnScan *) descriptor;
    bool result = heap_methods->scan_analyze_next_block(de_heap_scan(scan), stream);

    de_scan_sync(scan);
    return result;
}

static bool
de_analyze_next(TableScanDesc scan, TransactionId oldest, double *live,
                double *dead, TupleTableSlot *slot)
{
    DeColumnScan *column = (DeColumnScan *) scan;
    bool result = heap_methods->scan_analyze_next_tuple(de_heap_scan(column), oldest, live, dead, slot);

    de_scan_sync(column);
    if (!result)
        return false;
    de_expand(scan->rs_rd, slot);
    return true;
}

static bool
de_bitmap_next(TableScanDesc scan, TupleTableSlot *slot, bool *recheck,
               uint64 *lossy, uint64 *exact)
{
    DeColumnScan *column = (DeColumnScan *) scan;
    bool result = heap_methods->scan_bitmap_next_tuple(de_heap_scan(column), slot, recheck, lossy, exact);

    de_scan_sync(column);
    if (!result)
        return false;
    de_expand(scan->rs_rd, slot);
    return true;
}

static bool
de_sample_block(TableScanDesc descriptor, SampleScanState *state)
{
    DeColumnScan *scan = (DeColumnScan *) descriptor;
    bool result = heap_methods->scan_sample_next_block(de_heap_scan(scan), state);

    de_scan_sync(scan);
    return result;
}

static bool
de_sample_next(TableScanDesc scan, SampleScanState *state, TupleTableSlot *slot)
{
    DeColumnScan *column = (DeColumnScan *) scan;
    bool result = heap_methods->scan_sample_next_tuple(de_heap_scan(column), state, slot);

    de_scan_sync(column);
    if (!result)
        return false;
    de_expand(scan->rs_rd, slot);
    return true;
}

static double
de_index_build(Relation relation, Relation index, IndexInfo *info,
               bool allow_sync, bool anyvisible, bool progress,
               BlockNumber start, BlockNumber blocks,
               IndexBuildCallback callback, void *callback_state, TableScanDesc provided)
{
    TableScanDesc scan;
    TupleTableSlot *stub;
    TupleTableSlot *logical;
    EState *estate;
    ExprContext *context;
    ExprState *predicate;
    TransactionId oldest;
    Datum values[INDEX_MAX_KEYS];
    bool nulls[INDEX_MAX_KEYS];
    double live = 0;
    BlockNumber root_block = InvalidBlockNumber;
    OffsetNumber root_offsets[MaxHeapTuplesPerPage];

    if (info->ii_Concurrent || provided || anyvisible || info->ii_ParallelWorkers > 0)
        ereport(ERROR, (errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
                        errmsg("DUGRES colstore supports only ordinary serial index builds"),
                        errhint("Set max_parallel_maintenance_workers = 0 before creating an index.")));
    /* Normal CREATE INDEX holds ShareLock, excluding concurrent DML. */
    oldest = GetOldestNonRemovableTransactionId(relation);
    scan = heap_methods->scan_begin(relation, SnapshotAny, 0, NULL, NULL, SO_TYPE_SEQSCAN);
    heap_setscanlimits(scan, start, blocks);
    stub = MakeSingleTupleTableSlot(RelationGetDescr(relation), &TTSOpsBufferHeapTuple);
    logical = MakeSingleTupleTableSlot(RelationGetDescr(relation), &TTSOpsBufferHeapTuple);
    estate = CreateExecutorState();
    context = GetPerTupleExprContext(estate);
    context->ecxt_scantuple = logical;
    predicate = ExecPrepareQual(info->ii_Predicate, estate);
    while (heap_methods->scan_getnextslot(scan, ForwardScanDirection, stub))
    {
        BufferHeapTupleTableSlot *bslot = (BufferHeapTupleTableSlot *) stub;
        HeapTuple tuple = bslot->base.tuple;
        HTSV_Result status;
        bool alive;
        ItemPointerData index_tid = tuple->t_self;
        BlockNumber block = BufferGetBlockNumber(bslot->buffer);

        CHECK_FOR_INTERRUPTS();
        LockBuffer(bslot->buffer, BUFFER_LOCK_SHARE);
        /* As in heap index builds, index a HOT member under its root TID.
         * ShareLock excludes DML and the scan's buffer pin excludes pruning
         * while this page's mapping is in use. Redirected roots are included. */
        if (root_block != block)
        {
            heap_get_root_tuples(BufferGetPage(bslot->buffer), root_offsets);
            root_block = block;
        }
        status = HeapTupleSatisfiesVacuum(tuple, oldest, bslot->buffer);
        LockBuffer(bslot->buffer, BUFFER_LOCK_UNLOCK);
        if (status == HEAPTUPLE_DEAD)
            continue;
        if (status == HEAPTUPLE_INSERT_IN_PROGRESS &&
            !TransactionIdIsCurrentTransactionId(HeapTupleHeaderGetXmin(tuple->t_data)))
            ereport(ERROR, (errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
                            errmsg("DUGRES index build encountered a concurrent insertion")));
        alive = status == HEAPTUPLE_LIVE || status == HEAPTUPLE_INSERT_IN_PROGRESS;
        if (status == HEAPTUPLE_DELETE_IN_PROGRESS &&
            !TransactionIdIsCurrentTransactionId(HeapTupleHeaderGetUpdateXid(tuple->t_data)))
            ereport(ERROR, (errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
                            errmsg("DUGRES index build encountered a concurrent deletion")));
        /* Only a chain's surviving version gets an index entry. PostgreSQL's
         * indcheckxmin protection keeps the new index out of older snapshots
         * that could still need one of these skipped logical values. */
        if ((status == HEAPTUPLE_RECENTLY_DEAD ||
             status == HEAPTUPLE_DELETE_IN_PROGRESS) && HeapTupleIsHotUpdated(tuple))
        {
            info->ii_BrokenHotChain = true;
            continue;
        }
        /* Aborted/dead HOT members can legitimately have no root mapping.
         * Only validate the versions that will receive index entries. */
        if (HeapTupleIsHeapOnly(tuple))
        {
            OffsetNumber offset = ItemPointerGetOffsetNumber(&tuple->t_self);

            if (!OffsetNumberIsValid(offset) || offset > MaxHeapTuplesPerPage)
                ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
                                errmsg("DUGRES index build found an invalid heap-only tuple offset")));
            if (!OffsetNumberIsValid(root_offsets[offset - 1]))
            {
                LockBuffer(bslot->buffer, BUFFER_LOCK_SHARE);
                heap_get_root_tuples(BufferGetPage(bslot->buffer), root_offsets);
                LockBuffer(bslot->buffer, BUFFER_LOCK_UNLOCK);
            }
            if (!OffsetNumberIsValid(root_offsets[offset - 1]))
                ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
                                errmsg("DUGRES index build could not find a heap-only tuple's root")));
            ItemPointerSet(&index_tid, block, root_offsets[offset - 1]);
        }
        if (alive)
            live += 1;
        ResetExprContext(context);
        ExecCopySlot(logical, stub);
        de_expand(relation, logical);
        if (predicate && !ExecQual(predicate, context))
            continue;
        FormIndexDatum(info, logical, estate, values, nulls);
        callback(index, &index_tid, values, nulls, alive, callback_state);
    }
    heap_methods->scan_end(scan);
    ExecDropSingleTupleTableSlot(stub);
    ExecDropSingleTupleTableSlot(logical);
    FreeExecutorState(estate);
    info->ii_ExpressionsState = NIL;
    info->ii_PredicateState = NULL;
    return live;
}

static void
de_index_validate(Relation relation, Relation index, IndexInfo *info,
                  Snapshot snapshot, struct ValidateIndexState *state)
{
    ereport(ERROR, (errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
                    errmsg("DUGRES colstore does not support concurrent index validation")));
}

static void
de_copy_data(Relation relation, const RelFileLocator *locator)
{
    ereport(ERROR, (errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
                    errmsg("DUGRES colstore does not support physical relation copies")));
}

static void
de_cluster(Relation old, Relation new, Relation index, bool sort,
           TransactionId oldest, TransactionId *cutoff, MultiXactId *multi,
           double *tuples, double *vacuumed, double *recent)
{
    ereport(ERROR, (errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
                    errmsg("DUGRES colstore does not support CLUSTER or VACUUM FULL")));
}

static bool
de_needs_toast(Relation relation)
{
    return false;
}

static void
de_new_file(Relation relation, const RelFileLocator *locator, char persistence,
            TransactionId *freeze, MultiXactId *multi)
{
    if (persistence != RELPERSISTENCE_PERMANENT)
        ereport(ERROR, (errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
                        errmsg("DUGRES colstore requires permanent WAL-logged storage")));
    heap_methods->relation_set_new_filelocator(relation, locator, persistence, freeze, multi);
}

Datum
dugres_colstore_handler(PG_FUNCTION_ARGS)
{
    de_tableam_init();
    if (!methods_ready)
    {
        heap_methods = GetHeapamTableAmRoutine();
        memcpy(&column_methods, heap_methods, sizeof(column_methods));
        column_methods.scan_begin = de_scan_begin;
        column_methods.scan_end = de_scan_end;
        column_methods.scan_rescan = de_scan_rescan;
        column_methods.scan_getnextslot = de_scan_next;
        column_methods.scan_set_tidrange = de_scan_set_tidrange;
        column_methods.scan_getnextslot_tidrange = de_scan_next_tidrange;
        column_methods.index_fetch_tuple = de_index_fetch;
        column_methods.tuple_fetch_row_version = de_fetch;
        column_methods.tuple_satisfies_snapshot = de_satisfies;
        column_methods.tuple_insert = de_insert;
        column_methods.multi_insert = de_multi_insert;
        column_methods.tuple_insert_speculative = de_speculative_insert;
        column_methods.tuple_complete_speculative = de_speculative_complete;
        column_methods.tuple_update = de_update;
        column_methods.tuple_delete = de_delete;
        column_methods.tuple_lock = de_lock;
        column_methods.scan_analyze_next_tuple = de_analyze_next;
        column_methods.scan_analyze_next_block = de_analyze_block;
        column_methods.scan_bitmap_next_tuple = de_bitmap_next;
        column_methods.scan_sample_next_tuple = de_sample_next;
        column_methods.scan_sample_next_block = de_sample_block;
        column_methods.index_build_range_scan = de_index_build;
        column_methods.index_validate_scan = de_index_validate;
        column_methods.relation_copy_data = de_copy_data;
        column_methods.relation_copy_for_cluster = de_cluster;
        column_methods.relation_needs_toast_table = de_needs_toast;
        column_methods.relation_set_new_filelocator = de_new_file;
        methods_ready = true;
    }
    PG_RETURN_POINTER(&column_methods);
}
