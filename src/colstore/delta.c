#include "postgres.h"

#include "access/genam.h"
#include "access/heapam.h"
#include "access/table.h"
#include "access/xact.h"
#include "catalog/dependency.h"
#include "catalog/index.h"
#include "catalog/indexing.h"
#include "catalog/namespace.h"
#include "catalog/pg_am_d.h"
#include "catalog/pg_class.h"
#include "catalog/pg_collation_d.h"
#include "catalog/pg_namespace_d.h"
#include "catalog/pg_opfamily_d.h"
#include "catalog/pg_type.h"
#include "commands/extension.h"
#include "dugres/column_catalog.h"
#include "dugres/column_scan.h"
#include "dugres/delta.h"
#include "executor/executor.h"
#include "miscadmin.h"
#include "nodes/makefuncs.h"
#include "storage/bufmgr.h"
#include "utils/acl.h"
#include "utils/builtins.h"
#include "utils/fmgroids.h"
#include "utils/guc.h"
#include "utils/lsyscache.h"
#include "utils/memutils.h"
#include "utils/relcache.h"
#include "utils/snapmgr.h"
#include "utils/syscache.h"

PG_FUNCTION_INFO_V1(dugres_flush);

static bool delta_store = true;
static int delta_flush_rows = 4096;
static int delta_flush_mb = 8;
static bool maintenance_active;
static List *deferred_flushes = NIL;
static bool batchable_schema(Relation relation);

#define DE_DELTA_COUNTER_SLOTS 256
#define DE_DELTA_FALLBACK_BLOCKS 64

typedef struct DeWriteCounter
{
    Oid relation;
    uint32 writes;
    uint64 bytes;
    uint64 used;
    Oid heap_catalog;
    bool heap_after_valid;
    ItemPointerData heap_after;
    BlockNumber heap_limit;
} DeWriteCounter;

static DeWriteCounter write_counters[DE_DELTA_COUNTER_SLOTS];
static DeWriteCounter *recent_counter;
static uint64 counter_clock;

typedef struct DeDeferredFlush
{
    Oid relation;
    SubTransactionId subtransaction;
    uint64 remaining;
} DeDeferredFlush;

typedef struct DePendingRow
{
    ItemPointerData catalog_tid;
    char id[33];
    TupleTableSlot *slot;
    MemoryContext context;
} DePendingRow;

typedef struct DeDeltaWriter
{
    EState *estate;
    ResultRelInfo result;
    TupleTableSlot *slot;
} DeDeltaWriter;

typedef struct DeFlushProgress
{
    bool more;
} DeFlushProgress;

static uint32 flush_delta_batch(Relation relation, uint32 maximum_rows,
                                DeFlushProgress *progress);

static void
begin_delta_writer(Relation catalog, DeDeltaWriter *writer)
{
    writer->estate = CreateExecutorState();
    writer->estate->es_snapshot = GetActiveSnapshot();
    writer->estate->es_output_cid = GetCurrentCommandId(true);
    InitResultRelInfo(&writer->result, catalog, 0, NULL, 0);
    ExecOpenIndices(&writer->result, false);
    writer->slot = MakeSingleTupleTableSlot(RelationGetDescr(catalog), &TTSOpsHeapTuple);
}

static void
write_delta_indexes(Relation catalog, DeDeltaWriter *writer, HeapTuple tuple,
                    TU_UpdateIndexes update, bool is_update)
{
    List *recheck;

    if (update == TU_None)
        return;
    ExecStoreHeapTuple(tuple, writer->slot, false);
    writer->slot->tts_tableOid = RelationGetRelid(catalog);
    writer->slot->tts_tid = tuple->t_self;
    /* CatalogIndexInsert deliberately supports neither partial indexes nor
     * expressions. This private relation is an ordinary user heap, so use
     * the real executor predicate/unique-index machinery for each new tuple. */
    recheck = ExecInsertIndexTuples(&writer->result, writer->slot, writer->estate,
                                    is_update, false,
                                    NULL, NIL, update == TU_Summarizing);
    if (recheck != NIL)
        ereport(ERROR, (errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
                        errmsg("DUGRES private pending catalog cannot use deferred index constraints")));
    ExecClearTuple(writer->slot);
    ResetPerTupleExprContext(writer->estate);
}

static void
end_delta_writer(DeDeltaWriter *writer)
{
    ExecDropSingleTupleTableSlot(writer->slot);
    ExecCloseIndices(&writer->result);
    FreeExecutorState(writer->estate);
}

static void
reset_write_counters(void)
{
    memset(write_counters, 0, sizeof(write_counters));
    recent_counter = NULL;
    counter_clock = 0;
}

static DeWriteCounter *
write_counter(Oid relation)
{
    DeWriteCounter *result = NULL;
    int i;

    if (counter_clock == UINT64_MAX)
        reset_write_counters();
    if (recent_counter != NULL && recent_counter->relation == relation)
        result = recent_counter;
    else
    {
        DeWriteCounter *oldest = &write_counters[0];

        for (i = 0; i < DE_DELTA_COUNTER_SLOTS; ++i)
        {
            DeWriteCounter *candidate = &write_counters[i];

            if (candidate->relation == relation)
            {
                result = candidate;
                break;
            }
            if (candidate->used < oldest->used)
                oldest = candidate;
        }
        if (result == NULL)
        {
            result = oldest;
            memset(result, 0, sizeof(*result));
            result->relation = relation;
        }
    }
    result->used = ++counter_clock;
    recent_counter = result;
    return result;
}

static void
defer_flush(Relation relation, uint32 remaining)
{
    ListCell *cell;
    DeDeferredFlush *target = NULL;
    MemoryContext caller;
    SubTransactionId subtransaction = GetCurrentSubTransactionId();

    if (!remaining)
        return;
    foreach(cell, deferred_flushes)
    {
        DeDeferredFlush *candidate = lfirst(cell);

        if (candidate->relation == RelationGetRelid(relation) && candidate->subtransaction == subtransaction)
        {
            target = candidate;
            break;
        }
    }
    caller = MemoryContextSwitchTo(TopTransactionContext);
    if (target == NULL)
    {
        target = palloc0(sizeof(*target));
        target->relation = RelationGetRelid(relation);
        target->subtransaction = subtransaction;
        deferred_flushes = lappend(deferred_flushes, target);
    }
    if (target->remaining > UINT64_MAX - remaining)
        ereport(ERROR, (errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED), errmsg("DUGRES deferred pending-batch quota overflow")));
    target->remaining += remaining;
    MemoryContextSwitchTo(caller);
}

static void
delta_transaction_event(XactEvent event, void *argument)
{
    if ((event == XACT_EVENT_PRE_COMMIT || event == XACT_EVENT_PRE_PREPARE) && deferred_flushes != NIL)
    {
        ListCell *cell;

        /* A TableAM callback must never advance the caller's statement CID.
         * Only after that statement is finished can its private pending rows
         * be locked/updated without TM_Invisible or changed SQL visibility. */
        CommandCounterIncrement();
        PushActiveSnapshot(GetLatestSnapshot());
        PG_TRY();
        {
            foreach(cell, deferred_flushes)
            {
                DeDeferredFlush *target = lfirst(cell);
                Relation relation = try_table_open(target->relation, RowExclusiveLock);

                if (relation == NULL)
                    continue; /* The creating transaction may have dropped it. */
                write_counter(target->relation)->heap_after_valid = false;
                while (target->remaining && de_tableam_is_column(relation) && batchable_schema(relation))
                {
                    uint32 limit = Min(target->remaining, (uint64) delta_flush_rows);
                    DeFlushProgress progress;
                    uint32 flushed = flush_delta_batch(relation, limit, &progress);


                    if (flushed == 0 && !progress.more)
                        break;
                    target->remaining -= flushed;
                    CommandCounterIncrement();
                    UpdateActiveSnapshotCommandId();
                }
                table_close(relation, NoLock);
            }
        }
        PG_FINALLY();
        {
            PopActiveSnapshot();
        }
        PG_END_TRY();
    }
    if (event == XACT_EVENT_COMMIT || event == XACT_EVENT_ABORT ||
        event == XACT_EVENT_PARALLEL_COMMIT || event == XACT_EVENT_PARALLEL_ABORT || event == XACT_EVENT_PREPARE)
    {
        deferred_flushes = NIL;
        maintenance_active = false;
        if (event == XACT_EVENT_ABORT || event == XACT_EVENT_PARALLEL_ABORT)
            reset_write_counters();
    }
}

static void
delta_subtransaction_event(SubXactEvent event, SubTransactionId current,
                          SubTransactionId parent, void *argument)
{
    ListCell *cell;

    if (event == SUBXACT_EVENT_ABORT_SUB)
    {
        foreach(cell, deferred_flushes)
        {
            DeDeferredFlush *target = lfirst(cell);

            if (target->subtransaction == current)
            {
                pfree(target);
                deferred_flushes = foreach_delete_current(deferred_flushes, cell);
            }
        }
        /* Counters are cadence hints, never authoritative data. A safe reset
         * prevents rolled-back work from manufacturing a later flush quota. */
        reset_write_counters();
    }
    else if (event == SUBXACT_EVENT_COMMIT_SUB)
        foreach(cell, deferred_flushes)
        {
            DeDeferredFlush *target = lfirst(cell);

            if (target->subtransaction == current)
                target->subtransaction = parent;
        }
}

static void
check_id(const char *id)
{
    int i;

    if (strlen(id) != 32)
        ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
                        errmsg("invalid DUGRES pending row identifier")));
    for (i = 0; i < 32; ++i)
        if (!((id[i] >= '0' && id[i] <= '9') || (id[i] >= 'a' && id[i] <= 'f')))
            ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
                            errmsg("invalid DUGRES pending row identifier")));
}

static uint64
read_unsigned(const unsigned char *data, int bytes)
{
    uint64 value = 0;
    int i;

    for (i = 0; i < bytes; ++i)
        value |= (uint64) data[i] << (8 * i);
    return value;
}

static uint64
pending_anchor_shape(bytea *anchor, uint32 *columns)
{
    const unsigned char *data = (const unsigned char *) VARDATA_ANY(anchor);
    uint64 raw;

    if (VARSIZE_ANY_EXHDR(anchor) < 128 || memcmp(data, "DUGCOL01", 8) != 0 ||
        read_unsigned(data + 16, 4) != 1)
        ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
                        errmsg("DUGRES pending payload must contain exactly one encoded row")));
    *columns = read_unsigned(data + 20, 4);
    raw = read_unsigned(data + 32, 8);
    if (*columns == 0 || *columns > MaxHeapAttributeNumber || raw < (uint64) *columns * 56 ||
        raw > UINT64CONST(64) * 1024 * 1024)
        ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED), errmsg("DUGRES pending payload has an invalid shape")));
    /* decode_segment still authenticates and validates all body/layout data.
     * This guard also applies before an immutable decoded cache hit. */
    return raw;
}

static bool
pending_encoded_bound(Relation relation, TupleTableSlot *slot,
                      uint32 stored_columns, uint64 raw, uint64 *bound)
{
    volatile bool fits = true;
    MemoryContext caller = CurrentMemoryContext;

    if (stored_columns < (uint32) RelationGetDescr(relation)->natts)
    {
        /* Added-column defaults can be much wider than the old payload.
         * Normalize an owned row only to estimate this batch's exact source
         * shape; no file or catalog entry is installed by the encoder. */
        PG_TRY();
        {
            DeSegmentRef estimate;
            uint32 columns;

            de_segment_encode_pending(relation, slot, &estimate);
            raw = pending_anchor_shape(estimate.anchor, &columns);
            pfree(estimate.anchor);
        }
        PG_CATCH();
        {
            ErrorData *error;

            MemoryContextSwitchTo(caller);
            error = CopyErrorData();
            FlushErrorState();
            if (error->sqlerrcode != ERRCODE_PROGRAM_LIMIT_EXCEEDED)
                ReThrowError(error);
            FreeErrorData(error);
            fits = false; /* Keep a valid oversized/defaulted row in WAL delta. */
        }
        PG_END_TRY();
    }
    if (!fits)
        return false;
    /* Per-row directory/offset overhead is deliberately overcounted. Adding
     * eight bytes per physical attribute covers integer widening when one
     * outlier widens the merged block for every row. Compression is optional
     * and never required for this conservative writer admission bound. */
    *bound = raw + (uint64) RelationGetDescr(relation)->natts * 8;
    return true;
}

static Relation
delta_catalog(LOCKMODE mode)
{
    Oid extension = get_extension_oid("dugres", false);
    Oid namespace = get_namespace_oid("dugres_internal", false);
    Oid oid = get_relname_relid("delta_rows", namespace);
    Relation result;
    TupleDesc desc;
    static const Oid types[] = {OIDOID, TEXTOID, BYTEAOID, TEXTOID, INT4OID};
    int i;

    if (!OidIsValid(oid) || getExtensionOfObject(RelationRelationId, oid) != extension)
        ereport(ERROR, (errcode(ERRCODE_OBJECT_NOT_IN_PREREQUISITE_STATE),
                        errmsg("DUGRES private pending-row catalog is missing or is not extension-owned"),
                        errhint("Initialize the current extension schema before enabling dugres.delta_store.")));
    result = table_open(oid, mode);
    desc = RelationGetDescr(result);
    if (result->rd_tableam != GetHeapamTableAmRoutine() ||
        result->rd_rel->relpersistence != RELPERSISTENCE_PERMANENT ||
        result->rd_rel->relrowsecurity || desc->natts != lengthof(types))
        ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
                        errmsg("DUGRES private pending-row catalog has an invalid definition")));
    for (i = 0; i < lengthof(types); ++i)
        if (TupleDescAttr(desc, i)->attisdropped || TupleDescAttr(desc, i)->atttypid != types[i])
            ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
                            errmsg("DUGRES private pending-row catalog has an invalid column")));
    return result;
}

static bool
valid_index(Relation index)
{
    return index->rd_rel->relam == BTREE_AM_OID && index->rd_index->indisvalid &&
           index->rd_index->indisready && index->rd_index->indislive &&
           !index->rd_index->indcheckxmin && index->rd_index->indnatts == 2 &&
           index->rd_index->indnkeyatts == 2 && index->rd_index->indkey.values[0] == 1 &&
           index->rd_index->indkey.values[1] == 2 &&
           index->rd_opfamily[0] == OID_BTREE_FAM_OID &&
           index->rd_opfamily[1] == TEXT_BTREE_FAM_OID &&
           index->rd_indcollation[1] == DEFAULT_COLLATION_OID;
}

static Relation
lookup_index(Relation catalog, bool pending)
{
    Relation result = NULL;
    List *indexes;
    ListCell *cell;
    Oid primary;

    if (IgnoreSystemIndexes)
        return NULL;
    primary = RelationGetPrimaryKeyIndex(catalog, false);
    indexes = RelationGetIndexList(catalog);
    foreach(cell, indexes)
    {
        Oid oid = lfirst_oid(cell);
        Relation index;
        bool matches = false;

        if (ReindexIsProcessingIndex(oid) || (!pending && oid != primary))
            continue;
        index = index_open(oid, AccessShareLock);
        if (valid_index(index))
        {
            List *predicate = RelationGetIndexPredicate(index);

            if (!pending)
                matches = index->rd_index->indisunique && predicate == NIL;
            else if (list_length(predicate) == 1 && IsA(linitial(predicate), NullTest))
            {
                NullTest *test = linitial_node(NullTest, predicate);

                if (test->nulltesttype == IS_NOT_NULL && !test->argisrow && IsA(test->arg, Var))
                {
                    Var *var = (Var *) test->arg;

                    matches = var->varno == 1 && var->varattno == 3 &&
                              var->vartype == BYTEAOID && var->varlevelsup == 0;
                }
            }
        }
        if (matches)
        {
            result = index;
            break;
        }
        index_close(index, AccessShareLock);
    }
    list_free(indexes);
    return result;
}

static bool
batchable_schema(Relation relation)
{
    TupleDesc desc = RelationGetDescr(relation);
    int i;

    /* The initial sealer uses receive/send to recode rows. Arbitrary user
     * callbacks need not round-trip identically and must never change the
     * value behind an immutable row ID. Such rows stay in durable WAL delta
     * storage until a byte-preserving encoded merge is available. */
    for (i = 0; i < desc->natts; ++i)
    {
        Form_pg_attribute field = TupleDescAttr(desc, i);
        HeapTuple tuple;
        Form_pg_type type;
        bool valid;

        if (field->attisdropped)
            continue;
        tuple = SearchSysCache1(TYPEOID, ObjectIdGetDatum(field->atttypid));
        if (!HeapTupleIsValid(tuple))
            return false;
        type = (Form_pg_type) GETSTRUCT(tuple);
        valid = field->atttypid < FirstNormalObjectId &&
                type->typnamespace == PG_CATALOG_NAMESPACE &&
                type->typtype == TYPTYPE_BASE && type->typisdefined;
        ReleaseSysCache(tuple);
        if (!valid)
            return false;
    }
    return true;
}

void
de_delta_init(void)
{
    DefineCustomBoolVariable("dugres.delta_store", "Stage single-row writes in WAL-logged pending storage.", NULL,
                             &delta_store, true, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomIntVariable("dugres.delta_flush_rows", "Single-row writes between bounded pending-batch attempts.", NULL,
                            &delta_flush_rows, 4096, 1, 65536, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomIntVariable("dugres.delta_flush_mb", "Logical tuple byte budget per pending-batch attempt.", NULL,
                            &delta_flush_mb, 8, 1, 64, PGC_SUSET, GUC_UNIT_MB, NULL, NULL, NULL);
    RegisterXactCallback(delta_transaction_event, NULL);
    RegisterSubXactCallback(delta_subtransaction_event, NULL);
}

bool
de_delta_enabled(void)
{
    return delta_store;
}

void
de_delta_store(Relation relation, const DeSegmentRef *pending)
{
    Relation catalog;
    Datum values[5];
    bool nulls[5] = {false, false, false, true, true};
    HeapTuple tuple;
    uint32 columns;
    uint64 raw;
    DeWriteCounter *counter;
    DeDeltaWriter writer;

    check_id(pending->id);
    if (pending->rows != 1 || pending->anchor == NULL)
        elog(ERROR, "DUGRES pending storage requires one owned encoded row");
    raw = pending_anchor_shape(pending->anchor, &columns);
    catalog = delta_catalog(RowExclusiveLock);
    values[0] = ObjectIdGetDatum(RelationGetRelid(relation));
    values[1] = CStringGetTextDatum(pending->id);
    values[2] = PointerGetDatum(pending->anchor);
    values[3] = (Datum) 0;
    values[4] = (Datum) 0;
    tuple = heap_form_tuple(RelationGetDescr(catalog), values, nulls);
    begin_delta_writer(catalog, &writer);
    heap_insert(catalog, tuple, GetCurrentCommandId(true), 0, NULL);
    write_delta_indexes(catalog, &writer, tuple, TU_All, false);
    end_delta_writer(&writer);
    heap_freetuple(tuple);
    pfree(DatumGetPointer(values[1]));
    table_close(catalog, NoLock);
    counter = write_counter(RelationGetRelid(relation));
    counter->bytes = counter->bytes > UINT64_MAX - raw ? UINT64_MAX : counter->bytes + raw;
}

void
de_delta_read(Relation relation, const char *id, bool projected,
              const Bitmapset *attributes, TupleTableSlot *slot)
{
    MemoryContext caller = CurrentMemoryContext;
    MemoryContext temporary = AllocSetContextCreate(caller, "DUGRES pending row lookup", ALLOCSET_SMALL_SIZES);
    Relation catalog;
    Relation index;
    ScanKeyData keys[2];
    SysScanDesc scan;
    HeapTuple tuple;
    text *identifier;
    bytea *payload = NULL;
    char *segment = NULL;
    int32 row = -1;
    bool isnull;
    Datum value;

    check_id(id);
    MemoryContextSwitchTo(temporary);
    catalog = delta_catalog(AccessShareLock);
    index = lookup_index(catalog, false);
    identifier = cstring_to_text(id);
    ScanKeyInit(&keys[0], 1, BTEqualStrategyNumber, F_OIDEQ, ObjectIdGetDatum(RelationGetRelid(relation)));
    ScanKeyInit(&keys[1], 2, BTEqualStrategyNumber, F_TEXTEQ, PointerGetDatum(identifier));
    /* The public heap tuple establishes visibility. A stable row ID is never
     * reused, and every location transition preserves its logical value.
     * SnapshotSelf sees this command's row or either complete representation
     * across a concurrent batch commit, including under an older snapshot. */
    scan = systable_beginscan(catalog, index ? RelationGetRelid(index) : InvalidOid,
                             index != NULL, SnapshotSelf, 2, keys);
    tuple = systable_getnext(scan);
    if (!HeapTupleIsValid(tuple))
        ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED), errmsg("DUGRES pending row has no WAL-backed location")));
    value = heap_getattr(tuple, 3, RelationGetDescr(catalog), &isnull);
    if (!isnull)
    {
        bool location_null;

        payload = DatumGetByteaPCopy(value);
        (void) heap_getattr(tuple, 4, RelationGetDescr(catalog), &location_null);
        if (!location_null)
            ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED), errmsg("DUGRES pending row has conflicting representations")));
        (void) heap_getattr(tuple, 5, RelationGetDescr(catalog), &location_null);
        if (!location_null)
            ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED), errmsg("DUGRES pending row has conflicting representations")));
    }
    else
    {
        value = heap_getattr(tuple, 4, RelationGetDescr(catalog), &isnull);
        if (isnull)
            ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED), errmsg("DUGRES sealed pending row has no segment")));
        segment = TextDatumGetCString(value);
        check_id(segment);
        value = heap_getattr(tuple, 5, RelationGetDescr(catalog), &isnull);
        if (isnull || (row = DatumGetInt32(value)) < 0 || row >= 65536)
            ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED), errmsg("DUGRES sealed pending row has an invalid row index")));
    }
    systable_endscan(scan);
    if (index)
        index_close(index, AccessShareLock);
    table_close(catalog, AccessShareLock);
    /* Both branches use copied data after releasing catalog buffers, before
     * arbitrary type receive callbacks can run nested SQL or reset caches. */
    if (payload)
    {
        uint32 columns;

        (void) pending_anchor_shape(payload, &columns);
        de_segment_read_anchor(relation, id, payload, 0, projected, attributes, slot);
    }
    else if (projected)
        de_segment_read_tuple_projected(relation, segment, row, attributes, slot);
    else
        de_segment_read_tuple(relation, segment, row, slot);
    MemoryContextSwitchTo(caller);
    MemoryContextDelete(temporary);
}

static uint32
flush_delta_batch(Relation relation, uint32 maximum_rows, DeFlushProgress *progress)
{
    MemoryContext caller = CurrentMemoryContext;
    MemoryContext work;
    uint32 count = 0;

    if (progress)
        progress->more = false;

    if (maintenance_active)
        ereport(ERROR, (errcode(ERRCODE_OBJECT_IN_USE), errmsg("DUGRES pending-batch maintenance is already active in this backend")));
    if (maximum_rows == 0 || maximum_rows > 65536)
        ereport(ERROR, (errcode(ERRCODE_INVALID_PARAMETER_VALUE), errmsg("DUGRES pending batch row limit must be between 1 and 65536")));
    if (!batchable_schema(relation))
        ereport(ERROR, (errcode(ERRCODE_FEATURE_NOT_SUPPORTED),
                        errmsg("DUGRES pending-batch recoding currently requires builtin base types"),
                        errdetail("Custom and domain values remain readable in WAL pending storage; a byte-preserving merge is not implemented.")));
    maximum_rows = Min(maximum_rows, de_segment_write_row_limit());
    work = AllocSetContextCreate(caller, "DUGRES pending-batch maintenance", ALLOCSET_DEFAULT_SIZES);
    maintenance_active = true;
    PG_TRY();
    {
        Relation catalog;
        Relation index;
        ScanKeyData key;
        SysScanDesc scan = NULL;
        TableScanDesc heap_scan = NULL;
        TupleTableSlot *heap_slot = NULL;
        HeapTuple candidate;
        TupleDesc desc;
        DePendingRow *pending;
        TupleTableSlot **slots;
        uint64 bytes = 0;
        uint64 budget = (uint64) delta_flush_mb * 1024U * 1024U;
        uint64 encoded_bytes = 128;
        uint64 write_limit = de_segment_write_byte_limit();
        uint32 examined = 0;
        uint32 scan_budget = Max(maximum_rows, 256U);
        DeWriteCounter *cursor = NULL;
        BlockNumber window_end = 0;
        bool reached_end = false;
        uint32 i;

        MemoryContextSwitchTo(work);
        pending = palloc0(sizeof(*pending) * maximum_rows);
        slots = palloc(sizeof(*slots) * maximum_rows);
        catalog = delta_catalog(RowExclusiveLock);
        index = lookup_index(catalog, true);
        desc = RelationGetDescr(catalog);
        if (index)
        {
            ScanKeyInit(&key, 1, BTEqualStrategyNumber, F_OIDEQ, ObjectIdGetDatum(RelationGetRelid(relation)));
            scan = systable_beginscan(catalog, RelationGetRelid(index), true, SnapshotSelf, 1, &key);
        }
        else
        {
            ItemPointerData minimum;
            ItemPointerData maximum;
            BlockNumber blocks = RelationGetNumberOfBlocks(catalog);

            /* A bounded fallback must not restart behind the same redirected
             * prefix on every attempt. Keep only a physical position hint;
             * descriptors, buffers and snapshots never cross calls/xacts. */
            cursor = write_counter(RelationGetRelid(relation));
            if (!cursor->heap_after_valid || cursor->heap_catalog != RelationGetRelid(catalog) ||
                ItemPointerGetBlockNumber(&cursor->heap_after) >= blocks)
            {
                cursor->heap_catalog = RelationGetRelid(catalog);
                cursor->heap_limit = blocks;
                ItemPointerSet(&cursor->heap_after, 0, 0);
                cursor->heap_after_valid = true;
            }
            minimum = cursor->heap_after;
            if (ItemPointerGetOffsetNumber(&minimum) == MaxOffsetNumber)
                ItemPointerSet(&minimum, ItemPointerGetBlockNumber(&minimum) + 1, 0);
            else
                ItemPointerSet(&minimum, ItemPointerGetBlockNumber(&minimum),
                               ItemPointerGetOffsetNumber(&minimum) + 1);
            window_end = Min((uint64) ItemPointerGetBlockNumber(&minimum) + DE_DELTA_FALLBACK_BLOCKS,
                             (uint64) cursor->heap_limit);
            ItemPointerSet(&maximum, window_end, 0);
            heap_scan = table_beginscan_tidrange(catalog, SnapshotSelf, &minimum, &maximum);
            heap_slot = MakeSingleTupleTableSlot(desc, &TTSOpsBufferHeapTuple);
        }
        while (count < maximum_rows && examined < scan_budget)
        {
            bool isnull;
            HeapTupleData locked;
            HeapTuple owned;
            Buffer buffer = InvalidBuffer;
            TM_FailureData failure;
            TM_Result result;
            MemoryContext row_context;
            bytea *anchor;
            Datum value;
            char *id;
            Size logical_bytes;
            bool should_free;
            HeapTuple logical;
            uint64 raw;
            uint64 encoded_bound;
            uint32 stored_columns;
            bool fits;

            CHECK_FOR_INTERRUPTS();
            if (index)
                candidate = systable_getnext(scan);
            else if (table_scan_getnextslot_tidrange(heap_scan, ForwardScanDirection, heap_slot))
                candidate = ExecFetchSlotHeapTuple(heap_slot, false, &should_free);
            else
                candidate = NULL;
            if (!HeapTupleIsValid(candidate))
            {
                reached_end = true;
                break;
            }
            ++examined;
            if (!index)
            {
                cursor->heap_after = candidate->t_self;
                value = heap_getattr(candidate, 1, desc, &isnull);
                if (isnull)
                    ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED), errmsg("DUGRES pending row has no table owner")));
                if (DatumGetObjectId(value) != RelationGetRelid(relation))
                    continue;
            }
            (void) heap_getattr(candidate, 3, desc, &isnull);
            if (isnull)
                continue;
            if (TransactionIdIsCurrentTransactionId(HeapTupleHeaderGetRawXmin(candidate->t_data)) &&
                HeapTupleHeaderGetCmin(candidate->t_data) >= GetCurrentCommandId(false))
                continue; /* PRE_COMMIT drains this command after it completes. */
            memset(&locked, 0, sizeof(locked));
            locked.t_self = candidate->t_self;
            result = heap_lock_tuple(catalog, &locked, GetCurrentCommandId(false), LockTupleExclusive,
                                     LockWaitSkip, false, &buffer, &failure);
            if (result != TM_Ok)
            {
                if (BufferIsValid(buffer))
                    ReleaseBuffer(buffer);
                continue;
            }
            row_context = AllocSetContextCreate(work, "DUGRES owned pending batch row", ALLOCSET_SMALL_SIZES);
            MemoryContextSwitchTo(row_context);
            owned = heap_copytuple(&locked);
            ReleaseBuffer(buffer);
            value = heap_getattr(owned, 3, desc, &isnull);
            if (isnull)
            {
                MemoryContextSwitchTo(work);
                MemoryContextDelete(row_context);
                continue;
            }
            anchor = DatumGetByteaPCopy(value);
            raw = pending_anchor_shape(anchor, &stored_columns);
            value = heap_getattr(owned, 2, desc, &isnull);
            if (isnull)
                ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED), errmsg("DUGRES pending batch row has a NULL identifier")));
            id = TextDatumGetCString(value);
            check_id(id);
            strlcpy(pending[count].id, id, sizeof(pending[count].id));
            pending[count].catalog_tid = owned->t_self;
            pending[count].context = row_context;
            pending[count].slot = MakeSingleTupleTableSlot(RelationGetDescr(relation), &TTSOpsHeapTuple);
            de_segment_read_anchor(relation, id, anchor, 0, false, NULL, pending[count].slot);
            pfree(anchor);
            pfree(id);
            heap_freetuple(owned);
            logical = ExecFetchSlotHeapTuple(pending[count].slot, false, &should_free);
            logical_bytes = logical->t_len;
            fits = pending_encoded_bound(relation, pending[count].slot, stored_columns, raw, &encoded_bound);
            MemoryContextSwitchTo(work);
            if (!fits || encoded_bound > write_limit - 128)
            {
                ExecDropSingleTupleTableSlot(pending[count].slot);
                MemoryContextDelete(row_context);
                memset(&pending[count], 0, sizeof(pending[count]));
                continue;
            }
            if (count && (bytes >= budget || logical_bytes > budget - bytes || encoded_bound > write_limit - encoded_bytes))
            {
                ExecDropSingleTupleTableSlot(pending[count].slot);
                MemoryContextDelete(row_context);
                memset(&pending[count], 0, sizeof(pending[count]));
                break;
            }
            bytes += logical_bytes;
            encoded_bytes += encoded_bound;
            slots[count] = pending[count].slot;
            ++count;
            if (bytes >= budget)
                break;
        }
        if (index)
        {
            systable_endscan(scan);
            index_close(index, AccessShareLock);
        }
        else
        {
            ExecDropSingleTupleTableSlot(heap_slot);
            table_endscan(heap_scan);
            if (reached_end)
            {
                ItemPointerSet(&cursor->heap_after, window_end, 0);
                cursor->heap_after_valid = window_end < cursor->heap_limit;
            }
            if (progress)
                progress->more = cursor->heap_after_valid;
        }
        if (count)
        {
            DeSegmentRef sealed;
            DeDeltaWriter writer;

            de_segment_seal(relation, slots, count, &sealed);
            de_segment_register(relation, &sealed);
            begin_delta_writer(catalog, &writer);
            for (i = 0; i < count; ++i)
            {
                Datum values[5];
                bool nulls[5] = {false, false, true, false, false};
                HeapTuple replacement;
                TM_Result updated;
                TM_FailureData failure;
                LockTupleMode lockmode;
                TU_UpdateIndexes indexes;

                values[0] = ObjectIdGetDatum(RelationGetRelid(relation));
                values[1] = CStringGetTextDatum(pending[i].id);
                values[2] = (Datum) 0;
                values[3] = CStringGetTextDatum(sealed.id);
                values[4] = Int32GetDatum(i);
                replacement = heap_form_tuple(desc, values, nulls);
                updated = heap_update(catalog, &pending[i].catalog_tid, replacement,
                                      GetCurrentCommandId(true), InvalidSnapshot, true,
                                      &failure, &lockmode, &indexes);
                if (updated != TM_Ok)
                    elog(ERROR, "DUGRES locked pending row changed during batch sealing");
                write_delta_indexes(catalog, &writer, replacement, indexes, true);
                heap_freetuple(replacement);
                pfree(DatumGetPointer(values[1]));
                pfree(DatumGetPointer(values[3]));
                ExecDropSingleTupleTableSlot(pending[i].slot);
                MemoryContextDelete(pending[i].context);
            }
            end_delta_writer(&writer);
            pfree(sealed.anchor);
        }
        table_close(catalog, NoLock);
        MemoryContextSwitchTo(caller);
    }
    PG_FINALLY();
    {
        maintenance_active = false;
        MemoryContextSwitchTo(caller);
        MemoryContextDelete(work);
    }
    PG_END_TRY();
    return count;
}

uint32
de_delta_flush(Relation relation, uint32 maximum_rows)
{
    return flush_delta_batch(relation, maximum_rows, NULL);
}

void
de_delta_maybe_flush(Relation relation)
{
    DeWriteCounter *counter;
    uint32 requested;

    if (maintenance_active || !delta_store)
        return;
    counter = write_counter(RelationGetRelid(relation));
    ++counter->writes;
    if (counter->writes < (uint32) delta_flush_rows && counter->bytes < (uint64) delta_flush_mb * 1024U * 1024U)
        return;
    requested = Min(counter->writes, (uint32) delta_flush_rows);
    counter->writes = 0;
    counter->bytes = 0;
    if (batchable_schema(relation))
    {
        uint32 flushed = de_delta_flush(relation, requested);

        defer_flush(relation, requested - flushed);
    }
}

Datum
dugres_flush(PG_FUNCTION_ARGS)
{
    Oid oid = PG_GETARG_OID(0);
    int32 maximum = PG_GETARG_INT32(1);
    Relation relation = table_open(oid, RowExclusiveLock);
    uint32 result;

    if (!object_ownercheck(RelationRelationId, oid, GetUserId()))
        aclcheck_error(ACLCHECK_NOT_OWNER, OBJECT_TABLE, RelationGetRelationName(relation));
    if (!de_tableam_is_column(relation))
        ereport(ERROR, (errcode(ERRCODE_WRONG_OBJECT_TYPE), errmsg("DUGRES pending-batch maintenance requires a colstore table")));
    result = de_delta_flush(relation, maximum);
    table_close(relation, NoLock);
    PG_RETURN_INT32(result);
}
