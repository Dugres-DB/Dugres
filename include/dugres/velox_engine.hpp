// SPDX-License-Identifier: MIT
#pragma once

#include <cstdint>
#include <functional>
#include <string>

#include "plan_ir.pb.h"

namespace dugres {

struct VeloxEngineOptions {
  // Existing absolute directory, owned by this UID and mode 0700. Empty
  // disables spilling. Every task receives its own private child directory.
  std::string spill_directory;
  std::uint64_t spill_max_bytes{512ULL * 1024 * 1024};
  std::uint64_t process_memory_limit_bytes{128ULL * 1024 * 1024};
};

// Configure before the first query. Spill settings may subsequently change
// between queries; the process memory-manager capacity is immutable once used.
// Velox checks cumulative spill bytes after real writes, so the byte threshold
// can be exceeded by one bounded write before the task fails and cleans up.
void configure_velox_engine(const VeloxEngineOptions& options);

// Executes both supported PlanIR protocols using real Velox core plan nodes and
// exec::Task. Unsupported plans fail explicitly; this API never dispatches to
// the reference evaluator. Source batches have already been filtered by PG MVCC.
QueryResponse execute_velox_plan(
    const QueryRequest& request,
    std::uint64_t daemon_memory_limit,
    const std::function<bool()>& cancelled = {});

}  // namespace dugres
