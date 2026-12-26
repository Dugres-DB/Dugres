#ifndef DUGRES_DELTA_H
#define DUGRES_DELTA_H

#include "dugres/column_storage.h"

/* Stable IDs name immutable logical row versions. Only their backing
 * representation changes when a pending anchor is sealed into a batch. */
extern void de_delta_init(void);
extern bool de_delta_enabled(void);
extern void de_delta_store(Relation relation, const DeSegmentRef *pending);
extern void de_delta_read(Relation relation, const char *id, bool projected,
                          const Bitmapset *attributes, TupleTableSlot *slot);
extern void de_delta_maybe_flush(Relation relation);
extern uint32 de_delta_flush(Relation relation, uint32 maximum_rows);

#endif
