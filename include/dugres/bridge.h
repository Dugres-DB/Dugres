/* SPDX-License-Identifier: MIT */
#ifndef DUGRES_BRIDGE_H
#define DUGRES_BRIDGE_H
#include "postgres.h"
#include "datatype/timestamp.h"
#include "plan_ir.pb-c.h"
extern bool dugres_bridge_enabled(void);
extern Dugres__QueryResponse *dugres_exchange_request(Dugres__QueryRequest *request);
extern Dugres__QueryResponse *dugres_exchange_request_until(Dugres__QueryRequest *request,
                                                           TimestampTz started);
extern int dugres_bridge_timeout_ms(void);
extern void dugres_free_response(Dugres__QueryResponse *response);
#endif
