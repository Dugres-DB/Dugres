// SPDX-License-Identifier: MIT
#pragma once

#include <memory>
#include <string>

#include <arrow/api.h>
#include <arrow/flight/server.h>

#include "plan_ir.pb.h"

namespace dugres::arrow_bridge {

// These functions use Apache Arrow C++, IPC, Parquet and Flight directly.
// Unsupported types and ambiguous untyped empty LISTs return an error.
arrow::Result<std::shared_ptr<arrow::RecordBatch>> to_record_batch(
    const RowBatch& batch, arrow::MemoryPool* pool = arrow::default_memory_pool());
arrow::Result<RowBatch> from_record_batch(const arrow::RecordBatch& batch);

arrow::Result<std::shared_ptr<arrow::Buffer>> write_ipc(const RowBatch& batch);
arrow::Result<RowBatch> read_ipc(const std::shared_ptr<arrow::Buffer>& buffer);

arrow::Status write_parquet(const RowBatch& batch, const std::string& path);
arrow::Result<RowBatch> read_parquet(const std::string& path);

arrow::Result<std::unique_ptr<arrow::flight::FlightDataStream>> make_flight_stream(
    const RowBatch& batch);

}  // namespace dugres::arrow_bridge
