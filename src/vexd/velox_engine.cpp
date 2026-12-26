// SPDX-License-Identifier: MIT
#include "dugres/velox_engine.hpp"

#include "dugres/arrow_bridge.hpp"
#include "dugres/engine.hpp"

#include <algorithm>
#include <atomic>
#include <charconv>
#include <chrono>
#include <cctype>
#include <cmath>
#include <cstring>
#include <cerrno>
#include <filesystem>
#include <fcntl.h>
#include <limits>
#include <memory>
#include <mutex>
#include <stdexcept>
#include <string>
#include <thread>
#include <sys/stat.h>
#include <unistd.h>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <vector>

#include <arrow/c/bridge.h>
#include <arrow/util/key_value_metadata.h>
#include <folly/executors/InlineExecutor.h>
#include <velox/common/memory/Memory.h>
#include <velox/common/memory/SharedArbitrator.h>
#include <velox/common/file/FileSystems.h>
#include <velox/common/base/Exceptions.h>
#include <velox/common/base/VeloxException.h>
#include <velox/core/Expressions.h>
#include <velox/core/PlanFragment.h>
#include <velox/core/PlanNode.h>
#include <velox/core/QueryCtx.h>
#include <velox/exec/Task.h>
#include <velox/exec/MemoryReclaimer.h>
#include <velox/functions/prestosql/aggregates/RegisterAggregateFunctions.h>
#include <velox/functions/prestosql/registration/RegistrationFunctions.h>
#include <velox/functions/prestosql/window/WindowFunctionsRegistration.h>
#include <velox/functions/FunctionRegistry.h>
#include <velox/functions/Registerer.h>
#include <velox/serializers/PrestoSerializer.h>
#include <velox/vector/arrow/Bridge.h>

namespace dugres {
namespace {
namespace vx = facebook::velox;
using Clock = std::chrono::steady_clock;
using Fields = std::vector<Field>;
using ExprPtr = vx::core::TypedExprPtr;
using Ref = vx::core::FieldAccessTypedExprPtr;

[[noreturn]] void invalid(const std::string& message) {
  throw std::runtime_error(message);
}

std::string query_error(const std::exception& error) {
  const auto* native = dynamic_cast<const vx::VeloxException*>(&error);
  if (!native) return error.what();
  const auto& message = native->message();
  if (native->errorCode() == "MEM_CAP_EXCEEDED" || native->errorCode() == "MEM_ALLOC_ERROR")
    return "query memory limit exceeded: " + message;
  if (native->errorCode() == "ARITHMETIC_ERROR") {
    auto lower = message;
    std::transform(lower.begin(), lower.end(), lower.begin(),
        [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
    if (lower.find("zero") != std::string::npos ||
        lower.find("divide by 0") != std::string::npos ||
        lower.find("division by 0") != std::string::npos)
      return "division by zero";
    if (lower.find("underflow") != std::string::npos)
      return "arithmetic underflow: " + message;
    return "arithmetic overflow: " + message;
  }
  // VeloxException::what() also includes source paths, expression context and
  // stack traces. The protocol exposes its concise reason instead.
  if (message.starts_with("Cannot cast ") && message.find("Out of bounds") != std::string::npos)
    return "numeric overflow: " + message;
  return message;
}

enum class DoubleOperation { kPlus, kMinus, kMultiply, kDivide, kMod };

template <typename T, DoubleOperation operation>
struct CheckedDoubleArithmetic {
  void call(double& result, const double& left, const double& right) {
    if constexpr (operation == DoubleOperation::kDivide ||
                  operation == DoubleOperation::kMod) {
      if (right == 0) VELOX_ARITHMETIC_ERROR("division by zero");
    }
    if constexpr (operation == DoubleOperation::kPlus) result = left + right;
    else if constexpr (operation == DoubleOperation::kMinus) result = left - right;
    else if constexpr (operation == DoubleOperation::kMultiply) result = left * right;
    else if constexpr (operation == DoubleOperation::kDivide) result = left / right;
    else result = std::fmod(left, right);
    // Preserve explicit IEEE infinities and NaNs. Only finite operands that
    // overflow to infinity violate the PlanIR arithmetic contract.
    if (std::isinf(result) && std::isfinite(left) && std::isfinite(right))
      VELOX_ARITHMETIC_ERROR("floating point overflow");
  }
};

template <typename T>
using CheckedDoublePlus = CheckedDoubleArithmetic<T, DoubleOperation::kPlus>;
template <typename T>
using CheckedDoubleMinus = CheckedDoubleArithmetic<T, DoubleOperation::kMinus>;
template <typename T>
using CheckedDoubleMultiply = CheckedDoubleArithmetic<T, DoubleOperation::kMultiply>;
template <typename T>
using CheckedDoubleDivide = CheckedDoubleArithmetic<T, DoubleOperation::kDivide>;
template <typename T>
using CheckedDoubleMod = CheckedDoubleArithmetic<T, DoubleOperation::kMod>;

std::mutex options_mutex;
VeloxEngineOptions configured_options;
bool memory_manager_initialized = false;

VeloxEngineOptions options_snapshot() {
  std::lock_guard<std::mutex> guard(options_mutex);
  return configured_options;
}

int open_spill_parent(const std::string& directory) {
  if (directory.empty() || directory.front() != '/' ||
      directory.back() == '/' || directory.find_first_of("\n\r\0", 0, 3) != std::string::npos ||
      std::filesystem::path(directory).lexically_normal().string() != directory)
    invalid("spill directory must be an absolute normalized path");
  const int fd = open(directory.c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
  if (fd < 0) invalid("cannot open configured spill directory: " + std::string(std::strerror(errno)));
  struct stat status{};
  if (fstat(fd, &status) != 0 || status.st_uid != geteuid() ||
      (status.st_mode & 0777) != 0700 || !S_ISDIR(status.st_mode)) {
    close(fd);
    invalid("spill directory must be owned by the engine UID with private mode 0700");
  }
  return fd;
}

class QuerySpillDirectory {
 public:
  explicit QuerySpillDirectory(const std::string& parent) : parent_fd_(open_spill_parent(parent)) {
    // Keep an open descriptor to the validated parent. The task's local-file
    // path cannot be redirected by renaming a configured ancestor directory.
    auto pattern = "/proc/self/fd/" + std::to_string(parent_fd_) + "/dugres-XXXXXX";
    std::vector<char> buffer(pattern.begin(), pattern.end()); buffer.push_back('\0');
    if (!mkdtemp(buffer.data())) {
      const auto message = std::string(std::strerror(errno)); close(parent_fd_); parent_fd_ = -1;
      invalid("cannot create private query spill directory: " + message);
    }
    path_ = buffer.data();
  }
  ~QuerySpillDirectory() {
    // Task normally removes its spill directory itself, including on cancel.
    // This also covers failures before Task construction.
    std::error_code error;
    std::filesystem::remove_all(path_, error);
    if (parent_fd_ >= 0) close(parent_fd_);
  }
  const std::string& path() const { return path_; }
 private:
  int parent_fd_{-1};
  std::string path_;
};

template <typename T>
T unwrap(arrow::Result<T> result) {
  if (!result.ok()) invalid(result.status().ToString());
  return std::move(result).ValueUnsafe();
}

void check_arrow(const arrow::Status& status) {
  if (!status.ok()) invalid(status.ToString());
}

struct CData {
  ArrowArray array{};
  ArrowSchema schema{};
  ~CData() {
    if (array.release) array.release(&array);
    if (schema.release) schema.release(&schema);
  }
};

// Arrow builders allocate the input buffers that Velox imports by ownership.
// Back those buffers with the same capped query pool used by exec::Task,
// rather than leaving them in an untracked process-global Arrow allocator.
class QueryArrowPool final : public arrow::MemoryPool {
 public:
  explicit QueryArrowPool(std::shared_ptr<vx::memory::MemoryPool> pool)
      : pool_(std::move(pool)) {}

  arrow::Status Allocate(int64_t size, int64_t alignment, uint8_t** out) override {
    if (size < 0 || alignment < 8 || alignment > std::numeric_limits<uint32_t>::max() ||
        (alignment & (alignment - 1))) return arrow::Status::Invalid("invalid Arrow allocation");
    if (!size) { *out = nullptr; return arrow::Status::OK(); }
    try {
      *out = static_cast<uint8_t*>(pool_->allocateAligned(size, alignment));
      allocated_ += size; total_ += size; ++allocations_;
      peak_ = std::max(peak_, allocated_);
      return arrow::Status::OK();
    } catch (const std::exception& error) {
      return arrow::Status::OutOfMemory("query memory limit exceeded: ", error.what());
    }
  }

  arrow::Status Reallocate(int64_t old_size, int64_t new_size, int64_t alignment,
                           uint8_t** pointer) override {
    uint8_t* replacement = nullptr;
    ARROW_RETURN_NOT_OK(Allocate(new_size, alignment, &replacement));
    if (old_size && new_size) std::memcpy(replacement, *pointer, std::min(old_size, new_size));
    Free(*pointer, old_size, alignment);
    *pointer = replacement;
    return arrow::Status::OK();
  }

  void Free(uint8_t* pointer, int64_t size, int64_t alignment) override {
    if (!pointer) return;
    pool_->freeAligned(pointer, size, alignment);
    allocated_ -= size;
  }
  int64_t bytes_allocated() const override { return allocated_; }
  int64_t max_memory() const override { return peak_; }
  int64_t total_bytes_allocated() const override { return total_; }
  int64_t num_allocations() const override { return allocations_; }
  std::string backend_name() const override { return "dugres-velox-query"; }

 private:
  std::shared_ptr<vx::memory::MemoryPool> pool_;
  int64_t allocated_{0}, peak_{0}, total_{0}, allocations_{0};
};

void initialize_velox() {
  static std::once_flag once;
  std::call_once(once, [] {
    {
      std::lock_guard<std::mutex> guard(options_mutex);
      if (!vx::memory::MemoryManager::testInstance()) {
        vx::memory::SharedArbitrator::registerFactory();
        vx::memory::MemoryManager::Options options;
        options.allocatorCapacity = configured_options.process_memory_limit_bytes;
        options.arbitratorCapacity = configured_options.process_memory_limit_bytes;
        options.arbitratorKind = "SHARED";
        options.arbitrationStateCheckCb = vx::exec::memoryArbitrationStateCheck;
        options.extraArbitratorConfigs = {
            {"memory-pool-initial-capacity", "8MB"},
            {"memory-pool-min-reclaim-bytes", "1MB"},
            {"memory-pool-min-reclaim-pct", "0"},
            {"global-arbitration-enabled", "false"},
            {"memory-reclaim-threads-hw-multiplier", "0.01"},
            {"max-memory-arbitration-time", "5s"}};
        vx::memory::MemoryManager::initialize(options);
      }
      memory_manager_initialized = true;
    }
    vx::filesystems::registerLocalFileSystem();
    vx::serializer::presto::PrestoVectorSerde::tryRegisterNamedVectorSerde();
    vx::functions::prestosql::registerAllScalarFunctions();
    vx::registerFunction<CheckedDoublePlus, double, double, double>({"dugres_float_plus"});
    vx::registerFunction<CheckedDoubleMinus, double, double, double>({"dugres_float_minus"});
    vx::registerFunction<CheckedDoubleMultiply, double, double, double>({"dugres_float_multiply"});
    vx::registerFunction<CheckedDoubleDivide, double, double, double>({"dugres_float_divide"});
    vx::registerFunction<CheckedDoubleMod, double, double, double>({"dugres_float_mod"});
    vx::aggregate::prestosql::registerAllAggregateFunctions();
    vx::window::prestosql::registerAllWindowFunctions();
  });
}

vx::TypePtr physical_type(const Field& field) {
  switch (field.type()) {
    case INT64: return vx::BIGINT();
    case FLOAT64: return vx::DOUBLE();
    case UTF8: return vx::VARCHAR();
    case BOOL: return vx::BOOLEAN();
    case DECIMAL:
      if (field.decimal_scale() < 0 || field.decimal_scale() > 18)
        invalid("decimal scale must be between 0 and 18");
      return vx::DECIMAL(38, field.decimal_scale());
    case LIST:
      if (field.children_size() != 1) invalid("LIST requires exactly one typed child");
      return vx::ARRAY(physical_type(field.children(0)));
    default: invalid("unsupported PlanIR field type");
  }
}

Field logical_field(const vx::TypePtr& type, std::string name = "") {
  Field out;
  out.set_name(std::move(name));
  out.set_nullable(true);
  if (type->isDecimal()) {
    out.set_type(DECIMAL);
    out.set_decimal_scale(vx::getDecimalPrecisionScale(*type).second);
  } else {
    switch (type->kind()) {
      case vx::TypeKind::BIGINT: out.set_type(INT64); break;
      case vx::TypeKind::DOUBLE: out.set_type(FLOAT64); break;
      case vx::TypeKind::VARCHAR: out.set_type(UTF8); break;
      case vx::TypeKind::BOOLEAN: out.set_type(BOOL); break;
      case vx::TypeKind::ARRAY:
        out.set_type(LIST);
        *out.add_children() = logical_field(type->childAt(0), "item");
        break;
      default: invalid("Velox result type is outside PlanIR type whitelist");
    }
  }
  return out;
}

bool numeric(const vx::TypePtr& type) {
  return type->isBigint() || type->isDouble() || type->isDecimal();
}

bool same_field_type(const Field& a, const Field& b) {
  if (a.type() != b.type() || a.decimal_scale() != b.decimal_scale() ||
      a.children_size() != b.children_size()) return false;
  for (int i = 0; i < a.children_size(); ++i)
    if (!same_field_type(a.children(i), b.children(i))) return false;
  return true;
}

void validate_output_value(const Value& value, const Field& field) {
  if (value.type() != field.type()) invalid("Velox output value type mismatch");
  if (value.is_null()) {
    if (!field.nullable()) invalid("Velox output contains NULL in a non-nullable field");
    return;
  }
  if (field.type() == DECIMAL && value.decimal_scale() != field.decimal_scale())
    invalid("Velox output decimal scale mismatch");
  if (field.type() == LIST) {
    if (field.children_size() != 1) invalid("Velox output LIST child metadata missing");
    for (const auto& element : value.elements()) validate_output_value(element, field.children(0));
  }
}

void charge(std::uint64_t amount, std::uint64_t& remaining) {
  if (amount > remaining) invalid("query memory limit exceeded while materializing result");
  remaining -= amount;
}

// Preflight protobuf's object/string expansion while data is still represented
// by capped Arrow/Velox buffers. Conversion uses small row slices below, and a
// single very large string or nested LIST is checked before allocating Values.
void preflight_array(const arrow::Array& array, int64_t first, int64_t count,
                     std::uint64_t& remaining, int depth = 0) {
  if (depth > 32) invalid("output LIST nesting exceeds 32");
  charge(static_cast<std::uint64_t>(count) * (2ULL * sizeof(Value) + 64), remaining);
  if (array.type_id() == arrow::Type::STRING) {
    const auto& strings = static_cast<const arrow::StringArray&>(array);
    for (int64_t row = first; row < first + count; ++row)
      if (!array.IsNull(row)) charge(2ULL * strings.value_length(row), remaining);
  } else if (array.type_id() == arrow::Type::DECIMAL128) {
    charge(static_cast<std::uint64_t>(count) * 80, remaining);
  } else if (array.type_id() == arrow::Type::LIST) {
    const auto& lists = static_cast<const arrow::ListArray&>(array);
    for (int64_t row = first; row < first + count; ++row)
      if (!array.IsNull(row)) preflight_array(*lists.values(), lists.value_offset(row),
          lists.value_length(row), remaining, depth + 1);
  }
}

void preflight_batch(const arrow::RecordBatch& batch, const Fields& fields,
                     std::uint64_t remaining) {
  charge(static_cast<std::uint64_t>(batch.num_rows()) * (2ULL * sizeof(Row) + 64), remaining);
  for (const auto& field : fields) charge(2ULL * field.SpaceUsedLong() + 64, remaining);
  for (const auto& array : batch.columns()) preflight_array(*array, 0, array->length(), remaining);
}

std::string normalize(std::string name) {
  for (auto& c : name) c = std::tolower(static_cast<unsigned char>(c));
  if (name == "=" || name == "equal") return "eq";
  if (name == "!=" || name == "<>" || name == "not_equal" || name == "ne") return "neq";
  if (name == "<") return "lt";
  if (name == "<=") return "lte";
  if (name == ">") return "gt";
  if (name == ">=") return "gte";
  if (name == "le") return "lte";
  if (name == "ge") return "gte";
  if (name == "+" || name == "add") return "plus";
  if (name == "-" || name == "sub") return "minus";
  if (name == "*" || name == "mul") return "multiply";
  if (name == "/" || name == "div") return "divide";
  if (name == "%") return "mod";
  if (name == "neg") return "negate";
  return name;
}

ExprPtr call(vx::TypePtr type, std::string name, std::vector<ExprPtr> inputs) {
  return std::make_shared<vx::core::CallTypedExpr>(
      std::move(type), std::move(inputs), std::move(name));
}

ExprPtr cast(ExprPtr input, const vx::TypePtr& type) {
  if (*input->type() == *type) return input;
  return std::make_shared<vx::core::CastTypedExpr>(type, input, false);
}

struct BuiltPlan {
  vx::core::PlanNodePtr node;
  Fields fields;
  // Used only while binding a join residual against both input schemas.
  // It does not introduce a synthetic execution node or an alternate evaluator.
  vx::RowTypePtr expression_type;
};

class Translator {
 public:
  Translator(const QueryRequest& request, vx::memory::MemoryPool* pool,
             arrow::MemoryPool* arrow_pool,
             const std::function<bool()>& cancelled, Clock::time_point started)
      : request_(request), pool_(pool), arrow_pool_(arrow_pool), cancelled_(cancelled), started_(started) {}

  std::uint64_t input_rows() const { return input_rows_; }

  void check() const {
    std::lock_guard<std::mutex> guard(cancellation_mutex_);
    if (cancelled_ && cancelled_()) invalid("query cancelled");
    if (request_.timeout_ms() && elapsed_ms() >= request_.timeout_ms())
      invalid("query timeout exceeded");
  }

  std::uint64_t elapsed_ms() const {
    return std::chrono::duration_cast<std::chrono::milliseconds>(Clock::now() - started_).count();
  }

  std::string id() { return "p" + std::to_string(++id_); }
  std::string name() { return "c" + std::to_string(++name_); }

  Ref field(const BuiltPlan& plan, std::size_t index) const {
    const auto& type = plan.expression_type ? plan.expression_type : plan.node->outputType();
    if (index >= type->size()) invalid("column index out of range");
    return std::make_shared<vx::core::FieldAccessTypedExpr>(
        type->childAt(index), type->nameOf(index));
  }

  BuiltPlan source(const RowBatch& batch) {
    check();
    if (batch.schema_size() > 4096) invalid("source column limit exceeded");
    RowBatch renamed = batch;
    for (auto& f : *renamed.mutable_schema()) f.set_name(name());
    auto record = unwrap(arrow_bridge::to_record_batch(renamed, arrow_pool_));
    CData data;
    check_arrow(arrow::ExportRecordBatch(*record, &data.array, &data.schema));
    auto row = std::dynamic_pointer_cast<vx::RowVector>(
        vx::importFromArrowAsOwner(data.schema, data.array, pool_));
    if (!row) invalid("Arrow source did not import as a Velox row vector");
    input_rows_ += batch.rows_size();
    Fields fields;
    for (int i = 0; i < batch.schema_size(); ++i) {
      Field f = batch.schema(i);
      // Arrow's bridge completes legacy LIST metadata recursively. Keep its
      // validated recursive logical metadata, including child nullability.
      const auto& arrow_field = record->schema()->field(i);
      if (arrow_field->metadata() && arrow_field->metadata()->Contains("dugres.plan_ir.field")) {
        const auto encoded = unwrap(arrow_field->metadata()->Get("dugres.plan_ir.field"));
        if (!f.ParseFromString(encoded)) invalid("invalid source Arrow field metadata");
        f.set_name(batch.schema(i).name());
      }
      fields.push_back(std::move(f));
    }
    std::vector<vx::RowVectorPtr> batches;
    if (!row->size()) batches.push_back(row); // Retain the typed empty row vector.
    for (vx::vector_size_t offset = 0; offset < row->size(); offset += 1024)
      batches.push_back(std::dynamic_pointer_cast<vx::RowVector>(
          row->slice(offset, std::min<vx::vector_size_t>(1024, row->size() - offset))));
    return {std::make_shared<vx::core::ValuesNode>(id(), std::move(batches)),
            std::move(fields)};
  }

  ExprPtr expression(const Expr& expr, const BuiltPlan& input, int depth = 0) {
    check();
    if (++expressions_ > 65536 || depth > 64 || expr.args_size() > 64)
      invalid("expression complexity limit exceeded");
    ExprPtr result;
    if (expr.kind() == COLUMN) {
      result = field(input, expr.column_index());
    } else if (expr.kind() == LITERAL) {
      if (!expr.has_literal()) invalid("literal value missing");
      RowBatch literal;
      auto* f = literal.add_schema();
      f->set_name(name()); f->set_type(expr.literal().type());
      f->set_nullable(expr.literal().is_null());
      f->set_decimal_scale(expr.literal().decimal_scale());
      *literal.add_rows()->add_values() = expr.literal();
      auto record = unwrap(arrow_bridge::to_record_batch(literal, arrow_pool_));
      CData data;
      check_arrow(arrow::ExportRecordBatch(*record, &data.array, &data.schema));
      auto rows = std::dynamic_pointer_cast<vx::RowVector>(
          vx::importFromArrowAsOwner(data.schema, data.array, pool_));
      result = std::make_shared<vx::core::ConstantTypedExpr>(rows->childAt(0));
    } else if (expr.kind() == CALL) {
      auto fn = normalize(expr.function());
      std::vector<ExprPtr> args;
      for (const auto& arg : expr.args()) args.push_back(expression(arg, input, depth + 1));
      const auto arity = [&](std::size_t n) {
        if (args.size() != n) invalid("wrong argument count for " + fn);
      };
      vx::TypePtr type;
      if (fn == "cast") {
        arity(1);
        Field target; target.set_type(expr.result_type());
        result = cast(args[0], physical_type(target));
      } else if (fn == "eq" || fn == "neq" || fn == "lt" || fn == "lte" || fn == "gt" || fn == "gte") {
        arity(2);
        if (*args[0]->type() != *args[1]->type()) {
          if (!numeric(args[0]->type()) || !numeric(args[1]->type())) invalid("incompatible comparison types");
          auto common = common_numeric(args);
          args[0] = cast(args[0], common); args[1] = cast(args[1], common);
        }
        type = vx::BOOLEAN();
      } else if (fn == "and" || fn == "or" || fn == "not") {
        arity(fn == "not" ? 1 : 2);
        for (const auto& arg : args) if (!arg->type()->isBoolean()) invalid("Boolean expression requires BOOL inputs");
        type = vx::BOOLEAN();
      } else if (fn == "is_null" || fn == "is_not_null") {
        arity(1); type = vx::BOOLEAN();
        if (fn == "is_not_null") {
          result = call(type, "not", {call(type, "is_null", std::move(args))});
        }
      } else if (fn == "coalesce") {
        if (args.empty()) invalid("coalesce requires arguments");
        type = args[0]->type();
        for (const auto& arg : args) if (*arg->type() != *type) invalid("coalesce argument types differ");
      } else if (fn == "lower" || fn == "upper" || fn == "length" || fn == "concat") {
        if (fn == "concat") {
          if (args.size() < 2) invalid("concat requires at least two arguments");
        } else arity(1);
        for (const auto& arg : args) if (!arg->type()->isVarchar()) invalid("string function requires UTF8 inputs");
        if (fn == "length") type = vx::BIGINT();
        else type = vx::VARCHAR();
      } else if (fn == "plus" || fn == "minus" || fn == "multiply" || fn == "divide" || fn == "mod" || fn == "negate" || fn == "abs") {
        arity(fn == "negate" || fn == "abs" ? 1 : 2);
        type = common_numeric(args);
        if (type->isDecimal() && args.size() > 1) {
          // Preserve each decimal input scale. Velox resolves the actual
          // operation-specific precision and scale from its registered
          // signature, instead of guessing a return type for CallTypedExpr.
          for (auto& arg : args)
            if (arg->type()->isBigint() && !arg->type()->isDecimal())
              arg = cast(arg, vx::DECIMAL(19, 0));
          if (fn == "divide") {
            const auto scale = std::max<int>(6, std::max(
                vx::getDecimalPrecisionScale(*args[0]->type()).second,
                vx::getDecimalPrecisionScale(*args[1]->type()).second));
            args[0] = cast(args[0], vx::DECIMAL(38, scale));
          }
          std::vector<vx::TypePtr> types;
          for (const auto& arg : args) types.push_back(arg->type());
          type = vx::resolveFunction(fn, types);
          if (!type) invalid("unsupported decimal precision/scale signature for " + fn);
        } else {
          for (auto& arg : args) arg = cast(arg, type);
        }
        if (type->isDouble() && args.size() == 2)
          fn = "dugres_float_" + fn;
      } else {
        invalid("unsupported expression function: " + fn);
      }
      if (!result) result = call(type, fn, std::move(args));
    } else invalid("invalid expression kind");
    if (expr.result_type() != TYPE_UNSPECIFIED &&
        logical_field(result->type()).type() != expr.result_type())
      invalid("expression result type mismatch");
    if (result->type()->isDecimal() && vx::getDecimalPrecisionScale(*result->type()).second > 18)
      invalid("decimal expression result scale exceeds PlanIR limit 18");
    return result;
  }

  BuiltPlan translate(const PlanNode& plan, int depth = 0) {
    check();
    if (++nodes_ > 4096 || depth > 64 || plan.inputs_size() > 64)
      invalid("plan complexity limit exceeded");
    const auto arity = [&](int n) { if (plan.inputs_size() != n) invalid("plan input count mismatch"); };
    if (plan.kind() == VALUES) {
      arity(0); return schema(source(plan.batch()), plan);
    }
    if (plan.kind() == SCAN) {
      arity(0);
      const SourceBatch* found = nullptr;
      for (const auto& candidate : request_.sources()) {
        if (candidate.source_id() != plan.source_id()) continue;
        if (found) invalid("duplicate source ID");
        found = &candidate;
      }
      if (!found) invalid("missing SCAN source batch");
      return schema(source(found->batch()), plan);
    }
    if (plan.kind() == HASH_JOIN) {
      arity(2);
      auto left = translate(plan.inputs(0), depth + 1);
      auto right = translate(plan.inputs(1), depth + 1);
      if (plan.left_keys_size() != plan.right_keys_size()) invalid("join requires equally sized key lists");
      std::vector<Ref> left_keys, right_keys;
      for (int i = 0; i < plan.left_keys_size(); ++i) {
        auto l = field(left, plan.left_keys(i)), r = field(right, plan.right_keys(i));
        if (*l->type() != *r->type()) invalid("join key types differ; explicit cast required");
        left_keys.push_back(l); right_keys.push_back(r);
      }
      vx::core::JoinType type;
      switch (plan.join_type()) {
        case INNER: type = vx::core::JoinType::kInner; break;
        case LEFT: type = vx::core::JoinType::kLeft; break;
        case RIGHT: type = vx::core::JoinType::kRight; break;
        case FULL: type = vx::core::JoinType::kFull; break;
        case SEMI: type = vx::core::JoinType::kLeftSemiFilter; break;
        case ANTI: type = vx::core::JoinType::kAnti; break;
        default: invalid("unsupported join type");
      }
      auto names = left.node->outputType()->names();
      auto types = left.node->outputType()->children();
      Fields joined = left.fields;
      names.insert(names.end(), right.node->outputType()->names().begin(), right.node->outputType()->names().end());
      types.insert(types.end(), right.node->outputType()->children().begin(), right.node->outputType()->children().end());
      joined.insert(joined.end(), right.fields.begin(), right.fields.end());
      auto joined_type = vx::ROW(names, types);
      BuiltPlan combined{nullptr, joined, joined_type};
      ExprPtr filter;
      if (plan.has_predicate()) {
        filter = expression(plan.predicate(), combined);
        if (!filter->type()->isBoolean()) invalid("join predicate must be BOOL");
      }
      Fields output = joined;
      if (plan.join_type() == SEMI || plan.join_type() == ANTI) {
        names = left.node->outputType()->names(); types = left.node->outputType()->children(); output = left.fields;
      } else {
        if (plan.join_type() == RIGHT || plan.join_type() == FULL)
          for (std::size_t i = 0; i < left.fields.size(); ++i) output[i].set_nullable(true);
        if (plan.join_type() == LEFT || plan.join_type() == FULL)
          for (std::size_t i = left.fields.size(); i < output.size(); ++i) output[i].set_nullable(true);
      }
      if (left_keys.empty()) {
        return schema({std::make_shared<vx::core::NestedLoopJoinNode>(id(), type, filter,
            left.node, right.node, vx::ROW(names, types)), std::move(output)}, plan);
      }
      return schema({std::make_shared<vx::core::HashJoinNode>(id(), type, false, left_keys,
          right_keys, filter, left.node, right.node, vx::ROW(names, types)), std::move(output)}, plan);
    }
    if (plan.kind() == UNION) {
      if (!plan.inputs_size()) invalid("UNION requires inputs");
      auto first = translate(plan.inputs(0), depth + 1);
      auto names = first.node->outputType()->names();
      std::vector<vx::core::PlanNodePtr> sources{first.node};
      for (int i = 1; i < plan.inputs_size(); ++i) {
        auto next = translate(plan.inputs(i), depth + 1);
        if (next.fields.size() != first.fields.size()) invalid("UNION schema width mismatch");
        for (std::size_t j = 0; j < first.fields.size(); ++j) {
          if (!same_field_type(first.fields[j], next.fields[j])) invalid("UNION schema type mismatch");
          first.fields[j].set_nullable(first.fields[j].nullable() || next.fields[j].nullable());
        }
        sources.push_back(std::make_shared<vx::core::ProjectNode>(id(), names, refs(next), next.node));
      }
      first.node = std::make_shared<vx::core::LocalPartitionNode>(id(),
          vx::core::LocalPartitionNode::Type::kGather, false,
          std::make_shared<vx::core::GatherPartitionFunctionSpec>(), std::move(sources));
      if (!plan.union_all()) {
        std::vector<Ref> keys;
        for (std::size_t i = 0; i < first.fields.size(); ++i) keys.push_back(field(first, i));
        first.node = std::make_shared<vx::core::AggregationNode>(id(),
            vx::core::AggregationNode::Step::kSingle, keys, std::vector<Ref>{},
            std::vector<std::string>{}, std::vector<vx::core::AggregationNode::Aggregate>{},
            false, false, first.node);
      }
      return schema(std::move(first), plan);
    }
    arity(1);
    auto input = translate(plan.inputs(0), depth + 1);
    if (plan.kind() == FILTER) {
      if (!plan.has_predicate()) invalid("filter predicate missing");
      auto predicate = expression(plan.predicate(), input);
      if (!predicate->type()->isBoolean()) invalid("filter predicate must be BOOL");
      input.node = std::make_shared<vx::core::FilterNode>(id(), predicate, input.node);
      return schema(std::move(input), plan);
    }
    if (plan.kind() == PROJECT) {
      std::vector<ExprPtr> expressions;
      std::vector<std::string> names;
      Fields fields;
      for (const auto& proto : plan.projections()) {
        auto value = expression(proto, input);
        names.push_back(name()); fields.push_back(logical_field(value->type()));
        if (proto.kind() == COLUMN) fields.back() = input.fields.at(proto.column_index());
        expressions.push_back(std::move(value));
      }
      return schema({std::make_shared<vx::core::ProjectNode>(id(), names, expressions,
          input.node), std::move(fields)}, plan);
    }
    if (plan.kind() == AGGREGATE) return aggregate(std::move(input), plan);
    if (plan.kind() == SORT || plan.kind() == TOP_N || plan.kind() == LIMIT)
      return ordered(std::move(input), plan);
    if (plan.kind() == UNNEST) return unnest(std::move(input), plan);
    if (plan.kind() == WINDOW) return window(std::move(input), plan);
    invalid("unsupported PlanIR node");
  }

 private:
  vx::TypePtr common_numeric(const std::vector<ExprPtr>& args) const {
    auto type = vx::BIGINT();
    int scale = 0;
    bool decimal = false, floating = false;
    for (const auto& arg : args) {
      if (!numeric(arg->type())) invalid("arithmetic requires numeric arguments");
      floating |= arg->type()->isDouble();
      if (arg->type()->isDecimal()) { decimal = true; scale = std::max(scale, static_cast<int>(vx::getDecimalPrecisionScale(*arg->type()).second)); }
    }
    if (floating) return vx::DOUBLE();
    if (decimal) return vx::DECIMAL(38, scale);
    return type;
  }

  std::vector<ExprPtr> refs(const BuiltPlan& input) const {
    std::vector<ExprPtr> out;
    for (std::size_t i = 0; i < input.node->outputType()->size(); ++i) out.push_back(field(input, i));
    return out;
  }

  BuiltPlan schema(BuiltPlan result, const PlanNode& plan) const {
    if (plan.output_schema_size()) {
      if (plan.output_schema_size() != static_cast<int>(result.fields.size())) invalid("output schema width mismatch");
      for (int i = 0; i < plan.output_schema_size(); ++i) {
        if (!same_field_type(plan.output_schema(i), result.fields[i])) invalid("output schema type mismatch");
      }
      result.fields.assign(plan.output_schema().begin(), plan.output_schema().end());
    }
    return result;
  }

  BuiltPlan project_prefix(BuiltPlan input, std::size_t count) {
    std::vector<ExprPtr> projections;
    std::vector<std::string> names;
    for (std::size_t i = 0; i < count; ++i) {
      projections.push_back(field(input, i)); names.push_back(input.node->outputType()->nameOf(i));
    }
    input.node = std::make_shared<vx::core::ProjectNode>(id(), names, projections, input.node);
    input.fields.resize(count);
    return input;
  }

  BuiltPlan aggregate(BuiltPlan input, const PlanNode& plan) {
    auto projected = refs(input);
    auto names = input.node->outputType()->names();
    std::vector<Ref> keys;
    Fields output;
    for (const auto& proto : plan.group_keys()) {
      auto expr = expression(proto, input);
      names.push_back(name()); projected.push_back(expr);
      keys.push_back(std::make_shared<vx::core::FieldAccessTypedExpr>(expr->type(), names.back()));
      output.push_back(proto.kind() == COLUMN ? input.fields.at(proto.column_index()) : logical_field(expr->type()));
    }
    std::vector<vx::core::AggregationNode::Aggregate> aggregates;
    std::vector<std::string> aggregate_names;
    std::vector<vx::TypePtr> requested_types;
    for (const auto& proto : plan.aggregates()) {
      if (proto.function() < SUM || proto.function() > AVG) invalid("unsupported aggregate function");
      if (proto.count_star() && (proto.function() != COUNT || proto.distinct())) invalid("invalid COUNT(*) aggregate");
      ExprPtr arg;
      if (!proto.count_star()) {
        if (!proto.has_argument()) invalid("aggregate argument missing");
        arg = expression(proto.argument(), input);
      }
      vx::TypePtr requested = proto.function() == COUNT ? vx::BIGINT() :
          proto.function() == AVG ? vx::DOUBLE() : arg->type();
      if (proto.result_type() != TYPE_UNSPECIFIED) {
        Field target; target.set_type(proto.result_type()); target.set_decimal_scale(proto.result_scale());
        requested = physical_type(target);
      }
      vx::TypePtr actual = requested;
      const char* fn = nullptr;
      switch (proto.function()) {
        case SUM: fn = "sum"; break;
        case COUNT: fn = "count"; actual = vx::BIGINT(); break;
        case MIN: fn = "min"; actual = arg->type(); break;
        case MAX: fn = "max"; actual = arg->type(); break;
        case AVG: fn = "avg"; break;
        default: invalid("unsupported aggregate function");
      }
      if ((proto.function() == SUM || proto.function() == AVG) && arg && !numeric(arg->type()))
        invalid("SUM and AVG require numeric arguments");
      if (proto.function() == SUM && arg->type()->isBigint() && !arg->type()->isDecimal()) {
        // PostgreSQL SUM(bigint) is exact numeric. The DECIMAL input selects
        // Velox's 128-bit decimal accumulator, including intermediate sums.
        arg = cast(arg, vx::DECIMAL(38, 0)); actual = vx::DECIMAL(38, 0);
      } else if (proto.function() == SUM && arg->type()->isDecimal()) {
        actual = vx::DECIMAL(38, vx::getDecimalPrecisionScale(*arg->type()).second);
      } else if (proto.function() == SUM) {
        actual = arg->type();
      } else if (proto.function() == AVG && requested->isDouble()) {
        arg = cast(arg, vx::DOUBLE()); actual = vx::DOUBLE();
      } else if (proto.function() == AVG && requested->isDecimal()) {
        arg = cast(arg, requested); actual = requested;
      }
      std::vector<ExprPtr> arguments;
      if (arg) {
        names.push_back(name()); projected.push_back(arg);
        arguments.push_back(std::make_shared<vx::core::FieldAccessTypedExpr>(arg->type(), names.back()));
      }
      vx::core::AggregationNode::Aggregate aggregate;
      aggregate.call = std::make_shared<vx::core::CallTypedExpr>(actual, arguments, fn);
      if (arg) aggregate.rawInputTypes.push_back(arg->type());
      aggregate.distinct = proto.distinct();
      aggregates.push_back(std::move(aggregate)); aggregate_names.push_back(name()); requested_types.push_back(requested);
      auto f = logical_field(requested, proto.name()); f.set_nullable(proto.function() != COUNT); output.push_back(std::move(f));
    }
    auto source_node = std::make_shared<vx::core::ProjectNode>(id(), names, projected, input.node);
    BuiltPlan result{std::make_shared<vx::core::AggregationNode>(id(),
        vx::core::AggregationNode::Step::kSingle, keys, std::vector<Ref>{},
        aggregate_names, aggregates, false, false, source_node), std::move(output)};
    auto final = refs(result);
    for (std::size_t i = 0; i < requested_types.size(); ++i)
      final[keys.size() + i] = cast(final[keys.size() + i], requested_types[i]);
    result.node = std::make_shared<vx::core::ProjectNode>(id(), result.node->outputType()->names(), final, result.node);
    return schema(std::move(result), plan);
  }

  BuiltPlan ordered(BuiltPlan input, const PlanNode& plan) {
    auto effective_limit = plan.limit();
    // Values has an exact, already materialized cardinality. Lower unsigned
    // protocol bounds using that proof before constructing signed Velox limits.
    if (plan.kind() == LIMIT) {
      if (const auto* values = dynamic_cast<const vx::core::ValuesNode*>(input.node.get())) {
        std::uint64_t rows = 0;
        for (const auto& batch : values->values()) rows += batch->size();
        if (plan.offset() >= rows || !effective_limit) {
          input.node = std::make_shared<vx::core::FilterNode>(id(),
              std::make_shared<vx::core::ConstantTypedExpr>(vx::BOOLEAN(), vx::Variant(false)), input.node);
          return schema(std::move(input), plan);
        }
        effective_limit = std::min(effective_limit, rows - plan.offset());
      }
    }
    if (plan.offset() > std::numeric_limits<int64_t>::max() || effective_limit > std::numeric_limits<int64_t>::max()) invalid("limit or offset exceeds int64");
    const auto width = input.fields.size();
    auto original = input;
    if (plan.kind() != LIMIT && plan.order_by_size()) {
      // Preserve the protocol's stable tie order through both sort and TopN.
      // Velox's native sort uses a final unique input ordinal as its tie key.
      const auto ordinal = name();
      input.node = std::make_shared<vx::core::RowNumberNode>(id(), std::vector<Ref>{},
          ordinal, std::nullopt, input.node);
      Field ordinal_field; ordinal_field.set_type(INT64); ordinal_field.set_nullable(false);
      input.fields.push_back(ordinal_field);
      auto expressions = refs(input); auto names = input.node->outputType()->names();
      std::vector<Ref> keys; std::vector<vx::core::SortOrder> orders;
      for (const auto& key : plan.order_by()) {
        auto expr = expression(key.expression(), original);
        names.push_back(name()); expressions.push_back(expr);
        keys.push_back(std::make_shared<vx::core::FieldAccessTypedExpr>(expr->type(), names.back()));
        orders.emplace_back(!key.descending(), key.nulls_first());
        input.fields.push_back(logical_field(expr->type()));
      }
      keys.push_back(std::make_shared<vx::core::FieldAccessTypedExpr>(vx::BIGINT(), ordinal));
      orders.emplace_back(true, false);
      input.node = std::make_shared<vx::core::ProjectNode>(id(), names, expressions, input.node);
      if (plan.kind() == TOP_N && plan.limit()) {
        if (plan.limit() > static_cast<std::uint64_t>(std::numeric_limits<int64_t>::max()) - plan.offset()) invalid("TopN count overflow");
        input.node = std::make_shared<vx::core::TopNNode>(id(), keys, orders,
            plan.limit() + plan.offset(), false, input.node);
      } else input.node = std::make_shared<vx::core::OrderByNode>(id(), keys, orders, false, input.node);
    }
    if (plan.kind() != SORT && !effective_limit) {
      input.node = std::make_shared<vx::core::FilterNode>(id(),
          std::make_shared<vx::core::ConstantTypedExpr>(vx::BOOLEAN(), vx::Variant(false)), input.node);
    } else if (plan.kind() != SORT || plan.offset()) {
      const int64_t count = plan.kind() == SORT ? std::numeric_limits<int64_t>::max() - plan.offset() : effective_limit;
      input.node = std::make_shared<vx::core::LimitNode>(id(), plan.offset(), count, false, input.node);
    }
    return schema(project_prefix(std::move(input), width), plan);
  }

  BuiltPlan unnest(BuiltPlan input, const PlanNode& plan) {
    const auto column = plan.unnest_column();
    if (column >= input.fields.size() || !input.node->outputType()->childAt(column)->isArray()) invalid("UNNEST requires a LIST column");
    std::vector<Ref> replicate;
    for (std::size_t i = 0; i < input.fields.size(); ++i) if (i != column) replicate.push_back(field(input, i));
    const auto element_name = name();
    BuiltPlan expanded{std::make_shared<vx::core::UnnestNode>(id(), replicate,
        std::vector<Ref>{field(input, column)}, std::vector<std::optional<std::string>>{element_name},
        std::nullopt, std::nullopt, input.node), {}};
    auto fields = input.fields;
    if (input.fields[column].children_size() != 1) invalid("UNNEST requires typed LIST child metadata");
    fields[column] = input.fields[column].children(0);
    fields[column].set_name(input.fields[column].name());
    std::vector<ExprPtr> expressions; std::vector<std::string> names;
    for (std::size_t i = 0; i < fields.size(); ++i) {
      expressions.push_back(field(expanded, i == column ? fields.size() - 1 : i < column ? i : i - 1));
      names.push_back(name());
    }
    expanded.node = std::make_shared<vx::core::ProjectNode>(id(), names, expressions, expanded.node);
    expanded.fields = std::move(fields);
    return schema(std::move(expanded), plan);
  }

  BuiltPlan window(BuiltPlan input, const PlanNode& plan) {
    const auto width = input.fields.size();
    const auto ordinal = name();
    input.node = std::make_shared<vx::core::RowNumberNode>(id(), std::vector<Ref>{}, ordinal, std::nullopt, input.node);
    Field ordinal_field; ordinal_field.set_type(INT64); ordinal_field.set_nullable(false);
    input.fields.push_back(ordinal_field);
    for (const auto& proto : plan.windows()) {
      auto projected = refs(input); auto names = input.node->outputType()->names();
      auto before = input;
      auto binding = before;
      auto user_names = before.node->outputType()->names();
      auto user_types = before.node->outputType()->children();
      user_names.resize(width); user_types.resize(width);
      binding.expression_type = vx::ROW(user_names, user_types);
      binding.fields.resize(width);
      std::vector<Ref> partitions, sorting;
      std::vector<vx::core::SortOrder> orders;
      for (const auto& key : proto.partition_by()) {
        auto expr = expression(key, binding); names.push_back(name()); projected.push_back(expr);
        partitions.push_back(std::make_shared<vx::core::FieldAccessTypedExpr>(expr->type(), names.back()));
      }
      for (const auto& key : proto.order_by()) {
        auto expr = expression(key.expression(), binding); names.push_back(name()); projected.push_back(expr);
        sorting.push_back(std::make_shared<vx::core::FieldAccessTypedExpr>(expr->type(), names.back()));
        orders.emplace_back(!key.descending(), key.nulls_first());
      }
      std::vector<ExprPtr> arguments;
      vx::TypePtr type = vx::BIGINT();
      std::string function;
      switch (proto.function()) {
        case ROW_NUMBER: function = "row_number"; break;
        case RANK: function = "rank"; break;
        case DENSE_RANK: function = "dense_rank"; break;
        case RUNNING_SUM: {
          function = "sum";
          if (!proto.has_argument()) invalid("RUNNING_SUM argument missing");
          auto arg = expression(proto.argument(), binding);
          if (!numeric(arg->type())) invalid("RUNNING_SUM requires numeric argument");
          type = arg->type(); names.push_back(name()); projected.push_back(arg);
          arguments.push_back(std::make_shared<vx::core::FieldAccessTypedExpr>(type, names.back()));
          // Stable peer ordering is part of the PlanIR ROWS frame contract.
          sorting.push_back(std::make_shared<vx::core::FieldAccessTypedExpr>(vx::BIGINT(), ordinal));
          orders.emplace_back(true, false);
          break;
        }
        default: invalid("unsupported window function");
      }
      auto source_node = std::make_shared<vx::core::ProjectNode>(id(), names, projected, input.node);
      vx::core::WindowNode::Function fn{
          std::make_shared<vx::core::CallTypedExpr>(type, arguments, function),
          {vx::core::WindowNode::WindowType::kRows,
           vx::core::WindowNode::BoundType::kUnboundedPreceding, nullptr,
           vx::core::WindowNode::BoundType::kCurrentRow, nullptr}, false};
      const auto output_name = name();
      input.node = std::make_shared<vx::core::WindowNode>(id(), partitions, sorting, orders,
          std::vector<std::string>{output_name}, std::vector<vx::core::WindowNode::Function>{fn}, false, source_node);
      auto output_fields = before.fields;
      auto f = logical_field(type, proto.name()); f.set_nullable(proto.function() == RUNNING_SUM); output_fields.push_back(f);
      std::vector<ExprPtr> keep;
      std::vector<std::string> keep_names;
      for (std::size_t i = 0; i < before.fields.size(); ++i) { keep.push_back(field(input, i)); keep_names.push_back(before.node->outputType()->nameOf(i)); }
      keep.push_back(std::make_shared<vx::core::FieldAccessTypedExpr>(type, output_name)); keep_names.push_back(output_name);
      input.node = std::make_shared<vx::core::ProjectNode>(id(), keep_names, keep, input.node);
      input.fields = std::move(output_fields);
    }
    auto ordinal_ref = std::make_shared<vx::core::FieldAccessTypedExpr>(vx::BIGINT(), ordinal);
    input.node = std::make_shared<vx::core::OrderByNode>(id(), std::vector<Ref>{ordinal_ref},
        std::vector<vx::core::SortOrder>{{true, false}}, false, input.node);
    auto keep = refs(input); auto names = input.node->outputType()->names();
    keep.erase(keep.begin() + width); names.erase(names.begin() + width); input.fields.erase(input.fields.begin() + width);
    input.node = std::make_shared<vx::core::ProjectNode>(id(), names, keep, input.node);
    return schema(std::move(input), plan);
  }

  const QueryRequest& request_;
  vx::memory::MemoryPool* pool_;
  arrow::MemoryPool* arrow_pool_;
  const std::function<bool()>& cancelled_;
  mutable std::mutex cancellation_mutex_;
  Clock::time_point started_;
  std::uint64_t id_{0}, name_{0}, input_rows_{0}, nodes_{0}, expressions_{0};
};

class CancellationMonitor {
 public:
  CancellationMonitor(std::shared_ptr<vx::exec::Task> task, Translator& translator)
      : thread_([this, task = std::move(task), &translator] {
          while (!done_.load(std::memory_order_acquire)) {
            try { translator.check(); }
            catch (...) { task->requestCancel(); return; }
            std::this_thread::sleep_for(std::chrono::milliseconds(2));
          }
        }) {}
  ~CancellationMonitor() {
    done_.store(true, std::memory_order_release);
    if (thread_.joinable()) thread_.join();
  }
 private:
  std::atomic<bool> done_{false};
  std::thread thread_;
};

QueryRequest legacy_request(const QueryRequest& input) {
  QueryRequest result;
  result.set_version(kRelationalProtocolVersion);
  result.set_query_id(input.query_id());
  result.set_memory_limit_bytes(input.memory_limit_bytes());
  result.set_timeout_ms(input.timeout_ms());
  result.set_allow_spill(input.allow_spill());
  auto* aggregate = result.mutable_plan(); aggregate->set_kind(AGGREGATE);
  auto* values = aggregate->add_inputs(); values->set_kind(VALUES);
  auto* f = values->mutable_batch()->add_schema(); f->set_name("value"); f->set_type(INT64);
  for (auto x : input.values()) {
    auto* value = values->mutable_batch()->add_rows()->add_values(); value->set_type(INT64); value->set_int64_value(x);
  }
  auto* call = aggregate->add_aggregates(); call->set_function(input.aggregate()); call->set_name("result");
  call->mutable_argument()->set_kind(COLUMN); call->mutable_argument()->set_column_index(0);
  if (input.aggregate() == SUM) call->set_result_type(DECIMAL);
  return result;
}

}  // namespace

void configure_velox_engine(const VeloxEngineOptions& options) {
  if (options.process_memory_limit_bytes < 8ULL * 1024 * 1024 ||
      options.process_memory_limit_bytes > (1ULL << 40))
    invalid("Velox process memory limit must be between 8 MiB and 1 TiB");
  if (!options.spill_directory.empty()) {
    if (options.spill_max_bytes < 65536 || options.spill_max_bytes > (1ULL << 40))
      invalid("spill byte threshold must be between 64 KiB and 1 TiB");
    const int fd = open_spill_parent(options.spill_directory);
    close(fd);
  }
  std::lock_guard<std::mutex> guard(options_mutex);
  if (memory_manager_initialized && options.process_memory_limit_bytes !=
      configured_options.process_memory_limit_bytes)
    invalid("Velox process memory capacity cannot change after initialization");
  configured_options = options;
}

QueryResponse execute_velox_plan(const QueryRequest& request, std::uint64_t daemon_memory_limit,
                                 const std::function<bool()>& cancelled) {
  QueryResponse response;
  response.set_version(request.version()); response.set_query_id(request.query_id());
  const auto started = Clock::now();
  std::shared_ptr<vx::memory::MemoryPool> root;
  std::shared_ptr<vx::memory::MemoryPool> input_pool;
  std::unique_ptr<QueryArrowPool> arrow_pool;
  std::unique_ptr<QuerySpillDirectory> spill_directory;
  std::shared_ptr<vx::exec::Task> task;
  std::uint64_t input_rows = 0, external = 0, peak_total = 0;
  try {
    if (request.version() != kProtocolVersion && request.version() != kRelationalProtocolVersion)
      invalid("unsupported PlanIR protocol version");
    if (request.ByteSizeLong() > kMaxFrameBytes) invalid("request exceeds PlanIR frame limit");
    if (request.sources_size() > 4096) invalid("source count limit exceeded");
    const auto runtime_options = options_snapshot();
    if (request.allow_spill() && runtime_options.spill_directory.empty())
      invalid("Velox spill requires a configured restricted spill directory");
    if (cancelled && cancelled()) invalid("query cancelled");
    const auto limit = request.memory_limit_bytes() ? std::min(daemon_memory_limit, request.memory_limit_bytes()) : daemon_memory_limit;
    // Charge protobuf objects and the encoded frame conservatively outside
    // the root pool. Arrow backing buffers and Velox operators share the
    // remaining hard root-pool capacity.
    external = request.SpaceUsedLong() * 3ULL + request.ByteSizeLong() * 2ULL + 65536;
    if (request.version() == kProtocolVersion)
      external += static_cast<std::uint64_t>(request.values_size()) *
          (2ULL * (sizeof(Row) + sizeof(Value)) + 64);
    if (external >= limit || limit - external > std::numeric_limits<int64_t>::max()) invalid("query memory limit exceeded");
    initialize_velox();
    static std::atomic<std::uint64_t> serial{0};
    const auto query_name = "dugres-" + std::to_string(request.query_id()) + "-" + std::to_string(++serial);
    root = vx::memory::MemoryManager::getInstance()->addRootPool(
        query_name, limit - external, vx::exec::MemoryReclaimer::create());
    input_pool = root->addLeafChild("arrow-input");
    arrow_pool = std::make_unique<QueryArrowPool>(input_pool);
    QueryRequest legacy;
    const QueryRequest* translated = &request;
    if (request.version() == kProtocolVersion) {
      if (request.aggregate() < SUM || request.aggregate() > MAX) invalid("unsupported PlanIR aggregate");
      legacy = legacy_request(request); translated = &legacy;
    }
    if (!translated->has_plan()) invalid("relational request requires a plan");
    Translator translator(*translated, input_pool.get(), arrow_pool.get(), cancelled, started);
    translator.check();
    auto plan = translator.translate(translated->plan()); input_rows = translator.input_rows();
    std::unordered_map<std::string, std::string> query_options;
    std::optional<vx::common::SpillDiskOptions> spill_options;
    if (request.allow_spill()) {
      spill_directory = std::make_unique<QuerySpillDirectory>(runtime_options.spill_directory);
      query_options = {
          {vx::core::QueryConfig::kSpillEnabled, "true"},
          {vx::core::QueryConfig::kAggregationSpillEnabled, "true"},
          {vx::core::QueryConfig::kJoinSpillEnabled, "true"},
          {vx::core::QueryConfig::kOrderBySpillEnabled, "true"},
          {vx::core::QueryConfig::kWindowSpillEnabled, "true"},
          {vx::core::QueryConfig::kMaxSpillBytes, std::to_string(runtime_options.spill_max_bytes)},
          {vx::core::QueryConfig::kMaxSpillFileSize, "1048576"},
          {vx::core::QueryConfig::kSpillWriteBufferSize, "65536"},
          {vx::core::QueryConfig::kSpillReadBufferSize, "65536"}};
      spill_options = vx::common::SpillDiskOptions{spill_directory->path(), true, nullptr};
    }
    auto context = vx::core::QueryCtx::create(nullptr,
        vx::core::QueryConfig{std::move(query_options)}, {}, nullptr, root, nullptr, query_name);
    task = vx::exec::Task::create(query_name, vx::core::PlanFragment(plan.node), 0, context,
        vx::exec::Task::ExecutionMode::kSerial, vx::exec::Consumer{}, 0, spill_options);
    if (!task->supportSerialExecutionMode()) invalid("plan requires an unsupported external exchange execution mode");
    CancellationMonitor monitor(task, translator);
    auto* batch = response.mutable_batch();
    for (const auto& f : plan.fields) *batch->add_schema() = f;
    for (;;) {
      translator.check();
      vx::ContinueFuture ready = vx::ContinueFuture::makeEmpty();
      auto output = task->next(&ready);
      if (!output) {
        if (!ready.valid()) break;
        // Serial tasks can block while spill I/O or another pipeline makes
        // progress. Preserve cancellation/deadline checks while waiting instead
        // of treating an externally blocked task as a completed result stream.
        auto waiting = std::move(ready).via(&folly::InlineExecutor::instance());
        while (!waiting.isReady()) {
          translator.check();
          waiting.wait(std::chrono::milliseconds(2));
        }
        std::move(waiting).get();
        translator.check();
        continue;
      }
      translator.check();
      vx::VectorPtr flattened = output;
      vx::BaseVector::flattenVector(flattened);
      ArrowOptions options;
      options.flattenDictionary = true;
      options.flattenConstant = true;
      CData data;
      vx::exportToArrow(flattened, data.array, input_pool.get(), options);
      vx::exportToArrow(flattened, data.schema, options);
      auto record = unwrap(arrow::ImportRecordBatch(&data.array, &data.schema));
      for (int64_t offset = 0; offset < record->num_rows(); offset += 128) {
        translator.check();
        auto slice = record->Slice(offset, std::min<int64_t>(128, record->num_rows() - offset));
        const auto retained = external + root->usedBytes() + response.SpaceUsedLong() * 2ULL + response.ByteSizeLong();
        if (retained > limit) invalid("query memory limit exceeded while materializing result");
        preflight_batch(*slice, plan.fields, limit - retained);
        auto converted = unwrap(arrow_bridge::from_record_batch(*slice));
        peak_total = std::max<std::uint64_t>(peak_total, retained + converted.SpaceUsedLong() * 2ULL);
        if (converted.schema_size() != static_cast<int>(plan.fields.size())) invalid("Velox output schema width mismatch");
        for (int i = 0; i < converted.schema_size(); ++i)
          if (!same_field_type(converted.schema(i), plan.fields[i])) invalid("Velox output schema type mismatch");
        for (auto& row : *converted.mutable_rows()) {
          if (row.values_size() != static_cast<int>(plan.fields.size())) invalid("Velox output row width mismatch");
          for (int i = 0; i < row.values_size(); ++i) validate_output_value(row.values(i), plan.fields[i]);
          batch->add_rows()->Swap(&row);
        }
        if (response.ByteSizeLong() + 128 > kMaxFrameBytes) invalid("result exceeds PlanIR frame limit");
        const auto total = external + root->usedBytes() + response.SpaceUsedLong() * 2ULL + response.ByteSizeLong();
        peak_total = std::max<std::uint64_t>(peak_total, total);
        if (total > limit) invalid("query memory limit exceeded while materializing result");
      }
    }
    translator.check();
    if (!task->isFinished()) invalid("Velox task ended without finishing");
    std::uint64_t spilled = 0;
    for (const auto& pipeline : task->taskStats().pipelineStats)
      for (const auto& op : pipeline.operatorStats) spilled += op.spilledBytes;
    response.mutable_stats()->set_spilled_bytes(spilled);
    response.mutable_stats()->set_output_rows(batch->rows_size());
    if (request.version() == kProtocolVersion) {
      if (batch->rows_size() != 1 || batch->rows(0).values_size() != 1) invalid("unexpected legacy Velox aggregate shape");
      const auto& value = batch->rows(0).values(0);
      if (!value.is_null()) {
        std::int64_t integer = 0;
        if (value.type() == INT64) integer = value.int64_value();
        else if (value.type() == DECIMAL && value.decimal_scale() == 0) {
          if (value.string_value().empty()) integer = value.decimal_unscaled();
          else {
            const auto& text = value.string_value();
            const auto parsed = std::from_chars(text.data(), text.data() + text.size(), integer);
            if (parsed.ec != std::errc{} || parsed.ptr != text.data() + text.size()) invalid("signed integer aggregate overflow");
          }
        } else invalid("unexpected legacy Velox aggregate type");
        response.set_has_result(true); response.set_result(integer);
      }
      response.clear_batch();
    }
  } catch (const std::exception& error) {
    if (task && !task->isFinished()) {
      // Imported Arrow buffers refer to arrow_pool. Finish driver teardown
      // before that allocator and the private spill directory are destroyed.
      auto stopped = task->requestAbort();
      stopped.wait();
    }
    response.clear_batch(); response.clear_has_result();
    if (cancelled && cancelled()) response.set_error("query cancelled");
    else if (request.timeout_ms() &&
             static_cast<std::uint64_t>(std::chrono::duration_cast<std::chrono::milliseconds>(
                 Clock::now() - started).count()) >= request.timeout_ms())
      response.set_error("query timeout exceeded");
    else response.set_error(query_error(error));
  }
  response.mutable_stats()->set_input_rows(input_rows);
  response.mutable_stats()->set_peak_memory_bytes(std::max(peak_total, external + (root ? root->peakBytes() : 0)));
  response.mutable_stats()->set_elapsed_us(std::chrono::duration_cast<std::chrono::microseconds>(Clock::now() - started).count());
  return response;
}

}  // namespace dugres
