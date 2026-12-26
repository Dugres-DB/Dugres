// SPDX-License-Identifier: MIT
#include "dugres/engine.hpp"
#ifdef DUGRES_WITH_VELOX
#include "dugres/velox_engine.hpp"
#endif

#include <algorithm>
#include <chrono>
#include <limits>
#include <string>

namespace dugres {

std::string_view engine_backend() noexcept {
#ifdef DUGRES_WITH_VELOX
  return "Velox";
#else
  return "reference (development tests)";
#endif
}

QueryResponse failure(std::uint64_t query_id, std::string_view message) {
  QueryResponse response;
  response.set_version(kProtocolVersion);
  response.set_query_id(query_id);
  response.set_error(std::string(message));
  return response;
}

QueryResponse evaluate(const QueryRequest& request,
                       std::uint64_t daemon_memory_limit,
                       const std::function<bool()>& cancelled) {
#ifdef DUGRES_WITH_VELOX
  auto response = execute_velox_plan(request, daemon_memory_limit, cancelled);
  const auto backend = engine_backend();
  response.set_engine_backend(backend.data(), backend.size());
  return response;
#else
  if (request.version() == kRelationalProtocolVersion) {
    return execute_plan(request, daemon_memory_limit, cancelled);
  }
  if (request.version() != kProtocolVersion) {
    return failure(request.query_id(), "unsupported PlanIR protocol version");
  }
  const auto started = std::chrono::steady_clock::now();
  const auto interruption = [&]() -> std::string_view {
    if (cancelled && cancelled()) return "query cancelled";
    if (request.timeout_ms() &&
        static_cast<std::uint64_t>(std::chrono::duration_cast<std::chrono::milliseconds>(
            std::chrono::steady_clock::now() - started).count()) >= request.timeout_ms())
      return "query timeout exceeded";
    return {};
  };
  if (const auto message = interruption(); !message.empty()) return failure(request.query_id(), message);
  const auto requested_limit = request.memory_limit_bytes();
  const auto limit = requested_limit == 0
                         ? daemon_memory_limit
                         : std::min(daemon_memory_limit, requested_limit);
  // Include the protobuf object, its repeated-field capacity, and the encoded
  // frame still owned by the connection while this function executes.
  const auto used = static_cast<std::uint64_t>(request.SpaceUsedLong()) +
                    static_cast<std::uint64_t>(request.ByteSizeLong()) + 4096;
  if (used > limit) {
    return failure(request.query_id(), "query memory limit exceeded");
  }
  QueryResponse response;
  response.set_version(kProtocolVersion);
  response.set_query_id(request.query_id());
  const auto& values = request.values();
  switch (request.aggregate()) {
    case COUNT:
      response.set_has_result(true);
      response.set_result(values.size());
      return response;
    case SUM: {
      if (values.empty()) {
        return response;
      }
      // At most eight million values fit in a frame. A 128-bit accumulator
      // therefore cannot overflow, even when every input is INT64_MAX.
      __int128 sum = 0;
      constexpr int batch_size = 1024;
      for (int start = 0; start < values.size(); start += batch_size) {
        if (const auto message = interruption(); !message.empty()) return failure(request.query_id(), message);
        const int end = std::min(start + batch_size, values.size());
        for (int i = start; i < end; ++i) {
          sum += values.Get(i);
        }
      }
      if (sum < std::numeric_limits<std::int64_t>::min() ||
          sum > std::numeric_limits<std::int64_t>::max()) {
        return failure(request.query_id(), "signed integer aggregate overflow");
      }
      response.set_has_result(true);
      response.set_result(static_cast<std::int64_t>(sum));
      return response;
    }
    case MIN:
    case MAX:
      if (!values.empty()) {
        std::int64_t minimum = values.Get(0), maximum = minimum;
        for (int i = 1; i < values.size(); ++i) {
          if ((i & 1023) == 0) {
            if (const auto message = interruption(); !message.empty()) return failure(request.query_id(), message);
          }
          minimum = std::min(minimum, values.Get(i)); maximum = std::max(maximum, values.Get(i));
        }
        response.set_has_result(true);
        response.set_result(request.aggregate() == MIN ? minimum : maximum);
      }
      return response;
    default:
      return failure(request.query_id(), "unsupported PlanIR aggregate");
  }
#endif
}

}  // namespace dugres
