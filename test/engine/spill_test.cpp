// SPDX-License-Identifier: MIT
#include "dugres/engine.hpp"
#include "dugres/velox_engine.hpp"

#include <algorithm>
#include <atomic>
#include <cstdint>
#include <filesystem>
#include <functional>
#include <iostream>
#include <stdexcept>
#include <string>
#include <sys/stat.h>
#include <unordered_map>
#include <unistd.h>
#include <vector>

namespace {
using namespace dugres;
constexpr std::uint64_t kMiB = 1024 * 1024;
constexpr std::uint64_t kRows = 20000;

void require(bool condition, const std::string& message) {
  if (!condition) throw std::runtime_error(message);
}

struct PrivateDirectory {
  std::string path;
  PrivateDirectory() {
    auto pattern = (std::filesystem::temp_directory_path() / "dugres-spill-XXXXXX").string();
    std::vector<char> buffer(pattern.begin(), pattern.end());
    buffer.push_back('\0');
    require(mkdtemp(buffer.data()) != nullptr, "cannot create private spill test directory");
    path = buffer.data();
  }
  ~PrivateDirectory() {
    std::error_code error;
    std::filesystem::remove_all(path, error);
  }
};

QueryRequest aggregation_query() {
  QueryRequest request;
  request.set_version(kRelationalProtocolVersion);
  request.set_query_id(83921);
  request.set_allow_spill(true);
  request.set_timeout_ms(30000);
  auto* total = request.mutable_plan();
  total->set_kind(AGGREGATE);
  auto* sum = total->add_aggregates();
  sum->set_function(SUM);
  sum->set_name("rows");
  sum->set_result_type(INT64);
  sum->mutable_argument()->set_kind(COLUMN);
  sum->mutable_argument()->set_column_index(1);
  auto* groups = total->add_inputs();
  groups->set_kind(AGGREGATE);
  auto* key = groups->add_group_keys();
  key->set_kind(COLUMN);
  key->set_column_index(0);
  auto* count = groups->add_aggregates();
  count->set_function(COUNT);
  count->set_count_star(true);
  count->set_name("count");
  auto* values = groups->add_inputs();
  values->set_kind(VALUES);
  auto* batch = values->mutable_batch();
  auto* field = batch->add_schema();
  field->set_name("key");
  field->set_type(UTF8);
  field->set_nullable(false);
  for (std::uint64_t row = 0; row < kRows; ++row) {
    auto key = std::to_string(row);
    key.append(256 - key.size(), 'x');
    auto* value = batch->add_rows()->add_values();
    value->set_type(UTF8);
    value->set_string_value(std::move(key));
  }
  return request;
}

Expr column(std::uint32_t index) {
  Expr result;
  result.set_kind(COLUMN);
  result.set_column_index(index);
  return result;
}

void field(RowBatch* batch, const std::string& name, Type type, bool nullable = false) {
  auto* result = batch->add_schema();
  result->set_name(name);
  result->set_type(type);
  result->set_nullable(nullable);
}

void integer(Row* row, std::int64_t value) {
  auto* result = row->add_values();
  result->set_type(INT64);
  result->set_int64_value(value);
}

std::string string_key(std::uint64_t value) {
  auto result = std::to_string(value);
  result.append(256 - result.size(), 'k');
  return result;
}

struct JoinOracle {
  std::int64_t rows{0};
  std::int64_t left_sum{0};
  std::int64_t right_sum{0};
};

QueryRequest join_query(JoinOracle& expected) {
  QueryRequest request;
  request.set_version(kRelationalProtocolVersion);
  request.set_query_id(83922);
  request.set_allow_spill(true);
  request.set_timeout_ms(30000);
  auto* aggregate = request.mutable_plan();
  aggregate->set_kind(AGGREGATE);
  auto* count = aggregate->add_aggregates();
  count->set_function(COUNT);
  count->set_count_star(true);
  count->set_name("matches");
  for (const auto index : {1, 3}) {
    auto* sum = aggregate->add_aggregates();
    sum->set_function(SUM);
    sum->set_name(index == 1 ? "left_sum" : "right_sum");
    sum->set_result_type(INT64);
    *sum->mutable_argument() = column(index);
  }
  auto* join = aggregate->add_inputs();
  join->set_kind(HASH_JOIN);
  join->set_join_type(INNER);
  join->add_left_keys(0);
  join->add_right_keys(0);
  std::unordered_map<std::uint64_t, std::pair<std::int64_t, std::int64_t>> right;
  for (int side = 0; side != 2; ++side) {
    auto* input = join->add_inputs();
    input->set_kind(VALUES);
    auto* batch = input->mutable_batch();
    field(batch, "key", UTF8, true);
    field(batch, "measure", INT64);
    const std::uint64_t rows = side == 0 ? 6000 : 14000;
    for (std::uint64_t row_index = 0; row_index < rows; ++row_index) {
      const auto key = row_index % (side == 0 ? 5500 : 12000);
      const bool is_null = row_index % (side == 0 ? 101 : 103) == 0;
      auto* row = batch->add_rows();
      auto* value = row->add_values();
      value->set_type(UTF8);
      value->set_is_null(is_null);
      if (!is_null) value->set_string_value(string_key(key));
      integer(row, static_cast<std::int64_t>(row_index) - 7000);
      if (side == 1 && !is_null) {
        auto& [count, sum] = right[key];
        ++count;
        sum += static_cast<std::int64_t>(row_index) - 7000;
      }
    }
  }
  // Independent scalar key counts, including duplicate keys, unmatched keys
  // and SQL NULL non-matches. No expected value is taken from Velox.
  for (std::uint64_t row = 0; row < 6000; ++row) {
    if (row % 101 == 0) continue;
    const auto found = right.find(row % 5500);
    if (found == right.end()) continue;
    expected.rows += found->second.first;
    expected.left_sum += (static_cast<std::int64_t>(row) - 7000) * found->second.first;
    expected.right_sum += found->second.second;
  }
  return request;
}

struct SortOracleRow {
  bool is_null;
  std::string key;
  std::int64_t ordinal;
};

QueryRequest sort_query(std::vector<SortOracleRow>& expected) {
  QueryRequest request;
  request.set_version(kRelationalProtocolVersion);
  request.set_query_id(83923);
  request.set_allow_spill(true);
  request.set_timeout_ms(30000);
  auto* limit = request.mutable_plan();
  limit->set_kind(LIMIT);
  limit->set_offset(187);
  limit->set_limit(64);
  auto* sort = limit->add_inputs();
  sort->set_kind(SORT);
  auto* order = sort->add_order_by();
  *order->mutable_expression() = column(0);
  order->set_nulls_first(true);
  auto* input = sort->add_inputs();
  input->set_kind(VALUES);
  auto* batch = input->mutable_batch();
  field(batch, "key", UTF8, true);
  field(batch, "ordinal", INT64);
  for (std::uint64_t row_index = 0; row_index < kRows; ++row_index) {
    const bool is_null = row_index % 97 == 0;
    auto key = is_null ? std::string{} : string_key((row_index * 7919) % 2003);
    auto* row = batch->add_rows();
    auto* value = row->add_values();
    value->set_type(UTF8);
    value->set_is_null(is_null);
    if (!is_null) value->set_string_value(key);
    integer(row, row_index);
    expected.push_back({is_null, std::move(key), static_cast<std::int64_t>(row_index)});
  }
  std::stable_sort(expected.begin(), expected.end(), [](const auto& left, const auto& right) {
    if (left.is_null != right.is_null) return left.is_null;
    return !left.is_null && left.key < right.key;
  });
  expected = std::vector<SortOracleRow>(expected.begin() + 187, expected.begin() + 251);
  return request;
}

void no_partial_result(const QueryResponse& response) {
  require(response.batch().rows_size() == 0 && response.batch().schema_size() == 0 &&
              !response.has_result(), "failed spill query exposed a partial result");
}

bool has_spill_file(const std::string& directory) {
  std::error_code error;
  std::filesystem::recursive_directory_iterator it(directory, error), end;
  while (!error && it != end) {
    if (it->is_regular_file(error) && !error && it->file_size(error) > 0 && !error)
      return true;
    it.increment(error);
  }
  return false;
}

void operator_spill_test(const std::string& name, QueryRequest request,
                         const std::function<void(const QueryResponse&)>& validate,
                         VeloxEngineOptions options, const std::string& directory) {
  require(request.ByteSizeLong() < kMaxFrameBytes, name + " input exceeds the real frame bound");
  request.set_allow_spill(false);
  request.set_memory_limit_bytes(kDefaultMemoryLimit);
  auto control = execute_velox_plan(request, kDefaultMemoryLimit);
  require(control.error().empty(), name + " in-memory control failed: " + control.error());
  validate(control);
  require(control.stats().spilled_bytes() == 0, name + " disabled-spill control wrote spill bytes");
  require(std::filesystem::is_empty(directory), name + " control leaked a spill directory");

  request.set_allow_spill(true);
  const auto external = request.SpaceUsedLong() * 3ULL + request.ByteSizeLong() * 2ULL + 65536;
  std::uint64_t selected_limit = 0;
  std::uint64_t actual_spilled = 0;
  std::uint64_t peak_memory = 0;
  std::string last_error;
  // Genuine pool pressure only: no test spill injection, threshold forcing,
  // fabricated files or substitution of the reference evaluator.
  for (const auto headroom : {8, 10, 12, 14, 16, 18, 20, 24, 28, 32, 40, 48}) {
    const auto limit = external + headroom * kMiB;
    if (limit >= kDefaultMemoryLimit) continue;
    request.set_memory_limit_bytes(limit);
    auto response = execute_velox_plan(request, kDefaultMemoryLimit);
    require(std::filesystem::is_empty(directory), name + " pressure run leaked temporary files");
    std::cout << "pressure_operator=" << name << " headroom_mib=" << headroom
              << " spilled_bytes=" << response.stats().spilled_bytes()
              << " error=" << response.error().substr(0, response.error().find('\n')) << '\n';
    if (!response.error().empty()) {
      no_partial_result(response);
      last_error = response.error();
      continue;
    }
    validate(response);
    require(response.batch().SerializeAsString() == control.batch().SerializeAsString(),
            name + " spilled output differs from its exact no-spill control");
    require(response.stats().peak_memory_bytes() <= limit, name + " exceeded its reported memory quota");
    if (response.stats().spilled_bytes()) {
      selected_limit = limit;
      actual_spilled = response.stats().spilled_bytes();
      peak_memory = response.stats().peak_memory_bytes();
      break;
    }
  }
  require(selected_limit != 0, name + " did not complete with actual spill; last error: " + last_error);
  request.set_memory_limit_bytes(selected_limit);
  options.spill_max_bytes = 65536;
  configure_velox_engine(options);
  auto limited = execute_velox_plan(request, kDefaultMemoryLimit);
  require(limited.error().find("spill limit") != std::string::npos,
          name + " did not enforce actual spill byte limit: " + limited.error());
  no_partial_result(limited);
  require(std::filesystem::is_empty(directory), name + " byte-limit failure left files");

  options.spill_max_bytes = 64 * kMiB;
  configure_velox_engine(options);
  std::atomic<bool> observed_spill{false};
  auto cancelled = execute_velox_plan(request, kDefaultMemoryLimit, [&] {
    if (has_spill_file(directory)) observed_spill.store(true, std::memory_order_relaxed);
    return observed_spill.load(std::memory_order_relaxed);
  });
  require(observed_spill.load(std::memory_order_relaxed), name + " cancellation observed no actual spill file");
  require(cancelled.error().find("cancelled") != std::string::npos,
          name + " did not cancel after actual spill: " + cancelled.error());
  no_partial_result(cancelled);
  require(std::filesystem::is_empty(directory), name + " cancellation left temporary files");
  std::cout << "operator=" << name << " actual_spilled_bytes=" << actual_spilled
            << " memory_limit_bytes=" << selected_limit
            << " reported_peak_memory_bytes=" << peak_memory
            << " encoded_input_bytes=" << request.ByteSizeLong()
            << " exact_output=true byte_limit=true cancelled_after_real_file=true cleanup=true\n";
}
}  // namespace

int main(int argc, char** argv) {
  try {
    PrivateDirectory directory;
    VeloxEngineOptions options;
    options.process_memory_limit_bytes = kDefaultMemoryLimit;
    options.spill_directory = directory.path;
    options.spill_max_bytes = 64 * kMiB;
    require(chmod(directory.path.c_str(), 0500) == 0, "cannot set rejected test directory mode");
    bool rejected_mode = false;
    try { configure_velox_engine(options); }
    catch (const std::exception&) { rejected_mode = true; }
    require(chmod(directory.path.c_str(), 0700) == 0, "cannot restore private test directory mode");
    require(rejected_mode, "spill configuration accepted a directory with mode 0500");
    PrivateDirectory links;
    const auto symlink = std::filesystem::path(links.path) / "link";
    std::filesystem::create_directory_symlink(directory.path, symlink);
    options.spill_directory = symlink.string() + "/";
    bool rejected_symlink = false;
    try { configure_velox_engine(options); }
    catch (const std::exception&) { rejected_symlink = true; }
    require(rejected_symlink, "spill configuration followed a directory symlink with a trailing slash");
    options.spill_directory = directory.path;
    configure_velox_engine(options);

    const std::string selected = argc == 2 ? argv[1] : "all";
    require(argc <= 2 && (selected == "all" || selected == "aggregation" || selected == "hash_join" || selected == "sort"),
            "Usage: velox_spill_tests [all|aggregation|hash_join|sort]");
    if (selected == "all" || selected == "hash_join") {
      JoinOracle expected;
      auto join = join_query(expected);
      operator_spill_test("hash_join", std::move(join), [&](const QueryResponse& response) {
        require(response.batch().rows_size() == 1 && response.batch().rows(0).values_size() == 3,
                "hash join aggregate returned wrong shape");
        const auto& row = response.batch().rows(0);
        for (int i = 0; i < 3; ++i)
          require(!row.values(i).is_null() && row.values(i).type() == INT64, "hash join result type or NULL mismatch");
        require(row.values(0).int64_value() == expected.rows && row.values(1).int64_value() == expected.left_sum &&
                row.values(2).int64_value() == expected.right_sum,
                "hash join spill changed duplicate, NULL, unmatched or measure semantics");
      }, options, directory.path);
    }
    if (selected == "all" || selected == "sort") {
      std::vector<SortOracleRow> expected;
      auto sort = sort_query(expected);
      operator_spill_test("sort", std::move(sort), [&](const QueryResponse& response) {
        require(response.batch().rows_size() == static_cast<int>(expected.size()), "sort returned wrong row count");
        for (int i = 0; i < response.batch().rows_size(); ++i) {
          const auto& row = response.batch().rows(i);
          const auto& want = expected[i];
          require(row.values_size() == 2 && row.values(0).type() == UTF8 && row.values(1).type() == INT64 &&
                  row.values(0).is_null() == want.is_null && !row.values(1).is_null() &&
                  (want.is_null || row.values(0).string_value() == want.key) && row.values(1).int64_value() == want.ordinal,
                  "sort spill changed stable tie, NULL, offset or key order");
        }
      }, options, directory.path);
    }
    if (selected != "all" && selected != "aggregation") return 0;
    auto request = aggregation_query();
    require(request.ByteSizeLong() < kMaxFrameBytes, "test input exceeds the real protocol frame bound");
    request.set_allow_spill(false);
    request.set_memory_limit_bytes(kDefaultMemoryLimit);
    const auto control = execute_velox_plan(request, kDefaultMemoryLimit);
    require(control.error().empty() && control.stats().spilled_bytes() == 0 &&
            control.batch().rows_size() == 1 && control.batch().rows(0).values_size() == 1 &&
            control.batch().rows(0).values(0).type() == INT64 &&
            !control.batch().rows(0).values(0).is_null() &&
            control.batch().rows(0).values(0).int64_value() == kRows,
            "aggregation no-spill control did not match its scalar count oracle: " + control.error());
    require(std::filesystem::is_empty(directory.path), "aggregation control leaked temporary files");
    request.set_allow_spill(true);
    // Keep the operator pool small while accounting for actual protobuf memory.
    // No testing spill injection or fabricated files are used: a successful
    // case must produce nonzero Velox operator spill statistics under pressure.
    const auto external = request.SpaceUsedLong() * 3ULL + request.ByteSizeLong() * 2ULL + 65536;
    std::uint64_t selected_limit = 0;
    std::uint64_t actual_spilled = 0;
    std::string last_error;
    for (const auto headroom : {12, 14, 16, 18, 20, 24}) {
      const auto limit = external + headroom * kMiB;
      if (limit >= kDefaultMemoryLimit) continue;
      request.set_memory_limit_bytes(limit);
      auto response = execute_velox_plan(request, kDefaultMemoryLimit);
      require(std::filesystem::is_empty(directory.path), "query spill directory survived task cleanup");
      if (!response.error().empty()) {
        no_partial_result(response);
        last_error = response.error();
        continue;
      }
      require(response.batch().rows_size() == 1 && response.batch().rows(0).values_size() == 1,
              "spilled aggregation returned the wrong shape");
      const auto& value = response.batch().rows(0).values(0);
      require(!value.is_null() && value.type() == INT64 && value.int64_value() == kRows,
              "spilled group counts do not equal the original input row count");
      require(response.batch().SerializeAsString() == control.batch().SerializeAsString(),
              "spilled aggregation differs from its exact no-spill control");
      require(response.stats().peak_memory_bytes() <= limit, "spill query exceeded its reported memory quota");
      if (response.stats().spilled_bytes() > 0) {
        selected_limit = limit;
        actual_spilled = response.stats().spilled_bytes();
        std::cout << "actual_spilled_bytes=" << response.stats().spilled_bytes()
                  << " memory_limit_bytes=" << limit << '\n';
        break;
      }
    }
    require(selected_limit != 0, "no normally pressured query completed with actual spill; last error: " + last_error);

    request.set_memory_limit_bytes(selected_limit);
    options.spill_max_bytes = 65536;
    configure_velox_engine(options);
    auto limited = execute_velox_plan(request, kDefaultMemoryLimit);
    require(!limited.error().empty() && limited.error().find("spill limit") != std::string::npos,
            "actual spill writes did not enforce the configured byte threshold: " + limited.error());
    no_partial_result(limited);
    require(std::filesystem::is_empty(directory.path), "spill-limit failure left temporary files");

    options.spill_max_bytes = 64 * kMiB;
    configure_velox_engine(options);
    std::atomic<bool> observed_spill{false};
    auto cancelled = execute_velox_plan(request, kDefaultMemoryLimit, [&] {
      if (has_spill_file(directory.path)) observed_spill.store(true, std::memory_order_relaxed);
      return observed_spill.load(std::memory_order_relaxed);
    });
    require(observed_spill.load(std::memory_order_relaxed), "cancellation test did not observe an actual spill file");
    require(cancelled.error().find("cancelled") != std::string::npos,
            "query was not cancelled after actual spill: " + cancelled.error());
    no_partial_result(cancelled);
    require(std::filesystem::is_empty(directory.path), "cancelled spill query left temporary files");
    std::cout << "operator=aggregation actual_spilled_bytes=" << actual_spilled
              << " memory_limit_bytes=" << selected_limit
              << " exact_output=true byte_limit=true cancelled_after_real_file=true cleanup=true\n";
    std::cout << "PASS: real Velox " << (selected == "all" ? "aggregation, hash join and sort" : "aggregation")
              << " spill, byte threshold, cancellation, and private directory cleanup\n";
    return 0;
  } catch (const std::exception& error) {
    std::cerr << "FAIL: " << error.what() << '\n';
    return 1;
  }
}
