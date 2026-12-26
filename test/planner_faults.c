/* SPDX-License-Identifier: MIT
 * Test-only ExecutorStart fault injection. This module is never installed in
 * the product runtime. It invalidates only the unused source copy after native
 * child initialization, forcing request validation to use the original plan.
 */
#include "postgres.h"
#include "executor/executor.h"
#include "fmgr.h"
#include "miscadmin.h"
#include "nodes/extensible.h"
#include "utils/guc.h"

PG_MODULE_MAGIC;

void _PG_init(void);
void _PG_fini(void);

static ExecutorStart_hook_type previous_start;
static bool invalidate_request;

static bool
contains_dugres(Plan *plan)
{
    if (plan == NULL)
        return false;
    check_stack_depth();
    if (IsA(plan, CustomScan) &&
        strcmp(((CustomScan *) plan)->methods->CustomName, "DugresAggregate") == 0)
        return true;
    return contains_dugres(outerPlan(plan)) || contains_dugres(innerPlan(plan));
}

static void
validate_ids(Plan *plan, Bitmapset **seen)
{
    if (plan == NULL)
        return;
    check_stack_depth();
    /* PostgreSQL 18 assigns the original root ID zero. Added nodes must avoid
     * collisions without changing that native numbering convention. */
    if (plan->plan_node_id < 0 || bms_is_member(plan->plan_node_id, *seen))
        elog(ERROR, "Planner acceptance found a negative or duplicate plan node ID");
    *seen = bms_add_member(*seen, plan->plan_node_id);
    validate_ids(outerPlan(plan), seen);
    validate_ids(innerPlan(plan), seen);
    if (IsA(plan, CustomScan))
    {
        ListCell *cell;

        foreach(cell, ((CustomScan *) plan)->custom_plans)
            validate_ids(lfirst(cell), seen);
    }
}

static void
invalidate_source(Plan *plan)
{
    if (plan == NULL)
        return;
    check_stack_depth();
    if (IsA(plan, CustomScan))
    {
        CustomScan *scan = (CustomScan *) plan;

        if (strcmp(scan->methods->CustomName, "DugresAggregate") == 0 &&
            list_length(scan->custom_plans) == 2 &&
            IsA(lsecond(scan->custom_plans), SeqScan))
        {
            SeqScan *source = lsecond(scan->custom_plans);

            source->scan.plan.targetlist = NIL;
            return;
        }
    }
    invalidate_source(outerPlan(plan));
    invalidate_source(innerPlan(plan));
}

static void
start_executor(QueryDesc *query, int flags)
{
    if (previous_start)
        previous_start(query, flags);
    else
        standard_ExecutorStart(query, flags);
    if (contains_dugres(query->plannedstmt->planTree))
    {
        Bitmapset *seen = NULL;

        validate_ids(query->plannedstmt->planTree, &seen);
        bms_free(seen);
    }
    if (invalidate_request && !(flags & EXEC_FLAG_EXPLAIN_ONLY))
        invalidate_source(query->plannedstmt->planTree);
}

void
_PG_init(void)
{
    DefineCustomBoolVariable("dugres_test.invalidate_request",
                             "Invalidate the source copy for a test-only request fallback.", NULL,
                             &invalidate_request, false, PGC_SUSET, 0, NULL, NULL, NULL);
    previous_start = ExecutorStart_hook;
    ExecutorStart_hook = start_executor;
}

void
_PG_fini(void)
{
    if (ExecutorStart_hook == start_executor)
        ExecutorStart_hook = previous_start;
}
