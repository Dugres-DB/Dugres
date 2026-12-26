// SPDX-License-Identifier: MIT
#include "dugres/engine.hpp"
#include "dugres/velox_engine.hpp"

#include <gtest/gtest.h>

#include <atomic>
#include <chrono>
#include <cstdint>
#include <initializer_list>
#include <iostream>
#include <limits>
#include <map>
#include <set>
#include <stdexcept>
#include <string>
#include <thread>
#include <utility>
#include <vector>

namespace {
using namespace dugres;

void require(bool condition, const std::string& message) {
  if (!condition) throw std::runtime_error(message);
}

Field field(Type type, std::string name, bool nullable = true) {
  Field out;
  out.set_type(type);
  out.set_name(std::move(name));
  out.set_nullable(nullable);
  return out;
}

Field list_field(std::string name, Field child, bool nullable = true) {
  auto out = field(LIST, std::move(name), nullable);
  *out.add_children() = std::move(child);
  return out;
}

Value integer(std::int64_t value) {
  Value out;
  out.set_type(INT64);
  out.set_int64_value(value);
  return out;
}

Value text(std::string value) {
  Value out;
  out.set_type(UTF8);
  out.set_string_value(std::move(value));
  return out;
}

Value null(Type type) {
  Value out;
  out.set_type(type);
  out.set_is_null(true);
  return out;
}

Value list(std::initializer_list<Value> elements) {
  Value out;
  out.set_type(LIST);
  for (const auto& element : elements) *out.add_elements() = element;
  return out;
}

Expr column(unsigned index) {
  Expr out;
  out.set_kind(COLUMN);
  out.set_column_index(index);
  return out;
}

Expr literal(Value value) {
  Expr out;
  out.set_kind(LITERAL);
  *out.mutable_literal() = std::move(value);
  return out;
}

Expr function(std::string name, std::initializer_list<Expr> inputs) {
  Expr out;
  out.set_kind(CALL);
  out.set_function(std::move(name));
  for (const auto& input : inputs) *out.add_args() = input;
  return out;
}

PlanNode values(std::initializer_list<Field> fields) {
  PlanNode out;
  out.set_kind(VALUES);
  for (const auto& f : fields) *out.mutable_batch()->add_schema() = f;
  return out;
}

void append(PlanNode& plan, std::initializer_list<Value> cells) {
  auto* row = plan.mutable_batch()->add_rows();
  for (const auto& value : cells) *row->add_values() = value;
}

PlanNode unary(PlanKind kind, const PlanNode& input) {
  PlanNode out;
  out.set_kind(kind);
  *out.add_inputs() = input;
  return out;
}

void sort_key(PlanNode& plan, unsigned index, bool descending = false,
              bool nulls_first = false) {
  auto* key = plan.add_order_by();
  *key->mutable_expression() = column(index);
  key->set_descending(descending);
  key->set_nulls_first(nulls_first);
}

AggregateCall* add_aggregate(PlanNode& plan, Aggregate aggregate, unsigned index,
                             const std::string& name) {
  auto* out = plan.add_aggregates();
  out->set_function(aggregate);
  out->set_name(name);
  *out->mutable_argument() = column(index);
  return out;
}

QueryRequest request(const PlanNode& plan) {
  QueryRequest out;
  out.set_version(kRelationalProtocolVersion);
  out.set_query_id(78193);
  *out.mutable_plan() = plan;
  return out;
}

QueryResponse run(const QueryRequest& query) {
  auto response = execute_velox_plan(query, kDefaultMemoryLimit);
  require(response.version() == query.version(), "response protocol identity");
  require(response.query_id() == query.query_id(), "response query identity");
  require(response.error().empty(), "real Velox execution failed: " + response.error());
  require(response.stats().peak_memory_bytes() <= kDefaultMemoryLimit,
          "successful query exceeded daemon memory quota");
  if (query.version() == kRelationalProtocolVersion) {
    require(response.stats().output_rows() ==
                static_cast<std::uint64_t>(response.batch().rows_size()),
            "relational output statistics disagree with actual rows");
  }
  return response;
}

QueryResponse run(const PlanNode& plan) { return run(request(plan)); }

void require_error(const QueryResponse& response, const std::string& context,
                   const std::string& fragment = "") {
  require(!response.error().empty(), context + ": expected explicit failure");
  if (!fragment.empty()) {
    require(response.error().find(fragment) != std::string::npos,
            context + ": unexpected failure: " + response.error());
  }
  require(response.batch().rows_size() == 0 && response.batch().schema_size() == 0 &&
              !response.has_result(), context + ": failure exposed a partial result");
}

const Value& cell(const QueryResponse& response, int row, int column_index) {
  return response.batch().rows(row).values(column_index);
}

std::string key(const Value& value) {
  if (value.is_null()) return "NULL";
  switch (value.type()) {
    case INT64: return std::to_string(value.int64_value());
    case UTF8: return "s" + std::to_string(value.string_value().size()) + ":" + value.string_value();
    case LIST: {
      std::string out = "[";
      for (const auto& child : value.elements()) out += key(child) + ";";
      return out + "]";
    }
    default: throw std::runtime_error("unexpected type in test multiset");
  }
}

std::multiset<std::string> rows(const QueryResponse& response) {
  std::multiset<std::string> out;
  for (const auto& row : response.batch().rows()) {
    std::string encoded;
    for (const auto& value : row.values()) encoded += key(value) + "|";
    out.insert(std::move(encoded));
  }
  return out;
}

void scan_filter_project_aggregate() {
  auto data = values({field(INT64, "group"), field(INT64, "value")});
  append(data, {integer(1), integer(3)});
  append(data, {integer(1), null(INT64)});
  append(data, {integer(2), integer(7)});
  append(data, {integer(2), integer(-1)});
  append(data, {null(INT64), integer(5)});

  PlanNode scan;
  scan.set_kind(SCAN);
  scan.set_source_id(41);
  auto filtered = unary(FILTER, scan);
  *filtered.mutable_predicate() = function("and", {
      function("is_not_null", {column(0)}),
      function("ge", {column(1), literal(integer(0))})});
  auto projected = unary(PROJECT, filtered);
  *projected.add_projections() = column(0);
  *projected.add_projections() = function("add", {column(1), literal(integer(1))});
  *projected.add_output_schema() = field(INT64, "group");
  *projected.add_output_schema() = field(INT64, "incremented");
  auto grouped = unary(AGGREGATE, projected);
  *grouped.add_group_keys() = column(0);
  add_aggregate(grouped, SUM, 1, "total");
  add_aggregate(grouped, COUNT, 1, "nonnull_count");
  auto ordered = unary(SORT, grouped);
  sort_key(ordered, 0);
  auto query = request(ordered);
  auto* source = query.add_sources();
  source->set_source_id(41);
  *source->mutable_batch() = data.batch();
  // Source rows are already PG-MVCC-filtered. Snapshot metadata is carried,
  // but this test does not claim independent segment visibility processing.
  query.mutable_snapshot()->set_xmin(100);
  query.mutable_snapshot()->set_xmax(105);
  query.mutable_snapshot()->add_active_xids(102);
  auto response = run(query);
  require(response.batch().rows_size() == 2, "SCAN/filter/group cardinality");
  require(cell(response, 0, 0).int64_value() == 1 &&
              cell(response, 0, 1).int64_value() == 4 &&
              cell(response, 0, 2).int64_value() == 1,
          "first filtered group");
  require(cell(response, 1, 0).int64_value() == 2 &&
              cell(response, 1, 1).int64_value() == 8,
          "second filtered group");
  require(response.stats().input_rows() == 5, "actual source row statistics");
  require(response.batch().schema(1).name() == "total", "aggregate logical output name");

  auto global = unary(AGGREGATE, data);
  add_aggregate(global, SUM, 1, "sum");
  add_aggregate(global, COUNT, 1, "nonnull");
  auto* count_all = global.add_aggregates();
  count_all->set_function(COUNT);
  count_all->set_count_star(true);
  count_all->set_name("all");
  response = run(global);
  require(response.batch().rows_size() == 1 &&
              cell(response, 0, 0).int64_value() == 14 &&
              cell(response, 0, 1).int64_value() == 4 &&
              cell(response, 0, 2).int64_value() == 5,
          "global aggregate handles NULL and COUNT(*)");

  auto empty = unary(AGGREGATE, values({field(INT64, "empty")}));
  add_aggregate(empty, SUM, 0, "sum");
  add_aggregate(empty, COUNT, 0, "count");
  response = run(empty);
  require(response.batch().rows_size() == 1 && cell(response, 0, 0).is_null() &&
              cell(response, 0, 1).int64_value() == 0,
          "empty global SUM and COUNT");
  *empty.add_group_keys() = column(0);
  require(run(empty).batch().rows_size() == 0, "empty grouped aggregate");

  auto nulls = values({field(INT64, "nullable")});
  append(nulls, {null(INT64)});
  append(nulls, {null(INT64)});
  auto null_group = unary(AGGREGATE, nulls);
  *null_group.add_group_keys() = column(0);
  add_aggregate(null_group, COUNT, 0, "count");
  add_aggregate(null_group, SUM, 0, "sum");
  response = run(null_group);
  require(response.batch().rows_size() == 1 && cell(response, 0, 0).is_null() &&
              cell(response, 0, 1).int64_value() == 0 && cell(response, 0, 2).is_null(),
          "NULL grouping is a single group with NULL SUM");
}

void exact_sums_and_legacy() {
  constexpr auto maximum = std::numeric_limits<std::int64_t>::max();
  QueryRequest legacy;
  legacy.set_version(kProtocolVersion);
  legacy.set_query_id(9901);
  legacy.set_aggregate(SUM);
  legacy.add_values(maximum);
  legacy.add_values(1);
  legacy.add_values(-1);
  auto response = run(legacy);
  require(response.has_result() && response.result() == maximum &&
              response.batch().rows_size() == 0,
          "legacy SUM uses exact wide intermediate arithmetic");
  legacy.mutable_values()->RemoveLast();
  require_error(execute_velox_plan(legacy, kDefaultMemoryLimit),
                "legacy final bigint overflow", "overflow");
  legacy.clear_values();
  response = run(legacy);
  require(!response.has_result(), "legacy SUM(empty) is NULL");
  legacy.set_aggregate(COUNT);
  response = run(legacy);
  require(response.has_result() && response.result() == 0, "legacy COUNT(empty)");
  legacy.add_values(-9);
  legacy.add_values(20);
  legacy.set_aggregate(MIN);
  require(run(legacy).result() == -9, "legacy MIN runs through Velox");
  legacy.set_aggregate(MAX);
  require(run(legacy).result() == 20, "legacy MAX runs through Velox");

  auto input = values({field(INT64, "bigint")});
  append(input, {integer(maximum)});
  append(input, {integer(maximum)});
  auto aggregate = unary(AGGREGATE, input);
  auto* sum = add_aggregate(aggregate, SUM, 0, "exact_numeric");
  sum->set_result_type(DECIMAL);
  sum->set_result_scale(0);
  response = run(aggregate);
  require(response.batch().schema(0).type() == DECIMAL &&
              cell(response, 0, 0).type() == DECIMAL &&
              cell(response, 0, 0).decimal_scale() == 0 &&
              cell(response, 0, 0).string_value() == "18446744073709551614",
          "v2 SUM(bigint) preserves exact decimal128 beyond int64");
}

void hash_join_with_duplicate_names() {
  auto left = values({field(INT64, "id"), field(INT64, "value")});
  append(left, {integer(1), integer(10)});
  append(left, {integer(1), integer(30)});
  append(left, {integer(2), integer(40)});
  append(left, {null(INT64), integer(90)});
  auto right = values({field(INT64, "id"), field(INT64, "value")});
  append(right, {integer(1), integer(20)});
  append(right, {integer(1), integer(35)});
  append(right, {integer(3), integer(60)});
  PlanNode join;
  join.set_kind(HASH_JOIN);
  join.set_join_type(LEFT);
  join.add_left_keys(0);
  join.add_right_keys(0);
  *join.add_inputs() = left;
  *join.add_inputs() = right;
  *join.mutable_predicate() = function("gt", {column(3), column(1)});
  auto response = run(join);
  require(rows(response) == std::multiset<std::string>{
              "1|10|1|20|", "1|10|1|35|", "1|30|1|35|",
              "2|40|NULL|NULL|", "NULL|90|NULL|NULL|"},
          "hash join residual/duplicates/NULL/outer semantics");
  require(response.batch().schema(0).name() == "id" &&
              response.batch().schema(2).name() == "id" &&
              response.batch().schema(2).nullable(),
          "physical uniqueness preserves duplicate logical names and outer NULLability");
  join.set_join_type(SEMI);
  require(rows(run(join)) == std::multiset<std::string>{"1|10|", "1|30|"},
          "semi join applies residual without duplicating probe rows");
  join.set_join_type(ANTI);
  require(rows(run(join)) == std::multiset<std::string>{"2|40|", "NULL|90|"},
          "anti join preserves unmatched and NULL-key probe rows");
}

void sort_topn_limit_and_union() {
  auto input = values({field(INT64, "n")});
  for (auto value : {4, 1, 3, 2}) append(input, {integer(value)});
  append(input, {null(INT64)});
  auto sorted = unary(SORT, input);
  sort_key(sorted, 0);
  auto response = run(sorted);
  require(response.batch().rows_size() == 5 && cell(response, 0, 0).int64_value() == 1 &&
              cell(response, 3, 0).int64_value() == 4 && cell(response, 4, 0).is_null(),
          "sort orders all rows and NULLs last");
  auto top = unary(TOP_N, input);
  sort_key(top, 0);
  top.set_offset(1);
  top.set_limit(2);
  response = run(top);
  require(response.batch().rows_size() == 2 && cell(response, 0, 0).int64_value() == 2 &&
              cell(response, 1, 0).int64_value() == 3, "TopN offset and count");
  top.set_limit(0);
  require(run(top).batch().rows_size() == 0, "TopN zero means zero rows");
  auto limited = unary(LIMIT, sorted);
  limited.set_offset(2);
  limited.set_limit(1);
  require(cell(run(limited), 0, 0).int64_value() == 3, "limit offset after sort");
  limited.set_limit(0);
  require(run(limited).batch().rows_size() == 0, "LIMIT zero means zero rows");
  limited.set_limit(1);
  limited.set_offset(100);
  require(run(limited).batch().rows_size() == 0, "LIMIT offset beyond input");

  auto first = values({field(INT64, "first_name")});
  append(first, {integer(1)}); append(first, {integer(2)}); append(first, {null(INT64)});
  auto second = values({field(INT64, "other_name")});
  append(second, {integer(2)}); append(second, {integer(3)}); append(second, {null(INT64)});
  PlanNode set;
  set.set_kind(UNION);
  *set.add_inputs() = first;
  *set.add_inputs() = second;
  set.set_union_all(false);
  response = run(set);
  require(rows(response) == std::multiset<std::string>{"1|", "2|", "3|", "NULL|"},
          "UNION DISTINCT removes repeated values and NULLs");
  require(response.batch().schema(0).name() == "first_name", "UNION retains first logical schema");
  set.set_union_all(true);
  require(run(set).batch().rows_size() == 6, "UNION ALL retains duplicates");
}

void typed_and_nested_list_unnest() {
  auto nested = list_field("nested", list_field("logical_inner",
      field(INT64, "logical_element")));
  auto input = values({field(INT64, "id", false), nested});
  append(input, {integer(10), list({list({integer(1), null(INT64)}), list({integer(2)})})});
  append(input, {integer(20), list({})});
  append(input, {integer(30), null(LIST)});
  auto outer = unary(UNNEST, input);
  outer.set_unnest_column(1);
  auto response = run(outer);
  require(rows(response) == std::multiset<std::string>{"10|[1;NULL;]|", "10|[2;]|"},
          "outer UNNEST replaces one LIST column and skips NULL/empty lists");
  require(response.batch().schema(1).name() == "nested" &&
              response.batch().schema(1).type() == LIST &&
              response.batch().schema(1).children_size() == 1 &&
              response.batch().schema(1).children(0).name() == "logical_element",
          "UNNEST preserves recursive logical field metadata");
  auto inner = unary(UNNEST, outer);
  inner.set_unnest_column(1);
  require(rows(run(inner)) == std::multiset<std::string>{"10|1|", "10|2|", "10|NULL|"},
          "nested UNNEST preserves NULL elements");

  auto empty = unary(UNNEST, values({nested}));
  empty.set_unnest_column(0);
  response = run(empty);
  require(response.batch().rows_size() == 0 && response.batch().schema(0).type() == LIST &&
              response.batch().schema(0).children(0).name() == "logical_element",
          "typed empty UNNEST retains known nested element schema");

  // Legacy senders may name the outer child but omit a deeper LIST child.
  auto partial = nested;
  partial.mutable_children(0)->clear_children();
  auto legacy = values({partial});
  append(legacy, {list({list({integer(8)})})});
  auto inferred = unary(UNNEST, legacy);
  inferred.set_unnest_column(0);
  response = run(inferred);
  require(response.batch().rows_size() == 1 &&
              response.batch().schema(0).children_size() == 1 &&
              cell(response, 0, 0).elements(0).int64_value() == 8,
          "partially typed nested LIST inference is retained after Velox import/export");
}

void independent_windows_and_hidden_columns() {
  auto input = values({field(INT64, "g", false), field(INT64, "v", false)});
  append(input, {integer(1), integer(30)});
  append(input, {integer(2), integer(10)});
  append(input, {integer(1), integer(10)});
  append(input, {integer(2), integer(20)});
  append(input, {integer(1), integer(10)});
  auto plan = unary(WINDOW, input);
  auto* ranked = plan.add_windows();
  ranked->set_function(RANK);
  ranked->set_name("rank_by_group");
  *ranked->add_partition_by() = column(0);
  *ranked->add_order_by()->mutable_expression() = column(1);
  auto* running = plan.add_windows();
  running->set_function(RUNNING_SUM);
  running->set_name("descending_running");
  *running->mutable_argument() = column(1);
  *running->add_partition_by() = column(0);
  auto* descending = running->add_order_by();
  *descending->mutable_expression() = column(1);
  descending->set_descending(true);
  auto* dense = plan.add_windows();
  dense->set_function(DENSE_RANK);
  dense->set_name("global_group_rank");
  auto* by_group = dense->add_order_by();
  *by_group->mutable_expression() = column(0);
  by_group->set_descending(true);
  const auto response = run(plan);
  const std::vector<std::int64_t> rank{3, 1, 1, 2, 1};
  const std::vector<std::int64_t> sum{30, 30, 40, 20, 50};
  const std::vector<std::int64_t> global_rank{2, 1, 2, 1, 2};
  require(response.batch().rows_size() == 5 && response.batch().schema_size() == 5,
          "multiple windows expose no hidden ordinal/key columns");
  for (int row = 0; row < 5; ++row) {
    require(cell(response, row, 0).int64_value() == input.batch().rows(row).values(0).int64_value() &&
                cell(response, row, 1).int64_value() == input.batch().rows(row).values(1).int64_value(),
            "window processing restores original input order");
    require(cell(response, row, 2).int64_value() == rank[row] &&
                cell(response, row, 3).int64_value() == sum[row] &&
                cell(response, row, 4).int64_value() == global_rank[row],
            "independent window partitions/orders and stable running-sum peers");
  }
  require(response.batch().schema(2).name() == "rank_by_group" &&
              response.batch().schema(3).name() == "descending_running" &&
              response.batch().schema(4).name() == "global_group_rank",
          "window logical result names");
  for (unsigned hidden : {2u, 3u}) {
    auto invalid = plan;
    auto* extra = invalid.add_windows();
    extra->set_function(ROW_NUMBER);
    *extra->add_partition_by() = column(hidden);
    require_error(execute_velox_plan(request(invalid), kDefaultMemoryLimit),
                  "window cannot reference hidden or earlier window output", "column index");
  }
}

void failures_cancellation_and_quotas() {
  auto input = values({field(INT64, "value")});
  append(input, {integer(1)});
  auto unsupported = unary(PROJECT, input);
  *unsupported.add_projections() = function("definitely_not_registered", {column(0)});
  auto query = request(unsupported);
  auto failure = execute_velox_plan(query, kDefaultMemoryLimit);
  require_error(failure, "unsupported functions never fall back", "unsupported");
  require(failure.version() == query.version() && failure.query_id() == query.query_id(),
          "error preserves protocol/query identity");
  auto unsupported_node = unary(PLAN_UNSPECIFIED, input);
  require_error(execute_velox_plan(request(unsupported_node), kDefaultMemoryLimit),
                "unsupported plan nodes never fall back", "unsupported");

  auto missing = request(PlanNode{});
  missing.mutable_plan()->set_kind(SCAN);
  missing.mutable_plan()->set_source_id(919);
  require_error(execute_velox_plan(missing, kDefaultMemoryLimit), "missing SCAN source", "missing");
  query = request(input);
  query.set_memory_limit_bytes(65536);
  require_error(execute_velox_plan(query, kDefaultMemoryLimit), "request memory quota", "memory limit");
  query = request(input);
  require_error(execute_velox_plan(query, kDefaultMemoryLimit, [] { return true; }),
                "pre-execution cancellation", "cancelled");

  auto many = values({field(INT64, "value")});
  for (int i = 0; i < 30000; ++i) append(many, {integer(i)});
  auto sorted = unary(SORT, many);
  sort_key(sorted, 0, true);
  auto projected = unary(PROJECT, sorted);
  *projected.add_projections() = function("add", {column(0), literal(integer(1))});
  std::atomic<unsigned> polls{0};
  failure = execute_velox_plan(request(projected), kDefaultMemoryLimit,
      [&] { return polls.fetch_add(1, std::memory_order_relaxed) >= 12; });
  require_error(failure, "cancellation during translation/execution", "cancelled");

  query = request(input);
  query.set_timeout_ms(1);
  failure = execute_velox_plan(query, kDefaultMemoryLimit, [] {
    std::this_thread::sleep_for(std::chrono::milliseconds(2));
    return false;
  });
  require_error(failure, "deadline cancellation", "timeout");

  // A small source expands to more than the 8 MiB protobuf result ceiling.
  // The backend must discard the entire result rather than exposing a prefix.
  auto expanded = values({field(UTF8, "payload", false),
      list_field("repeat", field(INT64, "item", false), false)});
  Value repetitions;
  repetitions.set_type(LIST);
  for (int i = 0; i < 40; ++i) *repetitions.add_elements() = integer(i);
  append(expanded, {text(std::string(256 * 1024, 'x')), repetitions});
  auto unnest = unary(UNNEST, expanded);
  unnest.set_unnest_column(1);
  require_error(execute_velox_plan(request(unnest), kDefaultMemoryLimit),
                "oversized expanded output is rejected without partial rows");
}

}  // namespace

TEST(VeloxExecution, ScanFilterProjectAggregate) {
  ASSERT_NO_THROW(scan_filter_project_aggregate());
}

TEST(VeloxExecution, ExactSumsAndLegacyProtocol) {
  ASSERT_NO_THROW(exact_sums_and_legacy());
}

TEST(VeloxExecution, HashJoinWithDuplicateNames) {
  ASSERT_NO_THROW(hash_join_with_duplicate_names());
}

TEST(VeloxExecution, SortTopNLimitAndUnion) {
  ASSERT_NO_THROW(sort_topn_limit_and_union());
}

TEST(VeloxExecution, TypedAndNestedListUnnest) {
  ASSERT_NO_THROW(typed_and_nested_list_unnest());
}

TEST(VeloxExecution, IndependentWindowsAndHiddenColumns) {
  ASSERT_NO_THROW(independent_windows_and_hidden_columns());
}

TEST(VeloxExecution, FailuresCancellationAndQuotas) {
  ASSERT_NO_THROW(failures_cancellation_and_quotas());
}
