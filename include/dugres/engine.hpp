// SPDX-License-Identifier: MIT
#pragma once

#include <cstddef>
#include <cstdint>
#include <functional>
#include <string_view>

#include "plan_ir.pb.h"

namespace dugres {

inline constexpr std::uint32_t kProtocolVersion = 1;
inline constexpr std::uint32_t kRelationalProtocolVersion = 2;
inline constexpr std::size_t kMaxFrameBytes = 8 * 1024 * 1024;
inline constexpr std::uint64_t kDefaultMemoryLimit = 128 * 1024 * 1024;

std::string_view engine_backend() noexcept;

QueryResponse evaluate(const QueryRequest& request,
                       std::uint64_t daemon_memory_limit,
                       const std::function<bool()>& cancelled = {});
QueryResponse execute_plan(const QueryRequest& request,
                          std::uint64_t daemon_memory_limit,
                          const std::function<bool()>& cancelled);
QueryResponse failure(std::uint64_t query_id, std::string_view message);

}  // namespace dugres
