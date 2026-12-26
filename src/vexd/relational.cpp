// SPDX-License-Identifier: MIT
#include "dugres/engine.hpp"

#include <algorithm>
#include <bit>
#include <chrono>
#include <cmath>
#include <cctype>
#include <cstdint>
#include <cstring>
#include <limits>
#include <iterator>
#include <memory>
#include <numeric>
#include <stdexcept>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <vector>

namespace dugres {
namespace {
using Clock = std::chrono::steady_clock;
using Cells = std::vector<Value>;
using Fields = std::vector<Field>;

[[noreturn]] void fail(const std::string& text) { throw std::runtime_error(text); }
Value null_value(Type type) { Value v; v.set_type(type); v.set_is_null(true); return v; }
Value integer(std::int64_t x) { Value v; v.set_type(INT64); v.set_int64_value(x); return v; }
Value real(double x) { Value v; v.set_type(FLOAT64); v.set_float64_value(x); return v; }
Value boolean(bool x) { Value v; v.set_type(BOOL); v.set_bool_value(x); return v; }
Value text_value(std::string x) { Value v; v.set_type(UTF8); v.set_string_value(std::move(x)); return v; }
std::string int128_text(__int128 x) {
  if (!x) return "0";
  const bool negative = x < 0;
  unsigned __int128 magnitude = negative ? static_cast<unsigned __int128>(-(x + 1)) + 1 : static_cast<unsigned __int128>(x);
  std::string out; while (magnitude) { out.push_back('0' + magnitude % 10); magnitude /= 10; }
  if (negative) out.push_back('-'); std::reverse(out.begin(), out.end()); return out;
}
__int128 decimal_number(const Value& v) {
  if (v.string_value().empty()) return v.decimal_unscaled();
  const auto& s = v.string_value(); std::size_t pos = s[0] == '-' ? 1 : 0;
  if (pos == s.size() || s.size() - pos > 38 || (s[pos] == '0' && s.size() - pos > 1) || (pos && s.substr(pos) == "0")) fail("invalid decimal128 unscaled text");
  __int128 x = 0;
  for (; pos < s.size(); ++pos) { if (s[pos] < '0' || s[pos] > '9') fail("invalid decimal128 unscaled text"); x = x * 10 + s[pos] - '0'; }
  return s[0] == '-' ? -x : x;
}
Value decimal(__int128 x, int scale) {
  Value v; v.set_type(DECIMAL); v.set_decimal_scale(scale);
  const auto text = int128_text(x); const auto digits = text.size() - (x < 0 ? 1 : 0);
  if (digits > 38) fail("decimal128 precision overflow");
  if (x >= std::numeric_limits<std::int64_t>::min() && x <= std::numeric_limits<std::int64_t>::max()) v.set_decimal_unscaled(static_cast<std::int64_t>(x));
  else v.set_string_value(text);
  return v;
}
bool numeric(Type t) { return t == INT64 || t == FLOAT64 || t == DECIMAL; }
std::int64_t narrow(__int128 x) {
  if (x < std::numeric_limits<std::int64_t>::min() || x > std::numeric_limits<std::int64_t>::max()) fail("signed integer overflow");
  return static_cast<std::int64_t>(x);
}
__int128 power10(int n) {
  if (n < 0 || n > 18) fail("decimal scale must be between 0 and 18");
  __int128 x = 1; while (n--) x *= 10; return x;
}
__int128 wide_power10(int n) {
  if (n < 0 || n > 36) fail("decimal scale expansion overflow");
  __int128 value = 1; while (n--) value *= 10; return value;
}
__int128 multiply128(__int128 a, __int128 b) { __int128 x; if (__builtin_mul_overflow(a, b, &x)) fail("decimal overflow"); return x; }
std::uint64_t cell_bytes(const Value& v) {
  std::uint64_t n = sizeof(Value) * 2 + v.string_value().size() * 2 + 32;
  for (const auto& x : v.elements()) n += cell_bytes(x);
  return n;
}

struct Context {
  const QueryRequest& request;
  std::function<bool()> cancelled;
  Clock::time_point started = Clock::now();
  std::uint64_t limit, used = 0, peak = 0, input_rows = 0, steps = 0, nodes = 0;
  Context(const QueryRequest& r, std::uint64_t cap, const std::function<bool()>& c)
      : request(r), cancelled(c), limit(r.memory_limit_bytes() ? std::min(cap, r.memory_limit_bytes()) : cap) {
    reserve(static_cast<std::uint64_t>(r.SpaceUsedLong()) + r.ByteSizeLong() + 65536);
    check();
  }
  void reserve(std::uint64_t bytes) {
    if (bytes > limit || used > limit - bytes) fail("reference evaluator memory limit exceeded; this evaluator has no spill path");
    used += bytes; peak = std::max(peak, used);
  }
  void release(std::uint64_t bytes) { used -= bytes; }
  void check() {
    if (cancelled && cancelled()) fail("query cancelled");
    if (request.timeout_ms() && std::chrono::duration_cast<std::chrono::milliseconds>(Clock::now() - started).count() >= static_cast<std::int64_t>(std::min<std::uint64_t>(request.timeout_ms(), std::numeric_limits<std::int64_t>::max()))) fail("query timeout exceeded");
  }
  void step() { if ((++steps & 255) == 0) check(); }
};
struct Lease {
  Context& ctx; std::uint64_t bytes;
  Lease(Context& c, std::uint64_t n) : ctx(c), bytes(n) { ctx.reserve(n); }
  ~Lease() { ctx.release(bytes); }
  Lease(const Lease&) = delete;
};
// Every operator retains data in column vectors. RowView is a zero-copy view
// for operators such as joins and window ranking that need several columns.
struct ColumnBatch {
  struct CellIterator {
    using iterator_category = std::input_iterator_tag;
    using value_type = Value; using difference_type = std::ptrdiff_t;
    using pointer = const Value*; using reference = const Value&;
    const ColumnBatch* table; std::size_t row, column;
    const Value& operator*() const { return table->columns[column][row]; }
    CellIterator& operator++() { ++column; return *this; }
    CellIterator operator++(int) { auto old = *this; ++*this; return old; }
    bool operator==(const CellIterator& other) const { return table == other.table && row == other.row && column == other.column; }
  };
  struct RowView {
    ColumnBatch* table; std::size_t index;
    std::size_t size() const { return table->columns.size(); }
    const Value& operator[](std::size_t i) const { return table->columns[i][index]; }
    Value& operator[](std::size_t i) { return table->columns[i][index]; }
    const Value& at(std::size_t i) const { return table->columns.at(i).at(index); }
    CellIterator begin() const { return {table, index, 0}; }
    CellIterator end() const { return {table, index, size()}; }
    operator Cells() const { return Cells(begin(), end()); }
  };
  struct RowIterator {
    ColumnBatch* table; std::size_t index;
    RowView operator*() const { return {table, index}; }
    RowIterator& operator++() { ++index; return *this; }
    bool operator==(const RowIterator& other) const { return table == other.table && index == other.index; }
  };
  struct RowRange {
    ColumnBatch* table; std::size_t count = 0;
    std::size_t size() const { return count; }
    RowView operator[](std::size_t i) const { return {table, i}; }
    RowIterator begin() const { return {table, 0}; }
    RowIterator end() const { return {table, count}; }
  };
  Context& ctx; Fields fields; std::vector<std::vector<Value>> columns;
  RowRange rows{this}; std::uint64_t bytes = 0;
  ColumnBatch(Context& c, Fields f) : ctx(c), fields(std::move(f)), columns(fields.size()) {
    std::uint64_t n = sizeof(ColumnBatch) + fields.size() * (sizeof(Field) * 2 + sizeof(std::vector<Value>) * 2);
    for (const auto& field : fields) n += field.name().size() * 2 + 32;
    ctx.reserve(n); bytes += n;
  }
  ~ColumnBatch() { ctx.release(bytes); }
  void add(Cells row) {
    ctx.step(); if (row.size() != columns.size()) fail("internal column width mismatch");
    std::uint64_t n = sizeof(Cells) * 2 + 64;
    for (const auto& v : row) n += cell_bytes(v);
    ctx.reserve(n); bytes += n;
    for (std::size_t i = 0; i < row.size(); ++i) columns[i].push_back(std::move(row[i]));
    ++rows.count;
  }
};
using Table = ColumnBatch;
using TablePtr = std::unique_ptr<Table>;

void validate_value(const Value& v, const Field* field = nullptr, int depth = 0) {
  if (depth > 32) fail("LIST nesting limit exceeded");
  if (v.type() < INT64 || v.type() > LIST) fail("invalid value type");
  if (field && v.type() != field->type()) fail("value type does not match schema");
  if (field && v.is_null() && !field->nullable()) fail("NULL in non-nullable field");
  if (v.type() == DECIMAL) {
    power10(v.decimal_scale()); decimal_number(v);
    if (field && v.decimal_scale() != field->decimal_scale()) fail("decimal value scale does not match schema");
  }
  if (v.type() != LIST && !v.elements().empty()) fail("elements on non-LIST value");
  for (const auto& e : v.elements()) validate_value(e, nullptr, depth + 1);
}
Fields read_fields(const google::protobuf::RepeatedPtrField<Field>& schema) {
  Fields f(schema.begin(), schema.end());
  if (f.size() > 4096) fail("column limit exceeded");
  for (const auto& field : f) {
    if (field.type() < INT64 || field.type() > LIST) fail("invalid schema type");
    if (field.type() == DECIMAL) power10(field.decimal_scale());
  }
  return f;
}
TablePtr load(Context& ctx, const RowBatch& batch) {
  auto out = std::make_unique<Table>(ctx, read_fields(batch.schema()));
  for (const auto& row : batch.rows()) {
    if (row.values_size() != static_cast<int>(out->fields.size())) fail("row width does not match schema");
    for (int i = 0; i < row.values_size(); ++i) validate_value(row.values(i), &out->fields[i]);
    out->add(Cells(row.values().begin(), row.values().end()));
  }
  ctx.input_rows += out->rows.size();
  return out;
}

long double number(const Value& v) {
  if (v.type() == INT64) return v.int64_value();
  if (v.type() == FLOAT64) return v.float64_value();
  if (v.type() == DECIMAL) return static_cast<long double>(decimal_number(v)) / static_cast<long double>(power10(v.decimal_scale()));
  fail("numeric argument required");
}
int compare(const Value& a, const Value& b) {
  if (a.is_null() || b.is_null()) fail("internal comparison of NULL");
  if (numeric(a.type()) && numeric(b.type())) {
    if (a.type() != FLOAT64 && b.type() != FLOAT64) {
      const int as = a.type() == DECIMAL ? a.decimal_scale() : 0;
      const int bs = b.type() == DECIMAL ? b.decimal_scale() : 0;
      const int scale = std::max(as, bs);
      const __int128 ai = a.type() == DECIMAL ? decimal_number(a) : a.int64_value();
      const __int128 bi = b.type() == DECIMAL ? decimal_number(b) : b.int64_value();
      if ((ai < 0) != (bi < 0)) return ai < 0 ? -1 : 1;
      auto av = int128_text(ai < 0 ? -ai : ai), bv = int128_text(bi < 0 ? -bi : bi);
      av.append(scale - as, '0'); bv.append(scale - bs, '0'); if (!ai) av = "0"; if (!bi) bv = "0";
      const int cmp = av.size() == bv.size() ? av.compare(bv) : av.size() > bv.size() ? 1 : -1;
      return ai < 0 ? -cmp : cmp;
    }
    const long double av = number(a), bv = number(b);
    if (std::isnan(av)) return std::isnan(bv) ? 0 : 1;
    if (std::isnan(bv)) return -1;
    return (av > bv) - (av < bv);
  }
  if (a.type() != b.type()) fail("incompatible comparison types");
  if (a.type() == UTF8) return a.string_value().compare(b.string_value());
  if (a.type() == BOOL) return static_cast<int>(a.bool_value()) - static_cast<int>(b.bool_value());
  if (a.type() == LIST) {
    const int count = std::min(a.elements_size(), b.elements_size());
    for (int i = 0; i < count; ++i) {
      const auto& x = a.elements(i); const auto& y = b.elements(i);
      if (x.is_null() || y.is_null()) { if (x.is_null() != y.is_null()) return x.is_null() ? 1 : -1; }
      else { const int cmp = compare(x, y); if (cmp) return cmp; }
    }
    return (a.elements_size() > b.elements_size()) - (a.elements_size() < b.elements_size());
  }
  fail("unsupported comparison type");
}
std::string function_name(std::string x) {
  for (char& c : x) c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
  if (x == "=" || x == "equal") return "eq";
  if (x == "!=" || x == "<>" || x == "not_equal") return "ne";
  if (x == "<") return "lt"; if (x == "<=") return "le";
  if (x == ">") return "gt"; if (x == ">=") return "ge";
  if (x == "+") return "add"; if (x == "-") return "sub";
  if (x == "*") return "mul"; if (x == "/") return "div";
  if (x == "%") return "mod";
  return x;
}
Field infer(const Expr& expr, const Fields& fields, int depth = 0) {
  if (depth > 64 || expr.args_size() > 64) fail("expression complexity limit exceeded");
  Field out; out.set_nullable(true);
  if (expr.kind() == COLUMN) {
    if (expr.column_index() >= fields.size()) fail("column index out of range");
    out = fields[expr.column_index()];
  } else if (expr.kind() == LITERAL) {
    if (!expr.has_literal()) fail("literal value missing");
    validate_value(expr.literal()); out.set_type(expr.literal().type());
    out.set_decimal_scale(expr.literal().decimal_scale()); out.set_nullable(expr.literal().is_null());
  } else if (expr.kind() == CALL) {
    const std::string fn = function_name(expr.function());
    std::vector<Field> args;
    for (const auto& arg : expr.args()) args.push_back(infer(arg, fields, depth + 1));
    const auto arity = [&](std::size_t n) { if (args.size() != n) fail("wrong argument count for " + fn); };
    const auto all = [&](Type t) { for (const auto& a : args) if (a.type() != t) fail("wrong argument type for " + fn); };
    if (fn == "eq" || fn == "ne" || fn == "lt" || fn == "le" || fn == "gt" || fn == "ge") {
      arity(2); if (args[0].type() != args[1].type() && !(numeric(args[0].type()) && numeric(args[1].type()))) fail("incompatible comparison types"); out.set_type(BOOL);
    } else if (fn == "and" || fn == "or") { arity(2); all(BOOL); out.set_type(BOOL); }
    else if (fn == "not") { arity(1); all(BOOL); out.set_type(BOOL); }
    else if (fn == "is_null" || fn == "is_not_null") { arity(1); out.set_type(BOOL); out.set_nullable(false); }
    else if (fn == "coalesce") {
      if (args.empty()) fail("coalesce needs an argument"); out = args[0]; out.set_nullable(true);
      for (const auto& arg : args) if (arg.type() != out.type() || (out.type() == DECIMAL && arg.decimal_scale() != out.decimal_scale())) fail("coalesce argument types differ");
    } else if (fn == "lower" || fn == "upper" || fn == "length") { arity(1); all(UTF8); out.set_type(fn == "length" ? INT64 : UTF8); }
    else if (fn == "concat") { if (args.empty()) fail("concat needs arguments"); all(UTF8); out.set_type(UTF8); }
    else if (fn == "cast") {
      arity(1); if (expr.result_type() < INT64 || expr.result_type() > BOOL) fail("cast target must be INT64, FLOAT64, UTF8 or BOOL");
      if (expr.result_type() != UTF8 && !numeric(args[0].type()) && args[0].type() != BOOL) fail("unsupported cast source"); out.set_type(expr.result_type());
    } else if (fn == "neg" || fn == "abs" || fn == "add" || fn == "sub" || fn == "mul" || fn == "div" || fn == "mod") {
      arity(fn == "neg" || fn == "abs" ? 1 : 2);
      for (const auto& arg : args) if (!numeric(arg.type())) fail("arithmetic needs numeric arguments");
      Type t = args[0].type(); int scale = args[0].decimal_scale();
      for (const auto& arg : args) { if (arg.type() == FLOAT64) t = FLOAT64; else if (t != FLOAT64 && arg.type() == DECIMAL) t = DECIMAL; scale = std::max(scale, arg.decimal_scale()); }
      if (t == DECIMAL && args.size() == 2 && fn == "mul") scale = args[0].decimal_scale() + args[1].decimal_scale();
      if (t == DECIMAL && fn == "div") scale = std::max(scale, 6);
      if (t == DECIMAL) power10(scale); out.set_type(t); out.set_decimal_scale(t == DECIMAL ? scale : 0);
    } else fail("unsupported expression function: " + fn);
  } else fail("invalid expression kind");
  if (expr.result_type() != TYPE_UNSPECIFIED && expr.result_type() != out.type()) fail("expression result type mismatch");
  return out;
}

Value cast_value(const Value& v, Type target) {
  if (v.is_null()) return null_value(target);
  if (v.type() == target) return v;
  if (target == UTF8) {
    if (v.type() == BOOL) return text_value(v.bool_value() ? "true" : "false");
    if (v.type() == INT64) return text_value(std::to_string(v.int64_value()));
    if (v.type() == FLOAT64) return text_value(std::to_string(v.float64_value()));
    if (v.type() == DECIMAL) {
      const auto x = decimal_number(v); const bool neg = x < 0;
      std::string s = int128_text(neg ? -x : x); const int scale = v.decimal_scale();
      if (scale) { if (s.size() <= static_cast<std::size_t>(scale)) s.insert(0, scale + 1 - s.size(), '0'); s.insert(s.size() - scale, 1, '.'); }
      return text_value((neg ? "-" : "") + s);
    }
  }
  const long double x = v.type() == BOOL ? v.bool_value() : number(v);
  if (target == FLOAT64) return real(static_cast<double>(x));
  if (target == BOOL) return boolean(x != 0);
  if (target == INT64) {
    if (!std::isfinite(x) || x < static_cast<long double>(std::numeric_limits<std::int64_t>::min()) || x > static_cast<long double>(std::numeric_limits<std::int64_t>::max())) fail("cast integer overflow");
    return integer(static_cast<std::int64_t>(x));
  }
  fail("unsupported cast");
}
Value apply_function(Context& ctx, const std::string& fn, const Field& result, const std::vector<Value>& args) {
  if (fn == "is_null") return boolean(args[0].is_null());
  if (fn == "is_not_null") return boolean(!args[0].is_null());
  if (fn == "coalesce") { for (const auto& v : args) if (!v.is_null()) return v; return null_value(result.type()); }
  if (fn == "and" || fn == "or") {
    for (const auto& v : args) if (!v.is_null() && v.bool_value() == (fn == "or")) return boolean(fn == "or");
    for (const auto& v : args) if (v.is_null()) return null_value(BOOL);
    return boolean(fn == "and");
  }
  for (const auto& v : args) if (v.is_null()) { auto vnull = null_value(result.type()); vnull.set_decimal_scale(result.decimal_scale()); return vnull; }
  if (fn == "not") return boolean(!args[0].bool_value());
  if (fn == "eq" || fn == "ne" || fn == "lt" || fn == "le" || fn == "gt" || fn == "ge") {
    const int cmp = compare(args[0], args[1]);
    return boolean(fn == "eq" ? cmp == 0 : fn == "ne" ? cmp != 0 : fn == "lt" ? cmp < 0 : fn == "le" ? cmp <= 0 : fn == "gt" ? cmp > 0 : cmp >= 0);
  }
  if (fn == "cast") return cast_value(args[0], result.type());
  if (fn == "length") {
    // UTF8 length counts code points, rejecting invalid continuation structure.
    std::int64_t n = 0; const auto& s = args[0].string_value();
    for (std::size_t i = 0; i < s.size();) {
      const unsigned char c = s[i]; const int bytes = c < 0x80 ? 1 : (c >= 0xc2 && c <= 0xdf) ? 2 : (c >= 0xe0 && c <= 0xef) ? 3 : (c >= 0xf0 && c <= 0xf4) ? 4 : 0;
      if (!bytes || i + bytes > s.size()) fail("invalid UTF8");
      for (int j = 1; j < bytes; ++j) if ((static_cast<unsigned char>(s[i + j]) & 0xc0) != 0x80) fail("invalid UTF8");
      if (bytes == 3 && ((c == 0xe0 && static_cast<unsigned char>(s[i + 1]) < 0xa0) || (c == 0xed && static_cast<unsigned char>(s[i + 1]) >= 0xa0))) fail("invalid UTF8");
      if (bytes == 4 && ((c == 0xf0 && static_cast<unsigned char>(s[i + 1]) < 0x90) || (c == 0xf4 && static_cast<unsigned char>(s[i + 1]) >= 0x90))) fail("invalid UTF8");
      i += bytes; ++n;
    }
    return integer(n);
  }
  if (fn == "lower" || fn == "upper") {
    std::string s = args[0].string_value();
    for (char& c : s) { const unsigned char x = c; if (x < 128) c = fn == "lower" ? static_cast<char>(std::tolower(x)) : static_cast<char>(std::toupper(x)); }
    return text_value(std::move(s));
  }
  if (fn == "concat") {
    std::uint64_t size = 0; for (const auto& v : args) size += v.string_value().size();
    Lease scratch(ctx, size * 2 + 32); std::string s; s.reserve(size); for (const auto& v : args) s += v.string_value(); return text_value(std::move(s));
  }
  if (result.type() == FLOAT64) {
    const double a = static_cast<double>(number(args[0])); const double b = args.size() == 2 ? static_cast<double>(number(args[1])) : 0;
    if ((fn == "div" || fn == "mod") && b == 0) fail("division by zero");
    const double v = fn == "neg" ? -a : fn == "abs" ? std::fabs(a) : fn == "add" ? a + b : fn == "sub" ? a - b : fn == "mul" ? a * b : fn == "div" ? a / b : std::fmod(a, b);
    if (std::isinf(v) && std::isfinite(a) && (args.size() == 1 || std::isfinite(b))) fail("floating point overflow");
    return real(v);
  }
  const auto unscaled = [](const Value& v) -> __int128 { return v.type() == DECIMAL ? decimal_number(v) : v.int64_value(); };
  const int as = args[0].type() == DECIMAL ? args[0].decimal_scale() : 0;
  const int bs = args.size() == 2 && args[1].type() == DECIMAL ? args[1].decimal_scale() : 0;
  const int scale = result.decimal_scale();
  __int128 a = unscaled(args[0]), b = args.size() == 2 ? unscaled(args[1]) : 0, value = 0;
  if (fn == "neg") value = -a;
  else if (fn == "abs") value = a < 0 ? -a : a;
  else if (fn == "mul") value = multiply128(a, b);
  else if (fn == "div") {
    if (!b) fail("division by zero");
    const int shift = scale + bs - as;
    if (shift >= 0) a = multiply128(a, wide_power10(shift)); else b = multiply128(b, wide_power10(-shift));
    value = a / b;
  } else {
    a = multiply128(a, power10(scale - as)); b = multiply128(b, power10(scale - bs));
    if (fn == "add") { if (__builtin_add_overflow(a, b, &value)) fail("decimal overflow"); }
    else if (fn == "sub") { if (__builtin_sub_overflow(a, b, &value)) fail("decimal overflow"); }
    else { if (!b) fail("division by zero"); value = a % b; }
  }
  return result.type() == DECIMAL ? decimal(value, scale) : integer(narrow(value));
}
template<class RowLike>
Value eval(Context& ctx, const Expr& expr, const RowLike& row, const Fields& fields, int depth = 0) {
  ctx.step(); if (depth > 64) fail("expression nesting limit exceeded");
  if (expr.kind() == COLUMN) return row.at(expr.column_index());
  if (expr.kind() == LITERAL) return expr.literal();
  const auto fn = function_name(expr.function());
  const auto result = infer(expr, fields);
  if (fn == "coalesce") {
    for (const auto& e : expr.args()) { auto v = eval(ctx, e, row, fields, depth + 1); if (!v.is_null()) return v; }
    auto v = null_value(result.type()); v.set_decimal_scale(result.decimal_scale()); return v;
  }
  // Account simultaneous argument copies, including LIST/string payloads.
  std::vector<Value> args; std::vector<std::unique_ptr<Lease>> leases;
  for (const auto& e : expr.args()) {
    Value v = eval(ctx, e, row, fields, depth + 1);
    leases.push_back(std::make_unique<Lease>(ctx, cell_bytes(v)));
    args.push_back(std::move(v));
  }
  return apply_function(ctx, fn, result, args);
}
// A bounded vector of expression results with reservations made before growth.
struct EvaluatedVector {
  Context& ctx; std::vector<Value> values; std::uint64_t bytes = 0;
  explicit EvaluatedVector(Context& c) : ctx(c) {}
  ~EvaluatedVector() { ctx.release(bytes); }
  void append(Value v) { const auto n = cell_bytes(v); ctx.reserve(n); bytes += n; values.push_back(std::move(v)); }
};
std::unique_ptr<EvaluatedVector> eval_vector(Context& ctx, const Expr& expr, const Table& in,
                                           std::size_t start, std::size_t count, int depth = 0) {
  ctx.check(); if (depth > 64) fail("expression nesting limit exceeded");
  auto out = std::make_unique<EvaluatedVector>(ctx);
  if (expr.kind() == COLUMN) {
    for (std::size_t i = 0; i < count; ++i) out->append(in.columns.at(expr.column_index())[start + i]);
    return out;
  }
  if (expr.kind() == LITERAL) { for (std::size_t i = 0; i < count; ++i) out->append(expr.literal()); return out; }
  const auto fn = function_name(expr.function()); const auto result = infer(expr, in.fields);
  if (fn == "coalesce") {
    // COALESCE must only evaluate the selected arms for each lane.
    for (std::size_t i = 0; i < count; ++i) out->append(eval(ctx, expr, in.rows[start + i], in.fields));
    return out;
  }
  std::vector<std::unique_ptr<EvaluatedVector>> inputs;
  for (const auto& arg : expr.args()) inputs.push_back(eval_vector(ctx, arg, in, start, count, depth + 1));
  for (std::size_t i = 0; i < count; ++i) {
    ctx.step(); std::uint64_t scratch = 0; for (const auto& input : inputs) scratch += cell_bytes(input->values[i]);
    Lease scratch_memory(ctx, scratch); std::vector<Value> args; for (const auto& input : inputs) args.push_back(input->values[i]);
    out->append(apply_function(ctx, fn, result, args));
  }
  return out;
}

void append_key(std::string& out, const Value& v) {
  out.push_back(static_cast<char>(v.type())); out.push_back(v.is_null());
  if (v.is_null()) return;
  auto append = [&](const auto& x) { out.append(reinterpret_cast<const char*>(&x), sizeof(x)); };
  if (v.type() == INT64) { auto x = v.int64_value(); append(x); }
  else if (v.type() == FLOAT64) { double x = v.float64_value(); if (x == 0) x = 0; const std::uint64_t bits = std::isnan(x) ? 0x7ff8000000000000ULL : std::bit_cast<std::uint64_t>(x); append(bits); }
  else if (v.type() == DECIMAL) { auto x = decimal_number(v); auto scale = v.decimal_scale(); append(x); append(scale); }
  else if (v.type() == BOOL) out.push_back(v.bool_value());
  else if (v.type() == UTF8) { const std::uint64_t n = v.string_value().size(); append(n); out += v.string_value(); }
  else { const std::uint64_t n = v.elements_size(); append(n); for (const auto& e : v.elements()) append_key(out, e); }
}
std::string key_of(const Cells& cells) { std::string key; for (const auto& v : cells) append_key(key, v); return key; }
Fields use_schema(Fields inferred, const PlanNode& plan) {
  if (inferred.size() > 4096) fail("column limit exceeded");
  if (!plan.output_schema().empty()) {
    auto given = read_fields(plan.output_schema());
    if (given.size() != inferred.size()) fail("output schema width mismatch");
    for (std::size_t i = 0; i < given.size(); ++i) {
      if (given[i].type() != inferred[i].type() || (given[i].type() == DECIMAL && given[i].decimal_scale() != inferred[i].decimal_scale())) fail("output schema type mismatch");
      if (!given[i].nullable() && inferred[i].nullable()) fail("output schema excludes possible NULL");
    }
    return given;
  }
  return inferred;
}
Cells null_row(const Fields& fields) { Cells out; for (const auto& f : fields) { auto v = null_value(f.type()); v.set_decimal_scale(f.decimal_scale()); out.push_back(std::move(v)); } return out; }
struct SortRow { Cells keys; std::size_t index; };
std::vector<std::size_t> ordered(Context& ctx, const Table& in, const google::protobuf::RepeatedPtrField<SortKey>& keys, const std::vector<std::size_t>* subset = nullptr) {
  for (const auto& key : keys) infer(key.expression(), in.fields);
  const std::size_t count = subset ? subset->size() : in.rows.size();
  Lease index_memory(ctx, count * (sizeof(SortRow) + sizeof(std::size_t) * 3 + 32));
  std::vector<SortRow> order; order.reserve(count);
  std::vector<std::unique_ptr<Lease>> leases; leases.reserve(count);
  for (std::size_t i = 0; i < count; ++i) {
    const auto index = subset ? (*subset)[i] : i; Cells values;
    std::uint64_t bytes = 0;
    for (const auto& key : keys) { auto value = eval(ctx, key.expression(), in.rows[index], in.fields); bytes += cell_bytes(value); values.push_back(std::move(value)); }
    leases.push_back(std::make_unique<Lease>(ctx, bytes)); order.push_back({std::move(values), index});
  }
  std::stable_sort(order.begin(), order.end(), [&](const auto& a, const auto& b) {
    ctx.step();
    for (int i = 0; i < keys.size(); ++i) {
      const auto& x = a.keys[i]; const auto& y = b.keys[i];
      if (x.is_null() || y.is_null()) { if (x.is_null() != y.is_null()) return x.is_null() == keys.Get(i).nulls_first(); }
      else { const int cmp = compare(x, y); if (cmp) return keys.Get(i).descending() ? cmp > 0 : cmp < 0; }
    }
    return false;
  });
  std::vector<std::size_t> indices; indices.reserve(count); for (const auto& item : order) indices.push_back(item.index); return indices;
}

struct AggregateState {
  std::uint64_t count = 0;
  __int128 sum = 0;
  long double floating_sum = 0;
  Value extremum;
  std::unordered_set<std::string> distinct;
};
Field aggregate_field(const AggregateCall& call, const Fields& fields) {
  if (call.function() < SUM || call.function() > AVG) fail("unsupported relational aggregate");
  if (call.count_star() && (call.function() != COUNT || call.distinct())) fail("COUNT(*) cannot be DISTINCT or another aggregate");
  Field argument;
  if (!call.count_star()) { if (!call.has_argument()) fail("aggregate argument missing"); argument = infer(call.argument(), fields); }
  if ((call.function() == SUM || call.function() == AVG) && !numeric(argument.type())) fail("SUM and AVG require numeric arguments");
  Field out; out.set_name(call.name()); out.set_nullable(call.function() != COUNT);
  out.set_type(call.function() == COUNT ? INT64 : call.function() == AVG ? FLOAT64 : argument.type());
  out.set_decimal_scale(out.type() == DECIMAL ? argument.decimal_scale() : 0);
  if (call.result_type() != TYPE_UNSPECIFIED) {
    const Type requested = call.result_type();
    if (requested != out.type() && !((call.function() == SUM || call.function() == AVG) && numeric(requested))) fail("aggregate result type mismatch");
    out.set_type(requested); out.set_decimal_scale(requested == DECIMAL ? call.result_scale() : 0);
    if (requested == DECIMAL) power10(call.result_scale());
  }
  return out;
}
void accumulate(Context& ctx, AggregateState& state, const AggregateCall& call, const Value& value, std::uint64_t& extra_bytes) {
  if (!call.count_star() && value.is_null()) return;
  if (call.distinct()) {
    const std::string key = key_of(Cells{value});
    if (state.distinct.contains(key)) return;
    const auto n = key.size() * 2 + 128; ctx.reserve(n); extra_bytes += n;
    state.distinct.insert(key);
  }
  if (state.count == static_cast<std::uint64_t>(std::numeric_limits<std::int64_t>::max())) fail("COUNT overflow");
  ++state.count;
  if (call.function() == SUM || call.function() == AVG) {
    if (value.type() == FLOAT64) {
      const long double old = state.floating_sum; state.floating_sum += value.float64_value();
      if (std::isinf(state.floating_sum) && std::isfinite(old) && std::isfinite(value.float64_value())) fail("floating point aggregate overflow");
    } else {
      __int128 result; const __int128 n = value.type() == DECIMAL ? decimal_number(value) : value.int64_value();
      if (__builtin_add_overflow(state.sum, n, &result)) fail("aggregate accumulator overflow"); state.sum = result;
    }
  } else if (call.function() == MIN || call.function() == MAX) {
    if (state.count == 1 || (call.function() == MIN ? compare(value, state.extremum) < 0 : compare(value, state.extremum) > 0)) state.extremum = value;
  }
}
Value finish_aggregate(const AggregateState& state, const AggregateCall& call, const Field& arg, const Field& out) {
  if (call.function() == COUNT) return integer(state.count);
  if (!state.count) { auto v = null_value(out.type()); v.set_decimal_scale(out.decimal_scale()); return v; }
  if (call.function() == MIN || call.function() == MAX) return state.extremum;
  if (out.type() == FLOAT64) {
    long double x = arg.type() == FLOAT64 ? state.floating_sum : static_cast<long double>(state.sum) / (arg.type() == DECIMAL ? static_cast<long double>(power10(arg.decimal_scale())) : 1);
    if (call.function() == AVG) x /= state.count;
    if (std::isfinite(x) && std::fabs(x) > std::numeric_limits<double>::max()) fail("floating point aggregate overflow");
    return real(static_cast<double>(x));
  }
  if (arg.type() == FLOAT64) {
    long double x = state.floating_sum; if (call.function() == AVG) x /= state.count;
    if (out.type() == DECIMAL) x *= static_cast<long double>(power10(out.decimal_scale()));
    if (!std::isfinite(x) || x < static_cast<long double>(std::numeric_limits<std::int64_t>::min()) || x > static_cast<long double>(std::numeric_limits<std::int64_t>::max())) fail("aggregate result overflow");
    return out.type() == DECIMAL ? decimal(static_cast<std::int64_t>(x), out.decimal_scale()) : integer(static_cast<std::int64_t>(x));
  }
  __int128 sum = state.sum;
  const int from_scale = arg.type() == DECIMAL ? arg.decimal_scale() : 0;
  const int to_scale = out.type() == DECIMAL ? out.decimal_scale() : 0;
  if (to_scale >= from_scale) sum = multiply128(sum, power10(to_scale - from_scale));
  else sum /= power10(from_scale - to_scale);
  if (call.function() == AVG) sum /= state.count;
  return out.type() == DECIMAL ? decimal(sum, to_scale) : integer(narrow(sum));
}

void validate_expression_shape(Context& ctx, const Expr& expr, std::size_t& count, int depth = 0) {
  ctx.step();
  if (++count > 65536 || depth > 64 || expr.args_size() > 64) fail("expression complexity limit exceeded");
  for (const auto& arg : expr.args()) validate_expression_shape(ctx, arg, count, depth + 1);
}
void validate_plan_shape(Context& ctx, const PlanNode& plan, std::size_t& nodes, std::size_t& expressions, int depth = 0) {
  ctx.step();
  if (++nodes > 4096 || depth > 64) fail("plan complexity limit exceeded");
  if (plan.projections_size() > 4096 || plan.group_keys_size() > 4096 || plan.aggregates_size() > 4096 ||
      plan.order_by_size() > 4096 || plan.left_keys_size() > 4096 || plan.right_keys_size() > 4096 ||
      plan.windows_size() > 4096 || plan.output_schema_size() > 4096) fail("operator width limit exceeded");
  const auto expression = [&](const Expr& expr) { validate_expression_shape(ctx, expr, expressions); };
  if (plan.has_predicate()) expression(plan.predicate());
  for (const auto& e : plan.projections()) expression(e);
  for (const auto& e : plan.group_keys()) expression(e);
  for (const auto& a : plan.aggregates()) if (a.has_argument()) expression(a.argument());
  for (const auto& k : plan.order_by()) expression(k.expression());
  for (const auto& w : plan.windows()) {
    if (w.partition_by_size() > 4096 || w.order_by_size() > 4096) fail("window width limit exceeded");
    if (w.has_argument()) expression(w.argument());
    for (const auto& e : w.partition_by()) expression(e);
    for (const auto& k : w.order_by()) expression(k.expression());
  }
  for (const auto& input : plan.inputs()) validate_plan_shape(ctx, input, nodes, expressions, depth + 1);
}

TablePtr execute(Context& ctx, const PlanNode& node, int depth = 0) {
  ctx.check();
  if (depth > 64 || ++ctx.nodes > 4096) fail("plan complexity limit exceeded");
  const auto arity = [&](int expected) { if (node.inputs_size() != expected) fail("wrong input count for plan node"); };
  if (node.kind() == VALUES || node.kind() == SCAN) {
    arity(0); const RowBatch* batch = &node.batch();
    if (node.kind() == SCAN) {
      batch = nullptr;
      for (const auto& source : ctx.request.sources()) if (source.source_id() == node.source_id()) { if (batch) fail("duplicate source identifier"); batch = &source.batch(); }
      if (!batch) fail("scan source not provided");
    }
    auto out = load(ctx, *batch); out->fields = use_schema(std::move(out->fields), node); return out;
  }
  if (node.kind() == UNION) {
    if (node.inputs_size() < 2) fail("UNION needs at least two inputs");
    auto first = execute(ctx, node.inputs(0), depth + 1);
    auto out = std::make_unique<Table>(ctx, first->fields);
    std::unordered_set<std::string> seen; std::uint64_t extra = 0;
    struct Release { Context& c; std::uint64_t& n; ~Release() { c.release(n); } } release{ctx, extra};
    auto append = [&](const Table& input) {
      if (input.fields.size() != out->fields.size()) fail("UNION column counts differ");
      for (std::size_t i = 0; i < out->fields.size(); ++i) {
        if (input.fields[i].type() != out->fields[i].type() || (out->fields[i].type() == DECIMAL && input.fields[i].decimal_scale() != out->fields[i].decimal_scale())) fail("UNION column types differ");
        if (input.fields[i].nullable()) out->fields[i].set_nullable(true);
      }
      for (const auto& row : input.rows) {
        if (!node.union_all()) {
          auto key = key_of(row); if (seen.contains(key)) continue;
          const auto bytes = key.size() * 2 + 128; ctx.reserve(bytes); extra += bytes; seen.insert(std::move(key));
        }
        out->add(row);
      }
    };
    append(*first); first.reset();
    for (int i = 1; i < node.inputs_size(); ++i) { auto input = execute(ctx, node.inputs(i), depth + 1); append(*input); }
    out->fields = use_schema(std::move(out->fields), node); return out;
  }
  if (node.kind() == HASH_JOIN) {
    arity(2);
    if (node.join_type() < INNER || node.join_type() > ANTI) fail("invalid join type");
    auto left = execute(ctx, node.inputs(0), depth + 1); auto right = execute(ctx, node.inputs(1), depth + 1);
    if (node.left_keys_size() != node.right_keys_size()) fail("join key counts differ");
    for (int i = 0; i < node.left_keys_size(); ++i) {
      const auto a = node.left_keys(i), b = node.right_keys(i);
      if (a >= left->fields.size() || b >= right->fields.size()) fail("join key index out of range");
      if (left->fields[a].type() != right->fields[b].type() || (left->fields[a].type() == DECIMAL && left->fields[a].decimal_scale() != right->fields[b].decimal_scale())) fail("join key types differ; explicit cast required");
    }
    Fields joined = left->fields; joined.insert(joined.end(), right->fields.begin(), right->fields.end());
    if (node.has_predicate() && infer(node.predicate(), joined).type() != BOOL) fail("join predicate must be BOOL");
    Fields schema = joined;
    if (node.join_type() == SEMI || node.join_type() == ANTI) schema = left->fields;
    else {
      if (node.join_type() == RIGHT || node.join_type() == FULL) for (std::size_t i = 0; i < left->fields.size(); ++i) schema[i].set_nullable(true);
      if (node.join_type() == LEFT || node.join_type() == FULL) for (std::size_t i = left->fields.size(); i < schema.size(); ++i) schema[i].set_nullable(true);
    }
    auto out = std::make_unique<Table>(ctx, use_schema(std::move(schema), node));
    std::unordered_map<std::string, std::vector<std::size_t>> hash;
    std::uint64_t extra = right->rows.size() * 2 + 64; ctx.reserve(extra);
    struct Release { Context& c; std::uint64_t& n; ~Release() { c.release(n); } } release{ctx, extra};
    std::vector<bool> matched(right->rows.size(), false);
    const auto key = [&](const auto& row, const auto& keys, bool& has_null) {
      Cells cells; for (auto index : keys) { if (row[index].is_null()) has_null = true; cells.push_back(row[index]); } return key_of(cells);
    };
    for (std::size_t i = 0; i < right->rows.size(); ++i) {
      ctx.step(); bool has_null = false; auto k = key(right->rows[i], node.right_keys(), has_null); if (has_null) continue;
      const auto bytes = k.size() * 2 + 192 + sizeof(std::size_t) * 2; ctx.reserve(bytes); extra += bytes; hash[std::move(k)].push_back(i);
    }
    const auto left_null = null_row(left->fields), right_null = null_row(right->fields);
    for (const auto& row : left->rows) {
      ctx.step(); bool has_null = false; const auto k = key(row, node.left_keys(), has_null); bool found = false;
      auto entry = hash.find(k);
      if (!has_null && entry != hash.end()) for (const auto index : entry->second) {
        Cells combined = row; combined.insert(combined.end(), right->rows[index].begin(), right->rows[index].end());
        if (node.has_predicate()) { const auto predicate = eval(ctx, node.predicate(), combined, joined); if (predicate.is_null() || !predicate.bool_value()) continue; }
        found = true; matched[index] = true;
        if (node.join_type() == SEMI) { out->add(row); break; }
        if (node.join_type() != ANTI) out->add(std::move(combined));
      }
      if (!found && (node.join_type() == LEFT || node.join_type() == FULL)) { Cells combined = row; combined.insert(combined.end(), right_null.begin(), right_null.end()); out->add(std::move(combined)); }
      if (!found && node.join_type() == ANTI) out->add(row);
    }
    if (node.join_type() == RIGHT || node.join_type() == FULL) for (std::size_t i = 0; i < right->rows.size(); ++i) if (!matched[i]) { Cells combined = left_null; combined.insert(combined.end(), right->rows[i].begin(), right->rows[i].end()); out->add(std::move(combined)); }
    return out;
  }
  arity(1); auto in = execute(ctx, node.inputs(0), depth + 1);
  if (node.kind() == FILTER) {
    if (!node.has_predicate() || infer(node.predicate(), in->fields).type() != BOOL) fail("filter predicate must be BOOL");
    auto out = std::make_unique<Table>(ctx, use_schema(in->fields, node));
    constexpr std::size_t batch_size = 1024;
    for (std::size_t start = 0; start < in->rows.size(); start += batch_size) {
      const auto count = std::min(batch_size, in->rows.size() - start);
      auto predicate = eval_vector(ctx, node.predicate(), *in, start, count);
      for (std::size_t i = 0; i < count; ++i) { const auto& v = predicate->values[i]; if (!v.is_null() && v.bool_value()) out->add(in->rows[start + i]); }
    }
    return out;
  }
  if (node.kind() == PROJECT) {
    Fields fields;
    for (const auto& expr : node.projections()) fields.push_back(infer(expr, in->fields));
    auto out = std::make_unique<Table>(ctx, use_schema(std::move(fields), node));
    constexpr std::size_t batch_size = 1024;
    for (std::size_t start = 0; start < in->rows.size(); start += batch_size) {
      const auto count = std::min(batch_size, in->rows.size() - start);
      std::vector<std::unique_ptr<EvaluatedVector>> projected;
      for (const auto& expr : node.projections()) projected.push_back(eval_vector(ctx, expr, *in, start, count));
      for (std::size_t i = 0; i < count; ++i) { Cells result; for (const auto& column : projected) result.push_back(column->values[i]); out->add(std::move(result)); }
    }
    return out;
  }
  if (node.kind() == LIMIT || node.kind() == SORT || node.kind() == TOP_N) {
    auto out = std::make_unique<Table>(ctx, use_schema(in->fields, node));
    auto indices = node.kind() == LIMIT ? std::vector<std::size_t>() : ordered(ctx, *in, node.order_by());
    Lease index_memory(ctx, indices.size() * sizeof(std::size_t) * 2);
    const auto count = in->rows.size(); const auto start = std::min<std::uint64_t>(node.offset(), count);
    const auto available = count - start;
    const auto take = node.kind() == SORT ? available : std::min<std::uint64_t>(node.limit(), available);
    for (std::size_t i = 0; i < take; ++i) out->add(in->rows[node.kind() == LIMIT ? start + i : indices[start + i]]);
    return out;
  }
  if (node.kind() == AGGREGATE) {
    Fields fields, args;
    for (const auto& expr : node.group_keys()) fields.push_back(infer(expr, in->fields));
    for (const auto& call : node.aggregates()) { fields.push_back(aggregate_field(call, in->fields)); args.push_back(call.count_star() ? Field{} : infer(call.argument(), in->fields)); }
    auto out = std::make_unique<Table>(ctx, use_schema(std::move(fields), node));
    struct Group { Cells keys; std::vector<AggregateState> states; };
    std::vector<Group> groups; std::unordered_map<std::string, std::size_t> lookup; std::uint64_t extra = 0;
    struct Release { Context& c; std::uint64_t& n; ~Release() { c.release(n); } } release{ctx, extra};
    const auto get_group = [&](Cells keys) -> Group& {
      auto key = key_of(keys); auto it = lookup.find(key); if (it != lookup.end()) return groups[it->second];
      std::uint64_t bytes = sizeof(Group) * 2 + node.aggregates_size() * (sizeof(AggregateState) * 2 + 64) + key.size() * 2 + 192;
      for (const auto& v : keys) bytes += cell_bytes(v); ctx.reserve(bytes); extra += bytes;
      const auto index = groups.size(); groups.push_back({std::move(keys), std::vector<AggregateState>(node.aggregates_size())}); lookup.emplace(std::move(key), index); return groups.back();
    };
    if (node.group_keys().empty()) get_group({});
    for (const auto& row : in->rows) {
      ctx.step(); Cells keys; for (const auto& expr : node.group_keys()) keys.push_back(eval(ctx, expr, row, in->fields));
      auto& group = get_group(std::move(keys));
      for (int i = 0; i < node.aggregates_size(); ++i) {
        const auto& call = node.aggregates(i); auto value = call.count_star() ? integer(1) : eval(ctx, call.argument(), row, in->fields);
        // Retained extrema are bounded by the original input row payload, already charged.
        accumulate(ctx, group.states[i], call, value, extra);
      }
    }
    for (const auto& group : groups) {
      Cells row = group.keys;
      for (int i = 0; i < node.aggregates_size(); ++i) row.push_back(finish_aggregate(group.states[i], node.aggregates(i), args[i], out->fields[node.group_keys_size() + i]));
      out->add(std::move(row));
    }
    return out;
  }
  if (node.kind() == UNNEST) {
    const auto column = node.unnest_column(); if (column >= in->fields.size() || in->fields[column].type() != LIST) fail("UNNEST needs a LIST column");
    Field element; bool seen = false;
    for (const auto& row : in->rows) if (!row[column].is_null()) for (const auto& v : row[column].elements()) {
      if (!seen) { element.set_type(v.type()); element.set_decimal_scale(v.decimal_scale()); seen = true; }
      if (v.type() != element.type() || (v.type() == DECIMAL && v.decimal_scale() != element.decimal_scale())) fail("UNNEST list element types differ");
    }
    if (!seen) {
      if (node.output_schema_size() != static_cast<int>(in->fields.size())) fail("empty UNNEST needs output schema to establish element type");
      element = node.output_schema(column);
    }
    element.set_nullable(true); element.set_name(in->fields[column].name()); Fields fields = in->fields; fields[column] = element;
    auto out = std::make_unique<Table>(ctx, use_schema(std::move(fields), node));
    for (const auto& row : in->rows) if (!row[column].is_null()) for (const auto& v : row[column].elements()) { Cells result = row; result[column] = v; out->add(std::move(result)); }
    return out;
  }
  if (node.kind() == WINDOW) {
    Fields fields = in->fields;
    for (const auto& window : node.windows()) {
      if (window.function() < ROW_NUMBER || window.function() > RUNNING_SUM) fail("unsupported window function");
      for (const auto& expr : window.partition_by()) infer(expr, in->fields);
      for (const auto& key : window.order_by()) infer(key.expression(), in->fields);
      Field f; f.set_name(window.name()); f.set_type(INT64); f.set_nullable(false);
      if (window.function() == RUNNING_SUM) { if (!window.has_argument()) fail("RUNNING_SUM argument missing"); f = infer(window.argument(), in->fields); if (!numeric(f.type())) fail("RUNNING_SUM needs numeric argument"); f.set_nullable(true); f.set_name(window.name()); }
      fields.push_back(f);
    }
    auto out = std::make_unique<Table>(ctx, use_schema(std::move(fields), node));
    for (const auto& row : in->rows) { Cells result = row; for (int i = 0; i < node.windows_size(); ++i) result.push_back(null_value(out->fields[in->fields.size() + i].type())); out->add(std::move(result)); }
    for (int w = 0; w < node.windows_size(); ++w) {
      const auto& window = node.windows(w);
      std::unordered_map<std::string, std::vector<std::size_t>> partitions; std::uint64_t extra = 0;
      struct Release { Context& c; std::uint64_t& n; ~Release() { c.release(n); } } release{ctx, extra};
      for (std::size_t i = 0; i < in->rows.size(); ++i) {
        Cells keys; for (const auto& expr : window.partition_by()) keys.push_back(eval(ctx, expr, in->rows[i], in->fields)); auto key = key_of(keys);
        const auto n = key.size() * 2 + 192; ctx.reserve(n); extra += n; partitions[std::move(key)].push_back(i);
      }
      for (const auto& [key, indices] : partitions) {
        auto sorted = ordered(ctx, *in, window.order_by(), &indices); Lease sort_memory(ctx, sorted.size() * sizeof(std::size_t) * 2);
        std::int64_t rank = 1, dense = 1; Cells previous; AggregateState running;
        AggregateCall sum; sum.set_function(SUM); Field argument;
        if (window.function() == RUNNING_SUM) argument = infer(window.argument(), in->fields);
        for (std::size_t position = 0; position < sorted.size(); ++position) {
          const auto index = sorted[position]; Cells current;
          for (const auto& sortkey : window.order_by()) current.push_back(eval(ctx, sortkey.expression(), in->rows[index], in->fields));
          if (position && key_of(current) != key_of(previous)) { rank = static_cast<std::int64_t>(position + 1); ++dense; } previous = std::move(current);
          Value value;
          if (window.function() == ROW_NUMBER) value = integer(position + 1);
          else if (window.function() == RANK) value = integer(rank);
          else if (window.function() == DENSE_RANK) value = integer(dense);
          else {
            auto v = eval(ctx, window.argument(), in->rows[index], in->fields); accumulate(ctx, running, sum, v, extra);
            value = finish_aggregate(running, sum, argument, out->fields[in->fields.size() + w]);
          }
          out->rows[index][in->fields.size() + w] = std::move(value);
        }
      }
    }
    return out;
  }
  fail("unsupported plan node");
}
}  // namespace

QueryResponse execute_plan(const QueryRequest& request, std::uint64_t daemon_memory_limit,
                           const std::function<bool()>& cancelled) {
  QueryResponse response; response.set_version(kRelationalProtocolVersion); response.set_query_id(request.query_id());
  const auto started = Clock::now();
  std::unique_ptr<Context> context;
  try {
    if (request.version() != kRelationalProtocolVersion || !request.has_plan()) fail("relational request requires protocol version 2 and a plan");
    context = std::make_unique<Context>(request, daemon_memory_limit, cancelled);
    if (request.sources_size() > 4096) fail("source count limit exceeded");
    std::size_t plan_nodes = 0, expressions = 0;
    validate_plan_shape(*context, request.plan(), plan_nodes, expressions);
    auto result = execute(*context, request.plan()); context->check();
    std::uint64_t bytes = sizeof(RowBatch) + 128;
    for (const auto& field : result->fields) bytes += field.SpaceUsedLong() * 2;
    for (const auto& row : result->rows) { bytes += sizeof(Row) * 2 + 32; for (const auto& v : row) bytes += cell_bytes(v); }
    Lease response_memory(*context, bytes);
    for (const auto& field : result->fields) *response.mutable_batch()->add_schema() = field;
    for (const auto& row : result->rows) {
      auto* output = response.mutable_batch()->add_rows();
      for (std::size_t i = 0; i < row.size(); ++i) { validate_value(row[i], &result->fields[i]); *output->add_values() = row[i]; }
    }
    if (response.ByteSizeLong() + 128 > kMaxFrameBytes) fail("result exceeds PlanIR frame limit");
    context->reserve(response.ByteSizeLong() + 128); // Encoded response remains live during socket write.
    response.mutable_stats()->set_output_rows(result->rows.size());
  } catch (const std::exception& error) {
    response.clear_batch(); response.set_error(error.what());
  }
  if (context) { response.mutable_stats()->set_input_rows(context->input_rows); response.mutable_stats()->set_peak_memory_bytes(context->peak); }
  response.mutable_stats()->set_elapsed_us(std::chrono::duration_cast<std::chrono::microseconds>(Clock::now() - started).count());
  return response;
}
}  // namespace dugres
