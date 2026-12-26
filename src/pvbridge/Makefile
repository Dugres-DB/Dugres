EXTENSION = dugres
MODULE_big = dugres
OBJS = pvbridge.o planner.o ../colstore/am_handler.o ../colstore/storage.o ../colstore/catalog.o ../colstore/delta.o generated/plan_ir.pb-c.o
DATA = ../../sql/dugres--0.2.0.sql ../../sql/dugres-development-schema.sql
PG_CONFIG ?= pg_config
PROTOC_C ?= protoc-c
PG_CPPFLAGS += -I$(CURDIR)/../../include  -I$(CURDIR)/generated $(shell pkg-config --cflags libprotobuf-c)
SHLIB_LINK += -lzstd -lcrypto  $(shell pkg-config --libs libprotobuf-c)
PGXS := $(shell $(PG_CONFIG) --pgxs)
include $(PGXS)

generated/plan_ir.pb-c.c generated/plan_ir.pb-c.h &: ../../proto/plan_ir.proto
	mkdir -p generated
	$(PROTOC_C) --proto_path=../../proto --c_out=generated $<

pvbridge.o pvbridge.bc planner.o planner.bc: generated/plan_ir.pb-c.h
generated/plan_ir.pb-c.o generated/plan_ir.pb-c.bc: generated/plan_ir.pb-c.c
EXTRA_CLEAN += generated

