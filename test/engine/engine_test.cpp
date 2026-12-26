// SPDX-License-Identifier: MIT
#include "dugres/engine.hpp"

#include <cstdint>
#include <iostream>
#include <limits>
#include <random>
#include <stdexcept>
#include <string>

namespace {

void require(bool condition, const char* message) {
  if (!condition) throw std::runtime_error(message);
}

dugres::QueryRequest request(dugres::Aggregate aggregate) {
  dugres::QueryRequest value;
  value.set_version(dugres::kProtocolVersion);
  value.set_query_id(123);
  value.set_aggregate(aggregate);
  return value;
}

dugres::QueryResponse run(const dugres::QueryRequest& value) {
  auto result = dugres::evaluate(value, dugres::kDefaultMemoryLimit);
  require(result.version() == 1, "response version");
  require(result.query_id() == value.query_id(), "response query identifier");
  return result;
}

void aggregate_tests() {
  auto value = request(dugres::SUM);
  auto result = run(value);
  require(result.error().empty() && !result.has_result(), "empty SUM must be NULL");
  value.set_aggregate(dugres::COUNT);
  result = run(value);
  require(result.error().empty() && result.has_result() && result.result() == 0,
          "empty COUNT must be zero");
  value.set_aggregate(dugres::MIN);
  require(!run(value).has_result(), "empty MIN must be NULL");
  value.set_aggregate(dugres::MAX);
  require(!run(value).has_result(), "empty MAX must be NULL");

  value.add_values(-10);
  value.add_values(0);
  value.add_values(20);
  require(run(value).result() == 20, "MAX result");
  value.set_aggregate(dugres::MIN);
  require(run(value).result() == -10, "MIN result");
  value.set_aggregate(dugres::COUNT);
  require(run(value).result() == 3, "COUNT result");
  value.set_aggregate(dugres::SUM);
  require(run(value).result() == 10, "SUM result");

  value.clear_values();
  value.add_values(std::numeric_limits<std::int64_t>::max());
  value.add_values(1);
  require(!run(value).error().empty(), "positive SUM overflow");
  value.add_values(-1);
  result = run(value);
  require(result.error().empty() && result.result() == std::numeric_limits<std::int64_t>::max(),
          "intermediate overflow must not reject an in-range final sum");
  value.clear_values();
  value.add_values(std::numeric_limits<std::int64_t>::min());
  value.add_values(-1);
  require(!run(value).error().empty(), "negative SUM overflow");
  value.add_values(1);
  result = run(value);
  require(result.error().empty() && result.result() == std::numeric_limits<std::int64_t>::min(),
          "INT64_MIN final sum");

  value.set_version(2);
  require(dugres::evaluate(value, dugres::kDefaultMemoryLimit).version() == 2 &&
          !dugres::evaluate(value, dugres::kDefaultMemoryLimit).error().empty(),
          "version 2 missing plan rejection preserves response version");
  value.set_version(1);
  value.set_aggregate(static_cast<dugres::Aggregate>(99));
  require(!run(value).error().empty(), "unknown aggregate rejection");
  value.set_aggregate(dugres::COUNT);
  require(dugres::evaluate(value, dugres::kDefaultMemoryLimit, [] { return true; }).error() == "query cancelled", "version 1 cancellation");
  value.set_memory_limit_bytes(1);
  require(!run(value).error().empty(), "requested memory quota rejection");
  value.set_memory_limit_bytes(std::numeric_limits<std::uint64_t>::max());
  require(!dugres::evaluate(value, 1).error().empty(), "daemon quota cannot be raised by request");
}

void differential_tests() {
  std::mt19937_64 random(42);
  for (int trial = 0; trial < 100; ++trial) {
    auto value = request(dugres::SUM);
    std::int64_t expected = 0;
    const auto size = static_cast<int>(random() % 5000) + 1;
    for (int i = 0; i < size; ++i) {
      const auto item = static_cast<std::int64_t>(random() % 2000001) - 1000000;
      value.add_values(item);
      expected += item;
    }
    std::string wire;
    require(value.SerializeToString(&wire), "request protobuf serialization");
    dugres::QueryRequest decoded;
    require(decoded.ParseFromString(wire), "request protobuf parse");
    const auto result = run(decoded);
    require(result.error().empty() && result.has_result() && result.result() == expected,
            "random aggregate differential result");
  }
}

}  // namespace

int main() {
  try {
    aggregate_tests();
    differential_tests();
    std::cout << "Engine aggregation and differential tests passed\n";
    return 0;
  } catch (const std::exception& error) {
    std::cerr << "Engine test failed: " << error.what() << '\n';
    return 1;
  }
}
