#ifndef DUGRES_COLUMN_AM_H
#define DUGRES_COLUMN_AM_H

#include "pg_config.h"
#if PG_VERSION_NUM < 180000 || PG_VERSION_NUM >= 190000
#error "DUGRES column access method requires PostgreSQL 18; other major versions need porting and regression acceptance"
#endif

extern void de_tableam_init(void);
extern void de_tableam_fini(void);

#endif
