/* SPDX-License-Identifier: MIT
 * A deliberately small, exact SQL offload boundary. PostgreSQL owns planning,
 * ACL checks, snapshots and TableAM tuple access; vexd owns the approved filter
 * and aggregate. The original Agg remains executable until any output escapes.
 */
#include "postgres.h"

#include "access/tableam.h"
#include "access/htup_details.h"
#include "catalog/namespace.h"
#include "catalog/pg_namespace_d.h"
#include "catalog/pg_operator.h"
#include "catalog/pg_proc.h"
#include "catalog/pg_type_d.h"
#include "commands/explain.h"
#include "commands/explain_format.h"
#include "executor/executor.h"
#include "miscadmin.h"
#include "nodes/extensible.h"
#include "nodes/makefuncs.h"
#include "nodes/nodeFuncs.h"
#include "optimizer/optimizer.h"
#include "parser/parsetree.h"
#include "utils/builtins.h"
#include "utils/lsyscache.h"
#include "utils/memutils.h"
#include "utils/numeric.h"
#include "utils/snapshot.h"
#include "utils/syscache.h"
#include "utils/timestamp.h"

#include "dugres/bridge.h"
#include "dugres/column_scan.h"
#include "dugres/planner.h"

#define DE_SOURCE_ROWS 32768
#define DE_SOURCE_VALUES 131072
#define DE_SOURCE_COLUMNS 64
#define DE_REQUEST_BYTES (4U * 1024U * 1024U)

typedef struct DugresGlobalColumn
{
    Dugres__Aggregate function;
    Oid result_type;
    bool average;
    bool isnull;
    int count_index;
    int64 count;
    Datum value;
} DugresGlobalColumn;

typedef struct DugresAggState
{
    CustomScanState css;
    MemoryContext batch_context;
    Dugres__QueryResponse *response;
    size_t next_row;
    bool prepared;
    bool fallback;
    bool explain_only;
    const char *path;
    uint64 input_rows;
    uint64 input_batches;
    DugresGlobalColumn *global_columns;
    bool global_ready;
    bool global_emitted;
    TableScanDesc column_scan;
} DugresAggState;

typedef struct SourceContext
{
    SeqScan *original;
    SeqScan *source;
    bool valid;
} SourceContext;

static Node *de_create(CustomScan *scan);
static void de_begin(CustomScanState *node, EState *estate, int eflags);
static TupleTableSlot *de_exec(CustomScanState *node);
static void de_end(CustomScanState *node);
static void de_rescan(CustomScanState *node);
static void de_explain(CustomScanState *node, List *ancestors, ExplainState *es);
static Dugres__QueryRequest *build_request(Agg *agg, SeqScan *source);

static const CustomScanMethods de_scan_methods = {
    .CustomName = "DugresAggregate",
    .CreateCustomScanState = de_create
};
static const CustomExecMethods de_exec_methods = {
    .CustomName = "DugresAggregate",
    .BeginCustomScan = de_begin,
    .ExecCustomScan = de_exec,
    .EndCustomScan = de_end,
    .ReScanCustomScan = de_rescan,
    .ExplainCustomScan = de_explain
};

void
dugres_planner_init(void)
{
    RegisterCustomScanMethods(&de_scan_methods);
}

static bool
integer_type(Oid type)
{
    return type == INT2OID || type == INT4OID || type == INT8OID;
}

static int64
integer_datum(Datum value, Oid type)
{
    if (type == INT2OID)
        return DatumGetInt16(value);
    if (type == INT4OID)
        return DatumGetInt32(value);
    return DatumGetInt64(value);
}

static Dugres__Expr *
column_expr(int column)
{
    Dugres__Expr *result = palloc(sizeof(*result));
    dugres__expr__init(result);
    result->kind = DUGRES__EXPR_KIND__COLUMN;
    result->column_index = column;
    result->result_type = DUGRES__TYPE__INT64;
    return result;
}

static Dugres__PlanNode *
plan_node(Dugres__PlanKind kind, Dugres__PlanNode *input)
{
    Dugres__PlanNode *result = palloc(sizeof(*result));
    dugres__plan_node__init(result);
    result->kind = kind;
    if (input)
    {
        result->n_inputs = 1;
        result->inputs = palloc(sizeof(*result->inputs));
        result->inputs[0] = input;
    }
    return result;
}

static int
source_column(SeqScan *source, AttrNumber attno)
{
    ListCell *cell;
    int index = 0;
    foreach(cell, source->scan.plan.targetlist)
    {
        TargetEntry *entry = lfirst_node(TargetEntry, cell);
        if (IsA(entry->expr, Var) && ((Var *) entry->expr)->varattno == attno)
            return index;
        index++;
    }
    return -1;
}

static bool
collect_vars(Node *node, SourceContext *context)
{
    if (node == NULL)
        return false;
    check_stack_depth();
    if (IsA(node, Var))
    {
        Var *var = (Var *) node;
        if (var->varno != context->original->scan.scanrelid ||
            var->varattno <= 0 || var->varlevelsup != 0 ||
            !integer_type(var->vartype))
        {
            context->valid = false;
            return false;
        }
        if (source_column(context->source, var->varattno) < 0)
            context->source->scan.plan.targetlist =
                lappend(context->source->scan.plan.targetlist,
                        makeTargetEntry((Expr *) copyObject(var),
                                        list_length(context->source->scan.plan.targetlist) + 1,
                                        NULL, false));
        return false;
    }
    return expression_tree_walker(node, collect_vars, context);
}

/* Physical scan targetlists can contain unused columns. Collect only the
 * attributes consumed by the Agg, its grouping keys, and its qualifications. */
static bool
collect_outer_vars(Node *node, SourceContext *context)
{
    if (!node)
        return false;
    check_stack_depth();
    if (IsA(node, Var))
    {
        Var *var = (Var *) node;
        TargetEntry *entry;
        if (var->varno != OUTER_VAR || var->varattno <= 0 ||
            var->varattno > list_length(context->original->scan.plan.targetlist))
        {
            context->valid = false;
            return false;
        }
        entry = list_nth_node(TargetEntry, context->original->scan.plan.targetlist,
                              var->varattno - 1);
        if (!IsA(entry->expr, Var))
        {
            context->valid = false;
            return false;
        }
        return collect_vars((Node *) entry->expr, context);
    }
    return expression_tree_walker(node, collect_outer_vars, context);
}

/* Map the setrefs OUTER_VAR of Agg/Sort back to a physical source attribute. */
static Dugres__Expr *
input_expr(Node *node, SeqScan *original, SeqScan *source, bool outer)
{
    if (IsA(node, Var))
    {
        Var *var = (Var *) node;
        int index;
        if (!integer_type(var->vartype) || var->varattno <= 0 || var->varlevelsup)
            return NULL;
        if (outer)
        {
            TargetEntry *entry;
            if (var->varno != OUTER_VAR ||
                var->varattno > list_length(original->scan.plan.targetlist))
                return NULL;
            entry = list_nth_node(TargetEntry, original->scan.plan.targetlist,
                                  var->varattno - 1);
            if (!IsA(entry->expr, Var))
                return NULL;
            var = (Var *) entry->expr;
        }
        else if (var->varno != original->scan.scanrelid)
            return NULL;
        index = source_column(source, var->varattno);
        return index < 0 ? NULL : column_expr(index);
    }
    if (IsA(node, Const))
    {
        Const *value = (Const *) node;
        Dugres__Expr *result;
        if (!integer_type(value->consttype) && value->consttype != BOOLOID)
            return NULL;
        result = palloc(sizeof(*result));
        dugres__expr__init(result);
        result->kind = DUGRES__EXPR_KIND__LITERAL;
        result->literal = palloc(sizeof(*result->literal));
        dugres__value__init(result->literal);
        result->result_type = value->consttype == BOOLOID ?
            DUGRES__TYPE__BOOL : DUGRES__TYPE__INT64;
        result->literal->type = result->result_type;
        result->literal->is_null = value->constisnull;
        if (!value->constisnull)
        {
            if (value->consttype == BOOLOID)
                result->literal->bool_value = DatumGetBool(value->constvalue);
            else
                result->literal->int64_value = integer_datum(value->constvalue,
                                                            value->consttype);
        }
        return result;
    }
    return NULL;
}

static const char *
comparison_name(Oid opno)
{
    Oid lefttype, righttype;
    Oid function = get_opcode(opno);
    HeapTuple operator_tuple;
    char *name;

    /* Spelling alone is not semantics: a user-defined '=' can call a builtin
     * less-than function. Only actual catalog operators enter this mapping. */
    operator_tuple = SearchSysCache1(OPEROID, ObjectIdGetDatum(opno));
    if (!HeapTupleIsValid(operator_tuple))
        return NULL;
    if (((Form_pg_operator) GETSTRUCT(operator_tuple))->oprnamespace != PG_CATALOG_NAMESPACE)
    {
        ReleaseSysCache(operator_tuple);
        return NULL;
    }
    ReleaseSysCache(operator_tuple);
    if (!OidIsValid(function) || get_func_namespace(function) != PG_CATALOG_NAMESPACE ||
        func_volatile(function) != PROVOLATILE_IMMUTABLE)
        return NULL;
    op_input_types(opno, &lefttype, &righttype);
    if (!integer_type(lefttype) || !integer_type(righttype))
        return NULL;
    name = get_opname(opno);
    if (strcmp(name, "=") == 0) return "eq";
    if (strcmp(name, "<>") == 0) return "ne";
    if (strcmp(name, "<") == 0) return "lt";
    if (strcmp(name, "<=") == 0) return "le";
    if (strcmp(name, ">") == 0) return "gt";
    if (strcmp(name, ">=") == 0) return "ge";
    return NULL;
}

static Dugres__Expr *
qual_expr(Node *node, SeqScan *original, SeqScan *source)
{
    Dugres__Expr *result;
    List *args = NIL;
    const char *function = NULL;
    ListCell *cell;
    int i = 0;

    check_stack_depth();
    result = input_expr(node, original, source, false);
    if (result)
        return result;
    if (IsA(node, OpExpr))
    {
        OpExpr *op = (OpExpr *) node;
        if (op->opresulttype != BOOLOID || list_length(op->args) != 2)
            return NULL;
        function = comparison_name(op->opno);
        args = op->args;
    }
    else if (IsA(node, BoolExpr))
    {
        BoolExpr *expr = (BoolExpr *) node;
        function = expr->boolop == AND_EXPR ? "and" :
                   expr->boolop == OR_EXPR ? "or" : "not";
        args = expr->args;
    }
    else if (IsA(node, NullTest))
    {
        NullTest *test = (NullTest *) node;
        if (test->argisrow)
            return NULL;
        function = test->nulltesttype == IS_NULL ? "is_null" : "is_not_null";
        args = list_make1(test->arg);
    }
    if (!function)
        return NULL;
    /* SQL AND/OR are n-ary; the IR boolean calls are binary. */
    if ((strcmp(function, "and") == 0 || strcmp(function, "or") == 0) &&
        list_length(args) != 2)
    {
        Dugres__Expr *combined = NULL;
        foreach(cell, args)
        {
            Dugres__Expr *argument = qual_expr(lfirst(cell), original, source);
            Dugres__Expr *next;
            if (!argument)
                return NULL;
            if (!combined)
            {
                combined = argument;
                continue;
            }
            next = palloc(sizeof(*next));
            dugres__expr__init(next);
            next->kind = DUGRES__EXPR_KIND__CALL;
            next->function = (char *) function;
            next->result_type = DUGRES__TYPE__BOOL;
            next->n_args = 2;
            next->args = palloc(sizeof(*next->args) * 2);
            next->args[0] = combined;
            next->args[1] = argument;
            combined = next;
        }
        return combined;
    }
    result = palloc(sizeof(*result));
    dugres__expr__init(result);
    result->kind = DUGRES__EXPR_KIND__CALL;
    result->function = (char *) function;
    result->result_type = DUGRES__TYPE__BOOL;
    result->n_args = list_length(args);
    result->args = palloc0(sizeof(*result->args) * result->n_args);
    foreach(cell, args)
    {
        result->args[i] = qual_expr(lfirst(cell), original, source);
        if (!result->args[i++])
            return NULL;
    }
    return result;
}

static SeqScan *
agg_scan(Agg *agg)
{
    Plan *input = outerPlan(agg);
    if (input && IsA(input, Sort))
        input = outerPlan(input);
    return input && IsA(input, SeqScan) ? (SeqScan *) input : NULL;
}

static Dugres__AggregateCall *
aggregate_call(Aggref *ref, SeqScan *original, SeqScan *source, bool partial)
{
    Dugres__AggregateCall *result;
    char *name;
    Oid inputtype = InvalidOid;
    TargetEntry *argument = NULL;

    if (get_func_namespace(ref->aggfnoid) != PG_CATALOG_NAMESPACE ||
        ref->aggdirectargs || ref->aggorder || ref->aggdistinct || ref->aggfilter ||
        ref->aggvariadic || ref->agglevelsup || ref->aggkind != 'n' ||
        ref->aggsplit != AGGSPLIT_SIMPLE)
        return NULL;
    if (!ref->aggstar)
    {
        if (list_length(ref->args) != 1)
            return NULL;
        argument = linitial_node(TargetEntry, ref->args);
        inputtype = exprType((Node *) argument->expr);
        if (!integer_type(inputtype))
            return NULL;
    }
    name = get_func_name(ref->aggfnoid);
    result = palloc(sizeof(*result));
    dugres__aggregate_call__init(result);
    result->result_type = DUGRES__TYPE__INT64;
    if (strcmp(name, "count") == 0 && ref->aggtype == INT8OID)
    {
        result->function = DUGRES__AGGREGATE__COUNT;
        result->count_star = ref->aggstar;
    }
    else if (strcmp(name, "sum") == 0 &&
             (inputtype == INT2OID || inputtype == INT4OID) && ref->aggtype == INT8OID)
    {
        result->function = DUGRES__AGGREGATE__SUM;
        if (partial)
            result->result_type = DUGRES__TYPE__DECIMAL;
    }
    else if (strcmp(name, "sum") == 0 && inputtype == INT8OID && ref->aggtype == NUMERICOID)
    {
        result->function = DUGRES__AGGREGATE__SUM;
        result->result_type = DUGRES__TYPE__DECIMAL;
        result->result_scale = 0;
    }
    else if (partial && strcmp(name, "avg") == 0 && ref->aggtype == NUMERICOID)
    {
        /* The engine returns an exact partial numerator. A hidden non-NULL
         * count accompanies it; PostgreSQL performs its normal final division. */
        result->function = DUGRES__AGGREGATE__SUM;
        result->result_type = DUGRES__TYPE__DECIMAL;
        result->result_scale = 0;
    }
    else if (strcmp(name, "min") == 0 && ref->aggtype == inputtype)
        result->function = DUGRES__AGGREGATE__MIN;
    else if (strcmp(name, "max") == 0 && ref->aggtype == inputtype)
        result->function = DUGRES__AGGREGATE__MAX;
    else
        return NULL;
    if (argument)
    {
        result->argument = input_expr((Node *) argument->expr, original, source, true);
        if (!result->argument)
            return NULL;
    }
    return result;
}

static Dugres__QueryRequest *
build_request(Agg *agg, SeqScan *source)
{
    SeqScan *original = agg_scan(agg);
    Dugres__QueryRequest *request;
    Dugres__PlanNode *scan, *aggregate, *project, *top;
    ListCell *cell;
    int output_columns = list_length(agg->plan.targetlist);
    int averages = 0;
    int i;

    if (!original || agg->aggsplit != AGGSPLIT_SIMPLE || agg->groupingSets ||
        agg->chain || agg->plan.qual || agg->plan.initPlan ||
        original->scan.plan.initPlan || original->scan.plan.parallel_aware ||
        original->scan.plan.extParam || original->scan.plan.allParam ||
        (agg->aggstrategy != AGG_PLAIN && agg->aggstrategy != AGG_HASHED &&
         agg->aggstrategy != AGG_SORTED))
        return NULL;
    scan = plan_node(DUGRES__PLAN_KIND__SCAN, NULL);
    scan->source_id = 1;
    top = scan;
    if (original->scan.plan.qual)
    {
        Dugres__Expr *predicate = qual_expr((Node *) makeBoolExpr(AND_EXPR,
                        original->scan.plan.qual, -1), original, source);
        if (!predicate)
            return NULL;
        top = plan_node(DUGRES__PLAN_KIND__FILTER, top);
        top->predicate = predicate;
    }
    aggregate = plan_node(DUGRES__PLAN_KIND__AGGREGATE, top);
    aggregate->n_group_keys = agg->numCols;
    aggregate->group_keys = palloc0(sizeof(*aggregate->group_keys) * agg->numCols);
    for (i = 0; i < agg->numCols; i++)
    {
        int index = agg->grpColIdx[i] - 1;
        TargetEntry *entry;
        if (index < 0 || index >= list_length(original->scan.plan.targetlist) ||
            !comparison_name(agg->grpOperators[i]))
            return NULL;
        entry = list_nth_node(TargetEntry, original->scan.plan.targetlist, index);
        aggregate->group_keys[i] = input_expr((Node *) entry->expr, original, source, false);
        if (!aggregate->group_keys[i])
            return NULL;
    }
    aggregate->aggregates = palloc0(sizeof(*aggregate->aggregates) * output_columns * 2);
    project = plan_node(DUGRES__PLAN_KIND__PROJECT, aggregate);
    project->n_projections = list_length(agg->plan.targetlist);
    project->projections = palloc0(sizeof(*project->projections) * output_columns * 2);
    i = 0;
    foreach(cell, agg->plan.targetlist)
    {
        TargetEntry *entry = lfirst_node(TargetEntry, cell);
        if (IsA(entry->expr, Aggref))
        {
            Dugres__AggregateCall *call = aggregate_call((Aggref *) entry->expr,
                                                        original, source, agg->numCols == 0);
            if (!call)
                return NULL;
            project->projections[i] = column_expr(agg->numCols + aggregate->n_aggregates);
            project->projections[i]->result_type = call->result_type;
            aggregate->aggregates[aggregate->n_aggregates++] = call;
            if (agg->numCols == 0 &&
                strcmp(get_func_name(((Aggref *) entry->expr)->aggfnoid), "avg") == 0)
            {
                Dugres__AggregateCall *count = palloc(sizeof(*count));

                dugres__aggregate_call__init(count);
                count->function = DUGRES__AGGREGATE__COUNT;
                count->argument = call->argument;
                count->result_type = DUGRES__TYPE__INT64;
                project->projections[output_columns + averages++] =
                    column_expr(aggregate->n_aggregates);
                aggregate->aggregates[aggregate->n_aggregates++] = count;
            }
        }
        else if (IsA(entry->expr, Var))
        {
            Var *var = (Var *) entry->expr;
            int group;
            if (var->varno != OUTER_VAR)
                return NULL;
            for (group = 0; group < agg->numCols; group++)
                if (var->varattno == agg->grpColIdx[group])
                    break;
            if (group == agg->numCols)
                return NULL;
            project->projections[i] = column_expr(group);
        }
        else
            return NULL;
        i++;
    }
    project->n_projections += averages;
    top = aggregate;
    /* Sorted Agg promises the ordering of its input Sort to its parent. */
    if (agg->aggstrategy == AGG_SORTED)
    {
        Sort *sort;
        if (!IsA(outerPlan(agg), Sort))
            return NULL;
        sort = (Sort *) outerPlan(agg);
        top = plan_node(DUGRES__PLAN_KIND__SORT, top);
        top->n_order_by = sort->numCols;
        top->order_by = palloc0(sizeof(*top->order_by) * sort->numCols);
        for (i = 0; i < sort->numCols; i++)
        {
            Dugres__SortKey *key;
            const char *op = comparison_name(sort->sortOperators[i]);
            int group;
            if (!op || (strcmp(op, "lt") && strcmp(op, "gt")))
                return NULL;
            for (group = 0; group < agg->numCols; group++)
                if (sort->sortColIdx[i] == agg->grpColIdx[group])
                    break;
            if (group == agg->numCols)
                return NULL;
            key = palloc(sizeof(*key));
            dugres__sort_key__init(key);
            key->expression = column_expr(group);
            key->descending = strcmp(op, "gt") == 0;
            key->nulls_first = sort->nullsFirst[i];
            top->order_by[i] = key;
        }
    }
    project->inputs[0] = top;
    request = palloc(sizeof(*request));
    dugres__query_request__init(request);
    request->version = 2;
    request->plan = project;
    return request;
}

/* EXPLAIN resolves INDEX_VAR through custom_scan_tlist. Restore the original
 * relation Vars there: OUTER_VAR belongs to the retained fallback Agg, not
 * to the CustomScan (which has no generic outerPlan). */
static Node *
output_metadata(Node *node, SeqScan *original)
{
    if (!node)
        return NULL;
    if (IsA(node, Var) && ((Var *) node)->varno == OUTER_VAR)
    {
        Var *var = (Var *) node;
        TargetEntry *entry = list_nth_node(TargetEntry,
                            original->scan.plan.targetlist, var->varattno - 1);
        return (Node *) copyObject(entry->expr);
    }
    return expression_tree_mutator(node, output_metadata, original);
}

/* The replacement boundary is a unary Sort/Limit/Agg/SeqScan tree. Subplans,
 * joins and other multi-child plan types are not replaced. Keep existing IDs
 * and allocate both added nodes above this tree's maximum. */
static int
maximum_plan_id(Plan *plan)
{
    int result;

    if (plan == NULL)
        return 0;
    check_stack_depth();
    result = plan->plan_node_id;
    result = Max(result, maximum_plan_id(outerPlan(plan)));
    result = Max(result, maximum_plan_id(innerPlan(plan)));
    return result;
}

static Plan *
replace_aggregate(Plan *plan, PlannedStmt *stmt, int *last_plan_id)
{
    Agg *agg;
    SeqScan *original, *source;
    SourceContext context;
    CustomScan *custom;
    ListCell *cell;
    RangeTblEntry *rte;
    int index = 0;

    if (!plan)
        return NULL;
    /* These unary nodes neither change the Agg's input nor its SQL meaning. */
    if (IsA(plan, Sort) || IsA(plan, Limit))
    {
        outerPlan(plan) = replace_aggregate(outerPlan(plan), stmt, last_plan_id);
        return plan;
    }
    if (!IsA(plan, Agg))
        return plan;
    agg = (Agg *) plan;
    original = agg_scan(agg);
    if (!original || plan->extParam || plan->allParam || plan->parallel_aware)
        return plan;
    rte = rt_fetch(original->scan.scanrelid, stmt->rtable);
    if (rte->rtekind != RTE_RELATION || rte->securityQuals ||
        contain_volatile_functions((Node *) original->scan.plan.qual))
        return plan;
    source = copyObject(original);
    /* Native filtering bounds the rows we serialize, rather than collecting
     * the whole relation before evaluating an approved predicate in Velox.
     * The translated immutable predicate remains an engine-side recheck. */
    source->scan.plan.targetlist = NIL;
    context.original = original;
    context.source = source;
    context.valid = true;
    collect_outer_vars((Node *) agg->plan.targetlist, &context);
    for (int group = 0; group < agg->numCols; group++)
    {
        int attr = agg->grpColIdx[group];
        TargetEntry *entry;
        if (attr <= 0 || attr > list_length(original->scan.plan.targetlist))
            return plan;
        entry = list_nth_node(TargetEntry, original->scan.plan.targetlist, attr - 1);
        if (!IsA(entry->expr, Var))
            return plan;
        collect_vars((Node *) entry->expr, &context);
    }
    collect_vars((Node *) original->scan.plan.qual, &context);
    if (!context.valid || list_length(source->scan.plan.targetlist) > DE_SOURCE_COLUMNS)
        return plan;
    if (!source->scan.plan.targetlist)
        source->scan.plan.targetlist = list_make1(makeTargetEntry(
            (Expr *) makeConst(INT8OID, -1, InvalidOid, sizeof(int64), Int64GetDatum(1),
                              false, FLOAT8PASSBYVAL), 1, NULL, false));
    if (!build_request(agg, source))
        return plan;
    if (*last_plan_id > INT_MAX - 2)
        return plan;
    source->scan.plan.plan_node_id = ++*last_plan_id;
    custom = makeNode(CustomScan);
    custom->methods = &de_scan_methods;
    custom->scan.plan.startup_cost = plan->startup_cost;
    custom->scan.plan.total_cost = plan->total_cost;
    custom->scan.plan.plan_rows = plan->plan_rows;
    custom->scan.plan.plan_width = plan->plan_width;
    custom->scan.plan.plan_node_id = ++*last_plan_id;
    custom->scan.plan.parallel_safe = false;
    custom->custom_plans = list_make2(plan, source);
    custom->custom_scan_tlist = (List *) output_metadata((Node *) plan->targetlist, original);
    custom->custom_relids = bms_make_singleton(original->scan.scanrelid);
    foreach(cell, plan->targetlist)
    {
        TargetEntry *old = lfirst_node(TargetEntry, cell);
        TargetEntry *entry = copyObject(old);
        entry->expr = (Expr *) makeVar(INDEX_VAR, ++index, exprType((Node *) old->expr),
                                      exprTypmod((Node *) old->expr),
                                      exprCollation((Node *) old->expr), 0);
        custom->scan.plan.targetlist = lappend(custom->scan.plan.targetlist, entry);
    }
    return &custom->scan.plan;
}

void
dugres_plan_statement(PlannedStmt *stmt, Query *query)
{
    int last_plan_id;

    if (!dugres_bridge_enabled() || stmt->commandType != CMD_SELECT ||
        query->hasRowSecurity || query->hasModifyingCTE || query->hasForUpdate ||
        stmt->rowMarks || stmt->subplans || stmt->parallelModeNeeded)
        return;
    last_plan_id = maximum_plan_id(stmt->planTree);
    stmt->planTree = replace_aggregate(stmt->planTree, stmt, &last_plan_id);
}

static Node *
de_create(CustomScan *scan)
{
    DugresAggState *state = palloc0(sizeof(*state));
    NodeSetTag(&state->css, T_CustomScanState);
    state->css.methods = &de_exec_methods;
    state->path = "eligible; PostgreSQL TableAM input, engine filter and aggregate";
    return (Node *) state;
}

static void
de_begin(CustomScanState *node, EState *estate, int eflags)
{
    DugresAggState *state = (DugresAggState *) node;
    CustomScan *scan = (CustomScan *) node->ss.ps.plan;
    ListCell *cell;
    state->batch_context = AllocSetContextCreate(estate->es_query_cxt,
                         "DUGRES aggregate batch", ALLOCSET_DEFAULT_SIZES);
    state->explain_only = (eflags & EXEC_FLAG_EXPLAIN_ONLY) != 0;
    foreach(cell, scan->custom_plans)
        node->custom_ps = lappend(node->custom_ps,
                                 ExecInitNode(lfirst(cell), estate, eflags));
}

static void
collect_scan_attributes(Node *node, Index relation, Bitmapset **attributes, bool *valid)
{
    List *variables;
    ListCell *cell;

    variables = pull_var_clause(node, PVC_RECURSE_AGGREGATES | PVC_RECURSE_WINDOWFUNCS | PVC_RECURSE_PLACEHOLDERS);
    foreach(cell, variables)
    {
        Var *var = lfirst_node(Var, cell);

        if (var->varno != relation || var->varlevelsup != 0 || var->varattno <= 0)
            *valid = false;
        else
            *attributes = bms_add_member(*attributes, var->varattno - 1);
    }
    list_free(variables);
}

static void
collect_zone_conjunct(Node *node, Index relation, DeZoneClause *clauses, int *count)
{
    Var *variable = NULL;
    Const *constant = NULL;
    DeZoneClause clause;
    bool reverse = false;

    check_stack_depth();
    if (node == NULL || *count >= 64)
        return;
    if (IsA(node, BoolExpr) && ((BoolExpr *) node)->boolop == AND_EXPR)
    {
        ListCell *cell;

        foreach(cell, ((BoolExpr *) node)->args)
            collect_zone_conjunct(lfirst(cell), relation, clauses, count);
        return;
    }
    memset(&clause, 0, sizeof(clause));
    if (IsA(node, OpExpr))
    {
        OpExpr *expression = (OpExpr *) node;
        Node *left;
        Node *right;
        const char *operation;

        if (expression->opresulttype != BOOLOID || list_length(expression->args) != 2)
            return;
        operation = comparison_name(expression->opno);
        if (operation == NULL)
            return;
        left = linitial(expression->args);
        right = lsecond(expression->args);
        if (IsA(left, Var) && IsA(right, Const))
        {
            variable = (Var *) left;
            constant = (Const *) right;
        }
        else if (IsA(left, Const) && IsA(right, Var))
        {
            variable = (Var *) right;
            constant = (Const *) left;
            reverse = true;
        }
        else
            return;
        if (!integer_type(constant->consttype))
            return;
        clause.constant_is_null = constant->constisnull;
        if (!constant->constisnull)
            clause.constant = integer_datum(constant->constvalue, constant->consttype);
        if (strcmp(operation, "eq") == 0)
            clause.operation = DE_ZONE_EQUAL;
        else if (strcmp(operation, "ne") == 0)
            clause.operation = DE_ZONE_NOT_EQUAL;
        else if (strcmp(operation, "lt") == 0)
            clause.operation = reverse ? DE_ZONE_GREATER : DE_ZONE_LESS;
        else if (strcmp(operation, "le") == 0)
            clause.operation = reverse ? DE_ZONE_GREATER_EQUAL : DE_ZONE_LESS_EQUAL;
        else if (strcmp(operation, "gt") == 0)
            clause.operation = reverse ? DE_ZONE_LESS : DE_ZONE_GREATER;
        else if (strcmp(operation, "ge") == 0)
            clause.operation = reverse ? DE_ZONE_LESS_EQUAL : DE_ZONE_GREATER_EQUAL;
        else
            return;
    }
    else if (IsA(node, NullTest))
    {
        NullTest *test = (NullTest *) node;

        if (test->argisrow || !IsA(test->arg, Var))
            return;
        variable = (Var *) test->arg;
        clause.operation = test->nulltesttype == IS_NULL ? DE_ZONE_IS_NULL : DE_ZONE_IS_NOT_NULL;
    }
    else
        return; /* Never hoist an individual arm out of OR or NOT. */
    if (variable->varno != relation || variable->varlevelsup != 0 ||
        variable->varattno <= 0 || !integer_type(variable->vartype))
        return;
    clause.attribute = variable->varattno;
    clause.type = variable->vartype;
    clauses[(*count)++] = clause;
}

static void
configure_column_source(DugresAggState *state, SeqScan *source, PlanState *input)
{
    SeqScanState *scan;
    Bitmapset *attributes = NULL;
    DeZoneClause clauses[64];
    int count = 0;
    bool valid = true;
    ListCell *cell;
    MemoryContext caller;

    if (!IsA(input, SeqScanState) || input->state->es_epq_active != NULL ||
        source->scan.plan.parallel_aware)
        return;
    scan = (SeqScanState *) input;
    if (!de_tableam_is_column(scan->ss.ss_currentRelation))
        return;
    caller = MemoryContextSwitchTo(input->state->es_query_cxt);
    collect_scan_attributes((Node *) source->scan.plan.targetlist, source->scan.scanrelid, &attributes, &valid);
    collect_scan_attributes((Node *) source->scan.plan.qual, source->scan.scanrelid, &attributes, &valid);
    foreach(cell, source->scan.plan.qual)
        collect_zone_conjunct(lfirst(cell), source->scan.scanrelid, clauses, &count);
    if (valid)
    {
        if (scan->ss.ss_currentScanDesc == NULL)
            scan->ss.ss_currentScanDesc = table_beginscan(scan->ss.ss_currentRelation,
                                            input->state->es_snapshot, 0, NULL);
        if (de_column_scan_configure(scan->ss.ss_currentScanDesc, attributes, clauses, count))
            state->column_scan = scan->ss.ss_currentScanDesc;
    }
    bms_free(attributes);
    MemoryContextSwitchTo(caller);
}

static void
partial_error(const char *message)
{
    ereport(ERROR, (errcode(ERRCODE_PROTOCOL_VIOLATION), errmsg("DUGRES %s", message)));
}

static int64
partial_count(Dugres__Value *value)
{
    if (value == NULL || value->type != DUGRES__TYPE__INT64 ||
        value->is_null || value->int64_value < 0)
        partial_error("returned an invalid partial count");
    return value->int64_value;
}

static Datum
partial_sum(Dugres__Value *value)
{
    const char *text;
    const char *cursor;
    int digits = 0;

    if (value == NULL || value->type != DUGRES__TYPE__DECIMAL ||
        value->is_null || value->decimal_scale != 0)
        partial_error("returned an invalid partial numerator");
    text = value->string_value && value->string_value[0] ?
           value->string_value : psprintf(INT64_FORMAT, value->decimal_unscaled);
    cursor = text + (text[0] == '-' ? 1 : 0);
    if (*cursor == '\0' || (*cursor == '0' && (cursor[1] != '\0' || text[0] == '-')))
        partial_error("returned a noncanonical partial numerator");
    for (; *cursor; ++cursor)
    {
        if (*cursor < '0' || *cursor > '9' || ++digits > 38)
            partial_error("returned a noninteger partial numerator");
    }
    return DirectFunctionCall3(numeric_in, CStringGetDatum(text),
                               ObjectIdGetDatum(InvalidOid), Int32GetDatum(-1));
}

/* Retain one owned arbitrary-precision numerator, freeing the preceding value
 * after each batch. Neither input nor a numeric_add optimization may leave the
 * accumulator pointing into the context that is reset between exchanges. */
static void
combine_numerator(DugresAggState *state, DugresGlobalColumn *column, Datum incoming)
{
    MemoryContext old = MemoryContextSwitchTo(state->batch_context);
    Datum combined = column->isnull ? incoming :
                     DirectFunctionCall2(numeric_add, column->value, incoming);
    Datum owned = NumericGetDatum(DatumGetNumericCopy(combined));

    if (combined != incoming && (column->isnull || combined != column->value))
        pfree(DatumGetPointer(combined));
    if (!column->isnull)
        pfree(DatumGetPointer(column->value));
    column->value = owned;
    column->isnull = false;
    MemoryContextSwitchTo(old);
}

static void
combine_global(DugresAggState *state, Dugres__QueryResponse *response,
               int columns, int averages)
{
    Dugres__Row *row;
    int i;

    if (response->batch == NULL || response->batch->n_rows != 1 ||
        response->batch->n_schema != columns + averages)
        partial_error("returned an invalid global partial batch");
    row = response->batch->rows[0];
    if (row == NULL || row->n_values != columns + averages)
        partial_error("returned an invalid global partial row");
    for (i = 0; i < columns; ++i)
    {
        DugresGlobalColumn *column = &state->global_columns[i];
        Dugres__Value *value = row->values[i];

        if (value == NULL)
            partial_error("returned a missing partial value");
        if (column->average)
        {
            int64 count = partial_count(row->values[column->count_index]);

            if ((count == 0) != (bool) value->is_null)
                partial_error("returned inconsistent AVG numerator and count");
            if (column->count > PG_INT64_MAX - count)
                ereport(ERROR, (errcode(ERRCODE_NUMERIC_VALUE_OUT_OF_RANGE), errmsg("bigint out of range")));
            column->count += count;
        }
        if (column->function == DUGRES__AGGREGATE__COUNT)
        {
            int64 count = partial_count(value);
            int64 previous = column->isnull ? 0 : DatumGetInt64(column->value);

            if (previous > PG_INT64_MAX - count)
                ereport(ERROR, (errcode(ERRCODE_NUMERIC_VALUE_OUT_OF_RANGE), errmsg("bigint out of range")));
            column->value = Int64GetDatum(previous + count);
            column->isnull = false;
        }
        else if (column->function == DUGRES__AGGREGATE__SUM)
        {
            if (value->type != DUGRES__TYPE__DECIMAL || value->decimal_scale != 0)
                partial_error("returned an invalid partial sum type");
            if (!value->is_null)
                combine_numerator(state, column, partial_sum(value));
        }
        else
        {
            int64 incoming;

            if (value->type != DUGRES__TYPE__INT64)
                partial_error("returned an invalid partial extremum type");
            if (value->is_null)
                continue;
            incoming = value->int64_value;
            if ((column->result_type == INT2OID && (incoming < PG_INT16_MIN || incoming > PG_INT16_MAX)) ||
                (column->result_type == INT4OID && (incoming < PG_INT32_MIN || incoming > PG_INT32_MAX)))
                partial_error("returned an out-of-range partial extremum");
            if (column->isnull ||
                (column->function == DUGRES__AGGREGATE__MIN && incoming < DatumGetInt64(column->value)) ||
                (column->function == DUGRES__AGGREGATE__MAX && incoming > DatumGetInt64(column->value)))
                column->value = Int64GetDatum(incoming);
            column->isnull = false;
        }
    }
}

static void
finish_global(DugresAggState *state, int columns)
{
    int i;

    for (i = 0; i < columns; ++i)
    {
        DugresGlobalColumn *column = &state->global_columns[i];

        if (column->isnull)
            continue;
        if (column->average)
        {
            Datum count = DirectFunctionCall1(int8_numeric, Int64GetDatum(column->count));
            Datum divided = DirectFunctionCall2(numeric_div, column->value, count);
            Datum owned = NumericGetDatum(DatumGetNumericCopy(divided));

            if (divided != column->value && divided != count)
                pfree(DatumGetPointer(divided));
            pfree(DatumGetPointer(column->value));
            pfree(DatumGetPointer(count));
            column->value = owned;
        }
        else if (column->function == DUGRES__AGGREGATE__SUM && column->result_type == INT8OID)
        {
            Datum value = DirectFunctionCall1(numeric_int8, column->value);

            pfree(DatumGetPointer(column->value));
            column->value = value;
        }
        else if (column->result_type == INT2OID)
            column->value = Int16GetDatum((int16) DatumGetInt64(column->value));
        else if (column->result_type == INT4OID)
            column->value = Int32GetDatum((int32) DatumGetInt64(column->value));
    }
    state->global_ready = true;
    state->path = "engine: PostgreSQL TableAM scan, streaming vexd partial aggregates";
}

/* Global aggregates have fixed-size state per output column. Bound each
 * exchange, reset all protobuf data after combining it, and scan the source
 * once regardless of its total row count. Output remains withheld until EOF. */
static bool
prepare_global(DugresAggState *state, Agg *aggregate, SeqScan *source,
               PlanState *input, Dugres__QueryRequest *request)
{
    CustomScanState *node = &state->css;
    TupleDesc descriptor = node->ss.ss_ScanTupleSlot->tts_tupleDescriptor;
    int outputs = descriptor->natts;
    int columns = list_length(source->scan.plan.targetlist);
    int maximum = Min(DE_SOURCE_ROWS, DE_SOURCE_VALUES / columns);
    int averages = 0;
    ListCell *cell;
    int i = 0;
    MemoryContext partial = AllocSetContextCreate(state->batch_context,
                              "DUGRES streaming partial", ALLOCSET_DEFAULT_SIZES);
    Dugres__SourceBatch *batch = palloc(sizeof(*batch));
    Dugres__RowBatch *rows = palloc(sizeof(*rows));
    TimestampTz started = GetCurrentTimestamp();
    bool eof = false;

    state->global_columns = palloc0(sizeof(*state->global_columns) * outputs);
    foreach(cell, aggregate->plan.targetlist)
    {
        TargetEntry *entry = lfirst_node(TargetEntry, cell);
        Aggref *reference = castNode(Aggref, entry->expr);
        char *name = get_func_name(reference->aggfnoid);
        DugresGlobalColumn *column = &state->global_columns[i];

        column->result_type = TupleDescAttr(descriptor, i)->atttypid;
        column->isnull = true;
        column->average = strcmp(name, "avg") == 0;
        column->count_index = column->average ? outputs + averages++ : -1;
        column->function = strcmp(name, "count") == 0 ? DUGRES__AGGREGATE__COUNT :
                           strcmp(name, "min") == 0 ? DUGRES__AGGREGATE__MIN :
                           strcmp(name, "max") == 0 ? DUGRES__AGGREGATE__MAX : DUGRES__AGGREGATE__SUM;
        pfree(name);
        ++i;
    }
    dugres__source_batch__init(batch);
    dugres__row_batch__init(rows);
    batch->source_id = 1;
    batch->batch = rows;
    rows->n_schema = columns;
    rows->schema = palloc0(sizeof(*rows->schema) * columns);
    for (i = 0; i < columns; ++i)
    {
        Dugres__Field *field = palloc(sizeof(*field));

        dugres__field__init(field);
        field->name = psprintf("column%d", i + 1);
        field->type = DUGRES__TYPE__INT64;
        field->nullable = true;
        rows->schema[i] = field;
    }
    request->n_sources = 1;
    request->sources = palloc(sizeof(*request->sources));
    request->sources[0] = batch;
    if (node->ss.ps.state->es_snapshot != NULL)
    {
        request->snapshot = palloc(sizeof(*request->snapshot));
        dugres__snapshot__init(request->snapshot);
        request->snapshot->xmin = node->ss.ps.state->es_snapshot->xmin;
        request->snapshot->xmax = node->ss.ps.state->es_snapshot->xmax;
    }
    while (!eof)
    {
        Dugres__QueryResponse *response;

        MemoryContextSwitchTo(partial);
        rows->n_rows = 0;
        rows->rows = palloc(sizeof(*rows->rows) * maximum);
        while (rows->n_rows < maximum)
        {
            TupleTableSlot *slot;
            Dugres__Row *row;

            CHECK_FOR_INTERRUPTS();
            if ((rows->n_rows & 255U) == 0 &&
                TimestampDifferenceMilliseconds(started, GetCurrentTimestamp()) >= dugres_bridge_timeout_ms())
                ereport(ERROR, (errcode(ERRCODE_QUERY_CANCELED), errmsg("DUGRES request timed out")));
            MemoryContextSwitchTo(node->ss.ps.state->es_query_cxt);
            slot = ExecProcNode(input);
            MemoryContextSwitchTo(partial);
            if (TupIsNull(slot))
            {
                eof = true;
                break;
            }
            row = palloc(sizeof(*row));
            dugres__row__init(row);
            row->n_values = columns;
            row->values = palloc0(sizeof(*row->values) * columns);
            for (i = 0; i < columns; ++i)
            {
                Dugres__Value *value = palloc(sizeof(*value));
                bool isnull;
                Datum datum = slot_getattr(slot, i + 1, &isnull);
                Oid type = TupleDescAttr(slot->tts_tupleDescriptor, i)->atttypid;

                dugres__value__init(value);
                value->type = DUGRES__TYPE__INT64;
                value->is_null = isnull;
                if (!isnull)
                    value->int64_value = integer_datum(datum, type);
                row->values[i] = value;
            }
            rows->rows[rows->n_rows++] = row;
        }
        if (rows->n_rows == 0 && state->input_batches > 0)
            break;
        if (dugres__query_request__get_packed_size(request) > DE_REQUEST_BYTES)
        {
            MemoryContextSwitchTo(state->batch_context);
            MemoryContextDelete(partial);
            state->fallback = true;
            state->path = "PostgreSQL fallback: serialized partial batch limit";
            return false;
        }
        response = dugres_exchange_request_until(request, started);
        combine_global(state, response, outputs, averages);
        state->input_rows += rows->n_rows;
        ++state->input_batches;
        MemoryContextSwitchTo(state->batch_context);
        MemoryContextReset(partial);
    }
    MemoryContextSwitchTo(state->batch_context);
    MemoryContextDelete(partial);
    finish_global(state, outputs);
    return true;
}

static void
prepare_batch(DugresAggState *state)
{
    CustomScanState *node = &state->css;
    CustomScan *scan = (CustomScan *) node->ss.ps.plan;
    SeqScan *source = lsecond_node(SeqScan, scan->custom_plans);
    PlanState *input = lsecond(node->custom_ps);
    Dugres__QueryRequest *request;
    Dugres__SourceBatch *batch;
    Dugres__RowBatch *rows;
    MemoryContext old;
    int columns = list_length(source->scan.plan.targetlist);
    size_t capacity = 256;
    int i = 0;

    state->prepared = true;
    if (!dugres_bridge_enabled())
    {
        state->fallback = true;
        state->path = "PostgreSQL fallback: offload disabled at execution";
        return;
    }
    old = MemoryContextSwitchTo(state->batch_context);
    request = build_request(linitial_node(Agg, scan->custom_plans), source);
    if (request == NULL)
    {
        MemoryContextSwitchTo(old);
        MemoryContextReset(state->batch_context);
        state->fallback = true;
        state->path = "PostgreSQL fallback: offload plan no longer eligible";
        return;
    }
    configure_column_source(state, source, input);
    if (linitial_node(Agg, scan->custom_plans)->numCols == 0)
    {
        (void) prepare_global(state, linitial_node(Agg, scan->custom_plans), source, input, request);
        MemoryContextSwitchTo(old);
        if (state->fallback)
            MemoryContextReset(state->batch_context);
        return;
    }
    batch = palloc(sizeof(*batch));
    dugres__source_batch__init(batch);
    batch->source_id = 1;
    rows = palloc(sizeof(*rows));
    dugres__row_batch__init(rows);
    batch->batch = rows;
    rows->n_schema = columns;
    rows->schema = palloc0(sizeof(*rows->schema) * columns);
    for (i = 0; i < columns; i++)
    {
        Dugres__Field *field = palloc(sizeof(*field));
        dugres__field__init(field);
        field->name = psprintf("column%d", i + 1);
        field->type = DUGRES__TYPE__INT64;
        field->nullable = true;
        rows->schema[i] = field;
    }
    rows->rows = palloc(sizeof(*rows->rows) * capacity);
    for (;;)
    {
        TupleTableSlot *slot;
        Dugres__Row *row;
        CHECK_FOR_INTERRUPTS();
        /* TableAM may lazily allocate a scan descriptor on its first call.
         * It must outlive the bounded protobuf batch, including fallback. */
        MemoryContextSwitchTo(node->ss.ps.state->es_query_cxt);
        slot = ExecProcNode(input);
        MemoryContextSwitchTo(state->batch_context);
        if (TupIsNull(slot))
            break;
        if (rows->n_rows >= DE_SOURCE_ROWS ||
            (rows->n_rows + 1) * columns > DE_SOURCE_VALUES)
        {
            state->fallback = true;
            state->path = "PostgreSQL fallback: source batch limit";
            break;
        }
        if (rows->n_rows == capacity)
        {
            capacity *= 2;
            rows->rows = repalloc(rows->rows, sizeof(*rows->rows) * capacity);
        }
        row = palloc(sizeof(*row));
        dugres__row__init(row);
        row->n_values = columns;
        row->values = palloc0(sizeof(*row->values) * columns);
        for (i = 0; i < columns; i++)
        {
            Dugres__Value *value = palloc(sizeof(*value));
            bool isnull;
            Datum datum = slot_getattr(slot, i + 1, &isnull);
            Oid type = TupleDescAttr(slot->tts_tupleDescriptor, i)->atttypid;
            dugres__value__init(value);
            value->type = DUGRES__TYPE__INT64;
            value->is_null = isnull;
            if (!isnull)
                value->int64_value = integer_datum(datum, type);
            row->values[i] = value;
        }
        rows->rows[rows->n_rows++] = row;
    }
    state->input_rows = rows->n_rows;
    request->n_sources = 1;
    request->sources = palloc(sizeof(*request->sources));
    request->sources[0] = batch;
    if (!state->fallback && dugres__query_request__get_packed_size(request) > DE_REQUEST_BYTES)
    {
        state->fallback = true;
        state->path = "PostgreSQL fallback: serialized batch limit";
    }
    if (!state->fallback)
    {
        Snapshot snapshot = node->ss.ps.state->es_snapshot;
        if (snapshot)
        {
            request->snapshot = palloc(sizeof(*request->snapshot));
            dugres__snapshot__init(request->snapshot);
            request->snapshot->xmin = snapshot->xmin;
            request->snapshot->xmax = snapshot->xmax;
        }
        state->response = dugres_exchange_request(request);
        if (!state->response->batch)
            ereport(ERROR, (errcode(ERRCODE_PROTOCOL_VIOLATION),
                            errmsg("DUGRES returned no aggregate row batch")));
        /* Validate all output before exposing even the first tuple. */
        for (size_t r = 0; r < state->response->batch->n_rows; r++)
        {
            Dugres__Row *row = state->response->batch->rows[r];
            TupleDesc desc = node->ss.ss_ScanTupleSlot->tts_tupleDescriptor;
            if (row->n_values != desc->natts)
                ereport(ERROR, (errcode(ERRCODE_PROTOCOL_VIOLATION),
                                errmsg("DUGRES aggregate row width mismatch")));
            for (i = 0; i < desc->natts; i++)
            {
                Dugres__Value *value = row->values[i];
                Oid type = TupleDescAttr(desc, i)->atttypid;
                if ((type == NUMERICOID ?
                     (value->type != DUGRES__TYPE__DECIMAL || value->decimal_scale != 0) :
                     value->type != DUGRES__TYPE__INT64) ||
                    (!value->is_null && type == INT2OID &&
                     (value->int64_value < PG_INT16_MIN || value->int64_value > PG_INT16_MAX)) ||
                    (!value->is_null && type == INT4OID &&
                     (value->int64_value < PG_INT32_MIN || value->int64_value > PG_INT32_MAX)))
                    ereport(ERROR, (errcode(ERRCODE_PROTOCOL_VIOLATION),
                                    errmsg("DUGRES aggregate result type mismatch")));
            }
        }
        state->path = "engine: PostgreSQL TableAM scan, vexd filter/group/aggregate";
        state->input_batches = 1;
    }
    MemoryContextSwitchTo(old);
    if (state->fallback)
        MemoryContextReset(state->batch_context);
}

static TupleTableSlot *
de_exec(CustomScanState *node)
{
    DugresAggState *state = (DugresAggState *) node;
    TupleTableSlot *slot = node->ss.ss_ScanTupleSlot;
    Dugres__Row *row;
    int i;

    if (!state->prepared)
        prepare_batch(state);
    if (state->fallback)
        return ExecProcNode(linitial(node->custom_ps));
    ExecClearTuple(slot);
    if (state->global_ready)
    {
        if (state->global_emitted)
            return slot;
        for (i = 0; i < slot->tts_tupleDescriptor->natts; ++i)
        {
            slot->tts_isnull[i] = state->global_columns[i].isnull;
            slot->tts_values[i] = state->global_columns[i].isnull ? (Datum) 0 : state->global_columns[i].value;
        }
        state->global_emitted = true;
        return ExecStoreVirtualTuple(slot);
    }
    if (state->next_row >= state->response->batch->n_rows)
        return slot;
    row = state->response->batch->rows[state->next_row++];
    for (i = 0; i < slot->tts_tupleDescriptor->natts; i++)
    {
        Dugres__Value *value = row->values[i];
        Oid type = TupleDescAttr(slot->tts_tupleDescriptor, i)->atttypid;
        slot->tts_isnull[i] = value->is_null;
        if (value->is_null)
            slot->tts_values[i] = (Datum) 0;
        else if (type == INT2OID)
            slot->tts_values[i] = Int16GetDatum((int16) value->int64_value);
        else if (type == INT4OID)
            slot->tts_values[i] = Int32GetDatum((int32) value->int64_value);
        else if (type == NUMERICOID)
        {
            char *text = value->string_value && value->string_value[0] ?
                value->string_value : psprintf(INT64_FORMAT, value->decimal_unscaled);
            slot->tts_values[i] = DirectFunctionCall3(numeric_in, CStringGetDatum(text),
                                                      ObjectIdGetDatum(InvalidOid),
                                                      Int32GetDatum(-1));
        }
        else
            slot->tts_values[i] = Int64GetDatum(value->int64_value);
    }
    ExecStoreVirtualTuple(slot);
    return slot;
}

static void
de_end(CustomScanState *node)
{
    DugresAggState *state = (DugresAggState *) node;
    ListCell *cell;
    foreach(cell, node->custom_ps)
        ExecEndNode(lfirst(cell));
    state->column_scan = NULL;
    if (state->response)
        dugres_free_response(state->response);
    state->response = NULL;
    MemoryContextDelete(state->batch_context);
}

static void
de_rescan(CustomScanState *node)
{
    DugresAggState *state = (DugresAggState *) node;
    ListCell *cell;
    if (state->response)
        dugres_free_response(state->response);
    state->response = NULL;
    MemoryContextReset(state->batch_context);
    state->next_row = 0;
    state->prepared = false;
    state->fallback = false;
    state->input_rows = 0;
    state->input_batches = 0;
    state->global_columns = NULL;
    state->global_ready = false;
    state->global_emitted = false;
    state->column_scan = NULL;
    foreach(cell, node->custom_ps)
        ExecReScan(lfirst(cell));
}

static void
de_explain(CustomScanState *node, List *ancestors, ExplainState *es)
{
    DugresAggState *state = (DugresAggState *) node;
    ExplainPropertyText("DUGRES Path", state->path, es);
    ExplainPropertyText("DUGRES Boundary", "MVCC TableAM tuples; approved integer SQL only", es);
    if (es->analyze)
    {
        DeColumnScanStats stats;

        ExplainPropertyUInteger("DUGRES Input Rows", NULL, state->input_rows, es);
        ExplainPropertyUInteger("DUGRES Input Batches", NULL, state->input_batches, es);
        if (de_column_scan_stats(state->column_scan, &stats))
        {
            ExplainPropertyText("DUGRES Column Access", "projected rows; eager block decoding", es);
            ExplainPropertyUInteger("DUGRES Selected Attributes", NULL, stats.selected_attributes, es);
            ExplainPropertyUInteger("DUGRES Directory Rows", NULL, stats.directory_rows, es);
            ExplainPropertyUInteger("DUGRES Zone Checks", NULL, stats.zone_checks, es);
            ExplainPropertyUInteger("DUGRES Zone Runs Pruned", NULL, stats.zone_runs_pruned, es);
            ExplainPropertyUInteger("DUGRES Zone Rows Pruned", NULL, stats.zone_rows_pruned, es);
            ExplainPropertyUInteger("DUGRES Rows Materialized", NULL, stats.materialized_rows, es);
        }
    }
    if (es->verbose)
    {
        CustomScan *scan = (CustomScan *) node->ss.ps.plan;
        Plan *fallback = linitial(scan->custom_plans);
        Plan *source = lsecond(scan->custom_plans);

        ExplainPropertyInteger("DUGRES Plan Node Id", NULL, scan->scan.plan.plan_node_id, es);
        ExplainPropertyInteger("DUGRES Source Node Id", NULL, source->plan_node_id, es);
        ExplainPropertyInteger("DUGRES Fallback Node Id", NULL, fallback->plan_node_id, es);
    }
}
