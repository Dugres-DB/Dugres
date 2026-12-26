/* SPDX-License-Identifier: MIT */
#ifndef DUGRES_PLANNER_H
#define DUGRES_PLANNER_H

#include "nodes/parsenodes.h"
#include "nodes/plannodes.h"

extern void dugres_plan_statement(PlannedStmt *stmt, Query *query);
extern void dugres_planner_init(void);

#endif
