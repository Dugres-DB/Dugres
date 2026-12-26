/* SPDX-License-Identifier: MIT */
#ifndef DUGRES_COLUMN_SCAN_H
#define DUGRES_COLUMN_SCAN_H

#include "postgres.h"
#include "access/relscan.h"
#include "nodes/bitmapset.h"
#include "utils/rel.h"

typedef enum DeZoneOperator
{
    DE_ZONE_EQUAL,
    DE_ZONE_NOT_EQUAL,
    DE_ZONE_LESS,
    DE_ZONE_LESS_EQUAL,
    DE_ZONE_GREATER,
    DE_ZONE_GREATER_EQUAL,
    DE_ZONE_IS_NULL,
    DE_ZONE_IS_NOT_NULL
} DeZoneOperator;

typedef struct DeZoneClause
{
    AttrNumber attribute;
    Oid type;
    DeZoneOperator operation;
    bool constant_is_null;
    int64 constant;
} DeZoneClause;

typedef struct DeColumnScanStats
{
    uint64 directory_rows;
    uint64 materialized_rows;
    uint64 zone_checks;
    uint64 zone_rows_pruned;
    uint64 zone_runs_pruned;
    uint32 selected_attributes;
} DeColumnScanStats;

extern bool de_tableam_is_column(Relation relation);
/* Bitmap members are zero-based physical attributes, including dropped holes.
 * A NULL bitmap selects no user attributes; only this API enables projection. */
extern bool de_column_scan_configure(TableScanDesc scan, const Bitmapset *attributes,
                                     const DeZoneClause *clauses, int count);
extern bool de_column_scan_stats(TableScanDesc scan, DeColumnScanStats *result);

#endif
