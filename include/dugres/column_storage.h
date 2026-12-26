#ifndef DUGRES_COLUMN_STORAGE_H
#define DUGRES_COLUMN_STORAGE_H

#include "postgres.h"
#include "executor/tuptable.h"
#include "dugres/column_scan.h"
#include "utils/rel.h"

/*
 * Files are immutable.  The full encoded recovery anchor must be registered in
 * the caller's transaction alongside its MVCC directory tuples.  A returned
 * anchor belongs to CurrentMemoryContext and is safe to pass to heap/TOAST.
 * The v1 format records the producing PostgreSQL major, encoding and ABI;
 * arbitrary type binary I/O is intentionally not a portable interchange format.
 */
typedef struct DeSegmentRef
{
    char id[33];
    bytea *anchor;
    uint32 rows;
} DeSegmentRef;

extern void de_storage_init(void);
extern uint32 de_segment_write_row_limit(void);
extern uint64 de_segment_write_byte_limit(void);
extern uint64 de_segment_cached_builtin_rows(void);
extern uint64 de_segment_context_rows(void);
extern void de_segment_seal(Relation relation, TupleTableSlot **slots,
                            uint32 rows, DeSegmentRef *result);
/* Encode a WAL-backed pending row without creating external files. */
extern void de_segment_encode_pending(Relation relation, TupleTableSlot *slot,
                                      DeSegmentRef *result);
extern void de_segment_read_anchor(Relation relation, const char *id,
                                   bytea *anchor, uint32 row, bool projected,
                                   const Bitmapset *attributes, TupleTableSlot *slot);
extern void de_segment_read_tuple(Relation relation, const char *id,
                                  uint32 row, TupleTableSlot *slot);
extern void de_segment_read_tuple_projected(Relation relation, const char *id,
                                            uint32 row, const Bitmapset *attributes,
                                            TupleTableSlot *slot);
extern uint64 de_segment_cache_epoch(void);
extern bool de_segment_zone_check(Relation relation, const char *id, uint32 row,
                                  const DeZoneClause *clauses, int count,
                                  uint32 *rows, uint64 *epoch);
extern void de_segment_restore(const char *id, bytea *anchor);
extern void de_segment_cache_reset(void);
extern void de_segment_validate_anchor(bytea *anchor);

/*
 * Implemented by the transactional segment catalog, not the file codec.
 * Return a detoasted palloc-owned bytea in CurrentMemoryContext, or NULL.
 */
extern bytea *de_segment_lookup_anchor(Relation relation, const char *id);

#endif
