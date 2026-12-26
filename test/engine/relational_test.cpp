// SPDX-License-Identifier: MIT
#include "dugres/engine.hpp"

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <iostream>
#include <limits>
#include <map>
#include <optional>
#include <random>
#include <set>
#include <stdexcept>
#include <string>
#include <thread>
#include <tuple>
#include <vector>

namespace {
using namespace dugres;
void require(bool ok, const std::string& message) { if (!ok) throw std::runtime_error(message); }
Value iv(std::int64_t n) { Value v; v.set_type(INT64); v.set_int64_value(n); return v; }
Value fv(double n) { Value v; v.set_type(FLOAT64); v.set_float64_value(n); return v; }
Value dv(std::int64_t n, int scale) { Value v; v.set_type(DECIMAL); v.set_decimal_unscaled(n); v.set_decimal_scale(scale); return v; }
Value wide_decimal(const std::string& s, int scale = 0) { Value v; v.set_type(DECIMAL); v.set_string_value(s); v.set_decimal_scale(scale); return v; }
Value sv(const std::string& s) { Value v; v.set_type(UTF8); v.set_string_value(s); return v; }
Value bv(bool b) { Value v; v.set_type(BOOL); v.set_bool_value(b); return v; }
Value nv(Type t = INT64) { Value v; v.set_type(t); v.set_is_null(true); return v; }
Expr col(unsigned i) { Expr e; e.set_kind(COLUMN); e.set_column_index(i); return e; }
Expr lit(Value v) { Expr e; e.set_kind(LITERAL); *e.mutable_literal() = std::move(v); return e; }
Expr fn(const std::string& name, std::initializer_list<Expr> args) { Expr e; e.set_kind(CALL); e.set_function(name); for (const auto& x : args) *e.add_args() = x; return e; }
PlanNode values(std::initializer_list<Type> types) {
  PlanNode p; p.set_kind(VALUES);
  for (auto t : types) { auto* f = p.mutable_batch()->add_schema(); f->set_type(t); f->set_nullable(true); }
  return p;
}
void row(PlanNode& p, std::initializer_list<Value> cells) { auto* r = p.mutable_batch()->add_rows(); for (const auto& v : cells) *r->add_values() = v; }
void row(PlanNode& p, const std::vector<Value>& cells) { auto* r = p.mutable_batch()->add_rows(); for (const auto& v : cells) *r->add_values() = v; }
PlanNode unary(PlanKind kind, const PlanNode& input) { PlanNode p; p.set_kind(kind); *p.add_inputs() = input; return p; }
void key(PlanNode& p, unsigned i, bool descending = false, bool nulls_first = false) { auto* k = p.add_order_by(); *k->mutable_expression() = col(i); k->set_descending(descending); k->set_nulls_first(nulls_first); }
AggregateCall* aggregate(PlanNode& p, Aggregate kind, unsigned i = 0, bool distinct = false) { auto* a = p.add_aggregates(); a->set_function(kind); *a->mutable_argument() = col(i); a->set_distinct(distinct); return a; }
QueryRequest request(const PlanNode& p) { QueryRequest q; q.set_version(kRelationalProtocolVersion); q.set_query_id(9182); *q.mutable_plan() = p; return q; }
QueryResponse run(const PlanNode& p) {
  auto q = request(p); auto r = evaluate(q, kDefaultMemoryLimit);
  require(r.version() == kRelationalProtocolVersion && r.query_id() == q.query_id(), "relational response identity");
  require(r.error().empty(), "execution error: " + r.error());
  require(r.stats().output_rows() == static_cast<std::uint64_t>(r.batch().rows_size()), "output row statistics");
  require(r.stats().peak_memory_bytes() <= kDefaultMemoryLimit, "peak memory exceeds cap");
  return r;
}
const Value& at(const QueryResponse& r, int i, int j) { return r.batch().rows(i).values(j); }
void error(const PlanNode& p, const std::string& fragment) { auto r = evaluate(request(p), kDefaultMemoryLimit); require(r.error().find(fragment) != std::string::npos, "expected error containing " + fragment + ", got: " + r.error()); require(r.batch().rows_size() == 0, "error leaked partial result"); require(r.error().find("Stack trace:") == std::string::npos && r.error().find("File: ") == std::string::npos, "protocol error exposed engine source or stack details"); }

void expression_tests() {
  auto input = values({INT64, BOOL, UTF8});
  row(input, {iv(3), bv(true), sv("Aé")}); row(input, {nv(), nv(BOOL), sv("abc")}); row(input, {iv(8), bv(false), sv("B")});
  auto filter = unary(FILTER, input); *filter.mutable_predicate() = fn("and", {fn("gt", {col(0), lit(iv(2))}), col(1)});
  auto project = unary(PROJECT, filter);
  *project.add_projections() = fn("mul", {col(0), lit(iv(4))});
  *project.add_projections() = fn("length", {col(2)});
  *project.add_projections() = fn("lower", {col(2)});
  auto r = run(project); require(r.batch().rows_size() == 1 && at(r, 0, 0).int64_value() == 12, "filter/project");
  require(at(r, 0, 1).int64_value() == 2 && at(r, 0, 2).string_value() == "aé", "UTF8 length and ASCII lower");
  auto logic = unary(PROJECT, input);
  *logic.add_projections() = fn("and", {lit(nv(BOOL)), lit(bv(false))});
  *logic.add_projections() = fn("or", {lit(nv(BOOL)), lit(bv(true))});
  *logic.add_projections() = fn("not", {lit(nv(BOOL))});
  *logic.add_projections() = fn("eq", {col(0), lit(nv())});
  *logic.add_projections() = fn("coalesce", {col(0), lit(iv(9)), fn("div", {lit(iv(1)), lit(iv(0))})});
  r = run(logic);
  require(!at(r, 0, 0).is_null() && !at(r, 0, 0).bool_value(), "NULL AND false");
  require(at(r, 0, 1).bool_value() && at(r, 0, 2).is_null() && at(r, 0, 3).is_null(), "three valued logic");
  require(at(r, 1, 4).int64_value() == 9, "COALESCE must evaluate lazily");
  auto bad = unary(PROJECT, input); *bad.add_projections() = fn("add", {lit(iv(std::numeric_limits<std::int64_t>::max())), lit(iv(1))}); error(bad, "overflow");
  *bad.mutable_projections(0) = fn("neg", {lit(iv(std::numeric_limits<std::int64_t>::min()))}); error(bad, "overflow");
  *bad.mutable_projections(0) = fn("div", {lit(iv(std::numeric_limits<std::int64_t>::min())), lit(iv(-1))}); error(bad, "overflow");
  *bad.mutable_projections(0) = fn("div", {col(0), lit(iv(0))}); error(bad, "division by zero");
  *bad.mutable_projections(0) = fn("add", {lit(fv(std::numeric_limits<double>::max())), lit(fv(std::numeric_limits<double>::max()))}); error(bad, "overflow");
  *bad.mutable_projections(0) = fn("mul", {lit(fv(std::numeric_limits<double>::max())), lit(fv(2))}); error(bad, "overflow");
  *bad.mutable_projections(0) = fn("div", {lit(fv(std::numeric_limits<double>::max())), lit(fv(0.5))}); error(bad, "overflow");
  *bad.mutable_projections(0) = fn("div", {lit(fv(1)), lit(fv(0))}); error(bad, "division by zero");
  *bad.mutable_projections(0) = fn("mod", {lit(fv(1)), lit(fv(0))}); error(bad, "division by zero");
  auto ieee = unary(PROJECT, input);
  *ieee.add_projections() = fn("add", {lit(fv(std::numeric_limits<double>::infinity())), lit(fv(1))});
  *ieee.add_projections() = fn("sub", {lit(fv(-std::numeric_limits<double>::infinity())), lit(fv(1))});
  *ieee.add_projections() = fn("mul", {lit(fv(std::numeric_limits<double>::infinity())), lit(fv(0))});
  *ieee.add_projections() = fn("div", {lit(fv(std::numeric_limits<double>::quiet_NaN())), lit(fv(2))});
  *ieee.add_projections() = fn("mod", {lit(fv(std::numeric_limits<double>::infinity())), lit(fv(2))});
  r = run(ieee);
  require(at(r, 0, 0).float64_value() == std::numeric_limits<double>::infinity() &&
          at(r, 0, 1).float64_value() == -std::numeric_limits<double>::infinity(),
          "explicit IEEE infinities remain valid operands");
  require(std::isnan(at(r, 0, 2).float64_value()) && std::isnan(at(r, 0, 3).float64_value()) &&
          std::isnan(at(r, 0, 4).float64_value()), "IEEE NaN results remain valid");
  auto empty = values({INT64}); auto invalid = unary(PROJECT, empty); *invalid.add_projections() = fn("add", {col(0), lit(sv("x"))}); error(invalid, "numeric");
  invalid = unary(PROJECT, empty); *invalid.add_projections() = col(1); error(invalid, "column index");
  invalid = unary(FILTER, empty); *invalid.mutable_predicate() = col(0); error(invalid, "BOOL");
  auto large = values({INT64});
  for (int i = 0; i < 3079; ++i) row(large, {i % 7 ? iv(i) : nv()});
  auto selected = unary(FILTER, large); *selected.mutable_predicate() = fn("and", {fn("gt", {col(0), lit(iv(1000))}), fn("lt", {col(0), lit(iv(2000))})});
  auto transformed = unary(PROJECT, selected); *transformed.add_projections() = fn("add", {col(0), lit(iv(5))});
  auto actual = run(transformed); int position = 0;
  for (int i = 1001; i < 2000; ++i) if (i % 7) require(at(actual, position++, 0).int64_value() == i + 5, "vector evaluation across1024-row boundaries");
  require(actual.batch().rows_size() == position, "vector filter selection cardinality");
  int polls = 0; auto cancelled = evaluate(request(large), kDefaultMemoryLimit, [&] { return ++polls >= 5; });
  require(cancelled.error() == "query cancelled" && cancelled.batch().rows_size() == 0 && polls >= 5, "mid-batch cancellation discards results");
}

void decimal_tests() {
  auto input = values({DECIMAL}); input.mutable_batch()->mutable_schema(0)->set_decimal_scale(2); row(input, {dv(123, 2)}); row(input, {dv(-7, 2)});
  auto project = unary(PROJECT, input);
  *project.add_projections() = fn("add", {col(0), lit(dv(5, 1))});
  *project.add_projections() = fn("mul", {col(0), lit(dv(2, 1))});
  *project.add_projections() = fn("div", {col(0), lit(iv(2))});
  *project.add_projections() = fn("lt", {lit(dv(9007199254740992LL, 0)), lit(iv(9007199254740993LL))});
  auto r = run(project);
  require(at(r, 0, 0).decimal_unscaled() == 173 && at(r, 0, 0).decimal_scale() == 2, "decimal scale alignment");
  require(at(r, 0, 1).decimal_unscaled() == 246 && at(r, 0, 1).decimal_scale() == 3, "decimal multiplication");
  require(at(r, 0, 2).decimal_unscaled() == 615000 && at(r, 0, 2).decimal_scale() == 6, "decimal division scale");
  require(at(r, 0, 3).bool_value(), "exact integer/decimal comparison above double precision");
  auto agg = unary(AGGREGATE, input); aggregate(agg, SUM); auto* a = aggregate(agg, AVG); a->set_result_type(DECIMAL); a->set_result_scale(3);
  r = run(agg); require(at(r, 0, 0).decimal_unscaled() == 116 && at(r, 0, 1).decimal_unscaled() == 580, "decimal SUM/AVG");
  auto bad = unary(PROJECT, input); *bad.add_projections() = fn("add", {lit(wide_decimal("99999999999999999999999999999999999999")), lit(dv(1, 0))}); error(bad, "overflow");
  auto large = values({INT64}); row(large, {iv(std::numeric_limits<std::int64_t>::max())}); row(large, {iv(std::numeric_limits<std::int64_t>::max())});
  auto wide_sum = unary(AGGREGATE, large); auto* wide_call = aggregate(wide_sum, SUM); wide_call->set_result_type(DECIMAL);
  r = run(wide_sum); require(at(r, 0, 0).string_value() == "18446744073709551614", "SUM bigint returns exact decimal128");
  auto wider_project = unary(PROJECT, wide_sum); *wider_project.add_projections() = fn("gt", {col(0), lit(dv(std::numeric_limits<std::int64_t>::max(), 0))});
  *wider_project.add_projections() = fn("sub", {col(0), lit(dv(std::numeric_limits<std::int64_t>::max(), 0))});
  r = run(wider_project); require(at(r, 0, 0).bool_value() && at(r, 0, 1).decimal_unscaled() == std::numeric_limits<std::int64_t>::max(), "decimal128 result remains usable in expression");
  input.mutable_batch()->mutable_rows(0)->mutable_values(0)->set_decimal_scale(3); error(input, "scale");
}

void aggregate_tests() {
  auto input = values({INT64, INT64}); row(input, {iv(1), iv(3)}); row(input, {iv(1), iv(3)}); row(input, {iv(1), nv()}); row(input, {nv(), iv(-2)}); row(input, {nv(), nv()});
  auto agg = unary(AGGREGATE, input); *agg.add_group_keys() = col(0);
  aggregate(agg, COUNT, 1); aggregate(agg, SUM, 1, true); aggregate(agg, AVG, 1); auto* c = aggregate(agg, COUNT); c->set_count_star(true); c->clear_argument();
  auto r = run(agg); require(r.batch().rows_size() == 2, "NULL grouping combines NULL keys");
  require(at(r, 0, 1).int64_value() == 2 && at(r, 0, 2).int64_value() == 3 && at(r, 0, 3).float64_value() == 3 && at(r, 0, 4).int64_value() == 3, "DISTINCT and NULL aggregates");
  auto empty = unary(AGGREGATE, values({INT64})); aggregate(empty, SUM); aggregate(empty, COUNT); aggregate(empty, AVG);
  r = run(empty); require(r.batch().rows_size() == 1 && at(r, 0, 0).is_null() && at(r, 0, 1).int64_value() == 0 && at(r, 0, 2).is_null(), "empty global aggregate");
  *empty.add_group_keys() = col(0); require(run(empty).batch().rows_size() == 0, "empty grouped aggregate");
  auto limits = values({INT64}); row(limits, {iv(std::numeric_limits<std::int64_t>::max())}); row(limits, {iv(1)}); row(limits, {iv(-1)});
  auto sum = unary(AGGREGATE, limits); aggregate(sum, SUM); require(at(run(sum), 0, 0).int64_value() == std::numeric_limits<std::int64_t>::max(), "wide aggregate accumulator");
  sum.mutable_inputs(0)->mutable_batch()->mutable_rows()->RemoveLast(); error(sum, "overflow");
  std::mt19937 random(771);
  for (int trial = 0; trial < 40; ++trial) {
    auto data = values({INT64, INT64});
    struct Expected { int count = 0; int rows = 0; std::int64_t sum = 0; std::int64_t min = 0; std::int64_t max = 0; std::set<std::int64_t> distinct; };
    std::map<std::optional<std::int64_t>, Expected> expected;
    for (unsigned i = 0, n = random() % 500; i < n; ++i) {
      const bool kn = random() % 5 == 0, vn = random() % 4 == 0;
      const std::int64_t k = random() % 9, v = static_cast<int>(random() % 2001) - 1000;
      row(data, {kn ? nv() : iv(k), vn ? nv() : iv(v)}); auto& e = expected[kn ? std::nullopt : std::optional<std::int64_t>(k)]; ++e.rows;
      if (!vn) { if (!e.count) e.min = e.max = v; ++e.count; e.sum += v; e.min = std::min(e.min, v); e.max = std::max(e.max, v); e.distinct.insert(v); }
    }
    auto plan = unary(AGGREGATE, data); *plan.add_group_keys() = col(0); aggregate(plan, COUNT, 1); aggregate(plan, SUM, 1); aggregate(plan, MIN, 1); aggregate(plan, MAX, 1); aggregate(plan, AVG, 1); aggregate(plan, COUNT, 1, true);
    auto result = run(plan); require(result.batch().rows_size() == static_cast<int>(expected.size()), "group differential cardinality");
    for (const auto& output : result.batch().rows()) {
      const auto& keyv = output.values(0); auto k = keyv.is_null() ? std::nullopt : std::optional<std::int64_t>(keyv.int64_value()); const auto& e = expected.at(k);
      require(output.values(1).int64_value() == e.count && output.values(6).int64_value() == static_cast<std::int64_t>(e.distinct.size()), "group differential COUNT");
      if (e.count) { require(output.values(2).int64_value() == e.sum && output.values(3).int64_value() == e.min && output.values(4).int64_value() == e.max, "group differential SUM/MIN/MAX"); require(std::fabs(output.values(5).float64_value() - static_cast<double>(e.sum) / e.count) < 1e-10, "group differential AVG"); }
      else require(output.values(2).is_null() && output.values(3).is_null() && output.values(4).is_null() && output.values(5).is_null(), "all NULL aggregate group");
    }
  }
}

std::string row_key(const Row& row) { std::string s; for (const auto& v : row.values()) s += v.is_null() ? "N," : std::to_string(v.int64_value()) + ","; return s; }
std::string row_key(const std::vector<Value>& row) { Row r; for (const auto& v : row) *r.add_values() = v; return row_key(r); }
void join_tests() {
  std::mt19937 random(419);
  for (int trial = 0; trial < 18; ++trial) {
    auto left = values({INT64, INT64}), right = values({INT64, INT64});
    std::vector<std::vector<Value>> ls, rs;
    for (int i = 0, n = random() % 14; i < n; ++i) { ls.push_back({random() % 4 ? iv(random() % 4) : nv(), iv(i)}); row(left, ls.back()); }
    for (int i = 0, n = random() % 14; i < n; ++i) { rs.push_back({random() % 4 ? iv(random() % 4) : nv(), iv(i)}); row(right, rs.back()); }
    for (auto type : {INNER, LEFT, RIGHT, FULL, SEMI, ANTI}) {
      PlanNode join; join.set_kind(HASH_JOIN); *join.add_inputs() = left; *join.add_inputs() = right; join.add_left_keys(0); join.add_right_keys(0); join.set_join_type(type);
      *join.mutable_predicate() = fn("ge", {col(3), col(1)});
      std::multiset<std::string> expected; std::vector<bool> matched(rs.size(), false);
      for (const auto& l : ls) {
        bool found = false;
        for (std::size_t j = 0; j < rs.size(); ++j) {
          const auto& rr = rs[j]; if (l[0].is_null() || rr[0].is_null() || l[0].int64_value() != rr[0].int64_value() || rr[1].int64_value() < l[1].int64_value()) continue;
          found = true; matched[j] = true;
          if (type != SEMI && type != ANTI) expected.insert(row_key({l[0], l[1], rr[0], rr[1]}));
        }
        if (found && type == SEMI) expected.insert(row_key(l));
        if (!found && type == ANTI) expected.insert(row_key(l));
        if (!found && (type == LEFT || type == FULL)) expected.insert(row_key({l[0], l[1], nv(), nv()}));
      }
      if (type == RIGHT || type == FULL) for (std::size_t j = 0; j < rs.size(); ++j) if (!matched[j]) expected.insert(row_key({nv(), nv(), rs[j][0], rs[j][1]}));
      auto result = run(join); std::multiset<std::string> actual; for (const auto& output : result.batch().rows()) actual.insert(row_key(output)); require(actual == expected, "join differential multiset including residual/null/outer rows");
    }
  }
  auto l = values({UTF8}); row(l, {sv("same")}); auto rr = values({UTF8}); row(rr, {sv("same")}); row(rr, {sv("other")});
  PlanNode join; join.set_kind(HASH_JOIN); *join.add_inputs() = l; *join.add_inputs() = rr; join.add_left_keys(0); join.add_right_keys(0); require(run(join).batch().rows_size() == 1, "typed UTF8 hash join");
}

void order_window_tests() {
  auto input = values({INT64, INT64}); row(input, {iv(1), iv(3)}); row(input, {iv(1), iv(1)}); row(input, {iv(1), iv(1)}); row(input, {iv(2), nv()}); row(input, {iv(2), iv(8)});
  auto sort = unary(SORT, input); key(sort, 1, true, true); auto r = run(sort); require(at(r, 0, 1).is_null() && at(r, 1, 1).int64_value() == 8 && at(r, 4, 1).int64_value() == 1, "sort descending NULLS FIRST");
  auto top = unary(TOP_N, input); key(top, 1); top.set_limit(2); top.set_offset(1); r = run(top); require(r.batch().rows_size() == 2 && at(r, 0, 1).int64_value() == 1 && at(r, 1, 1).int64_value() == 3, "TOP N offset");
  auto limit = unary(LIMIT, input); limit.set_limit(std::numeric_limits<std::uint64_t>::max()); limit.set_offset(std::numeric_limits<std::uint64_t>::max()); require(run(limit).batch().rows_size() == 0, "LIMIT offset cannot overflow"); limit.set_offset(0); limit.set_limit(0); require(run(limit).batch().rows_size() == 0, "LIMIT zero");
  auto window = unary(WINDOW, input);
  for (auto function : {ROW_NUMBER, RANK, DENSE_RANK, RUNNING_SUM}) { auto* w = window.add_windows(); w->set_function(function); *w->add_partition_by() = col(0); auto* k = w->add_order_by(); *k->mutable_expression() = col(1); *w->mutable_argument() = col(1); }
  r = run(window);
  require(at(r, 0, 2).int64_value() == 3 && at(r, 0, 3).int64_value() == 3 && at(r, 0, 4).int64_value() == 2 && at(r, 0, 5).int64_value() == 5, "window ordering rank and ROWS running sum");
  require(at(r, 1, 2).int64_value() == 1 && at(r, 2, 2).int64_value() == 2 && at(r, 1, 3).int64_value() == 1 && at(r, 2, 3).int64_value() == 1, "window stable ties");
  require(at(r, 3, 5).int64_value() == 8 && at(r, 4, 5).int64_value() == 8, "running SUM ignores NULL");
  auto only_null = values({INT64}); row(only_null, {nv()}); auto w = unary(WINDOW, only_null); auto* call = w.add_windows(); call->set_function(RUNNING_SUM); *call->mutable_argument() = col(0); require(at(run(w), 0, 1).is_null(), "all NULL running sum");
  // Differential stable sort against the standard library, including NULL and ties.
  std::mt19937 random(912);
  for (int trial = 0; trial < 20; ++trial) {
    auto data = values({INT64, INT64}); std::vector<std::pair<std::optional<int>, int>> expected;
    for (int i = 0; i < 100; ++i) { auto k = random() % 5 ? std::optional<int>(random() % 11) : std::nullopt; expected.push_back({k, i}); row(data, {k ? iv(*k) : nv(), iv(i)}); }
    const bool desc = trial % 2, null_first = trial % 3 == 0;
    std::stable_sort(expected.begin(), expected.end(), [&](const auto& a, const auto& b) { if (!a.first || !b.first) return !a.first && b.first ? null_first : a.first && !b.first ? !null_first : false; return desc ? *a.first > *b.first : *a.first < *b.first; });
    auto p = unary(SORT, data); key(p, 0, desc, null_first); auto output = run(p); for (int i = 0; i < 100; ++i) require(at(output, i, 1).int64_value() == expected[i].second, "stable sort differential");
  }
}

void union_source_resource_tests() {
  auto a = values({INT64}); row(a, {iv(1)}); row(a, {nv()}); auto b = a; row(b, {iv(2)});
  PlanNode u; u.set_kind(UNION); *u.add_inputs() = a; *u.add_inputs() = b; require(run(u).batch().rows_size() == 3, "UNION DISTINCT including NULL"); u.set_union_all(true); require(run(u).batch().rows_size() == 5, "UNION ALL");
  auto list = values({INT64, LIST}); Value items; items.set_type(LIST); *items.add_elements() = iv(3); *items.add_elements() = nv(); row(list, {iv(1), items}); row(list, {iv(2), nv(LIST)});
  auto unnest = unary(UNNEST, list); unnest.set_unnest_column(1); auto r = run(unnest); require(r.batch().rows_size() == 2 && at(r, 0, 1).int64_value() == 3 && at(r, 1, 1).is_null(), "UNNEST LIST values");
  PlanNode scan; scan.set_kind(SCAN); scan.set_source_id(77); auto q = request(scan); auto* source = q.add_sources(); source->set_source_id(77); *source->mutable_batch() = a.batch(); r = evaluate(q, kDefaultMemoryLimit); require(r.error().empty() && r.batch().rows_size() == 2, "snapshot source scan"); q.mutable_plan()->set_source_id(9); require(!evaluate(q, kDefaultMemoryLimit).error().empty(), "missing source must fail");
  q = request(a); q.set_memory_limit_bytes(1); r = evaluate(q, kDefaultMemoryLimit); require(!r.error().empty(), "query memory quota"); q.set_memory_limit_bytes(std::numeric_limits<std::uint64_t>::max()); require(!evaluate(q, 1).error().empty(), "daemon memory limit wins");
  q = request(a); r = evaluate(q, kDefaultMemoryLimit, [] { return true; }); require(r.error().find("cancelled") != std::string::npos, "immediate cancellation");
  q.set_timeout_ms(1); r = evaluate(q, kDefaultMemoryLimit, [] { std::this_thread::sleep_for(std::chrono::milliseconds(2)); return false; }); require(r.error().find("timeout") != std::string::npos, "deadline enforcement");
  auto many = values({INT64}); for (int i = 0; i < 100; ++i) row(many, {iv(i)});
  PlanNode cross; cross.set_kind(HASH_JOIN); *cross.add_inputs() = many; *cross.add_inputs() = many;
  q = request(cross); q.set_memory_limit_bytes(300000); r = evaluate(q, kDefaultMemoryLimit); require(r.error().find("memory limit") != std::string::npos && r.stats().peak_memory_bytes() <= q.memory_limit_bytes(), "join expansion bounded by quota: " + r.error()); require(r.stats().spilled_bytes() == 0, "disabled spill must not be claimed");
  q.set_allow_spill(true); r = evaluate(q, kDefaultMemoryLimit);
  if (engine_backend() == "Velox")
    require(r.error().find("configured restricted spill directory") != std::string::npos,
            "spill request without server configuration must fail explicitly: " + r.error());
  else
    require(r.error().find("memory limit") != std::string::npos, "reference quota remains enforced");
  require(r.stats().spilled_bytes() == 0 && r.batch().rows_size() == 0,
          "unconfigured spill must not report writes or partial results");
  auto zero_columns = values({}); row(zero_columns, std::vector<Value>{}); row(zero_columns, std::vector<Value>{}); row(zero_columns, std::vector<Value>{});
  auto zero_count = unary(AGGREGATE, zero_columns); auto* count_star = aggregate(zero_count, COUNT); count_star->set_count_star(true); count_star->clear_argument();
  require(at(run(zero_count), 0, 0).int64_value() == 3, "COUNT(*) preserves zero-column source row count");
  auto wide_string = values({UTF8}); row(wide_string, {sv(std::string(10000, 'x'))});
  auto multiplicity = values({INT64}); for (int i = 0; i < 900; ++i) row(multiplicity, {iv(i)});
  PlanNode oversized; oversized.set_kind(HASH_JOIN); *oversized.add_inputs() = wide_string; *oversized.add_inputs() = multiplicity;
  error(oversized, "frame limit");
  auto too_wide = unary(PROJECT, a); Expr many_args; many_args.set_kind(CALL); many_args.set_function("coalesce");
  for (int i = 0; i < 65; ++i) *many_args.add_args() = lit(iv(i)); *too_wide.add_projections() = many_args;
  error(too_wide, "complexity");
  auto malformed = a; malformed.mutable_batch()->mutable_rows(0)->mutable_values(0)->set_type(UTF8); error(malformed, "schema");
  malformed = a; malformed.mutable_batch()->mutable_schema(0)->set_nullable(false); error(malformed, "non-nullable");
}
}  // namespace

int main() {
  try { expression_tests(); decimal_tests(); aggregate_tests(); join_tests(); order_window_tests(); union_source_resource_tests(); std::cout << "Typed relational execution and differential tests passed\n"; return 0; }
  catch (const std::exception& e) { std::cerr << "Relational test failed: " << e.what() << '\n'; return 1; }
}
