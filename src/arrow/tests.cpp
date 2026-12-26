// SPDX-License-Identifier: MIT
#include "dugres/arrow_bridge.hpp"

#include <chrono>
#include <cmath>
#include <cstdio>
#include <filesystem>
#include <iostream>
#include <limits>
#include <stdexcept>
#include <string>
#include <thread>
#include <utility>
#include <vector>
#include <unistd.h>

#include <arrow/flight/client.h>
#include <arrow/config.h>
#include <arrow/util/config.h>
#include <arrow/util/key_value_metadata.h>
#ifdef DUGRES_HAVE_ARROW_FLIGHT_SQL
#include <arrow/flight/sql/client.h>
#include <arrow/flight/sql/server.h>
#endif

namespace {
using dugres::Field;
using dugres::RowBatch;
using dugres::Type;
using dugres::Value;
namespace bridge = dugres::arrow_bridge;

void require(bool condition, const std::string& message) {
  if (!condition) throw std::runtime_error(message);
}
void ok(const arrow::Status& status, const std::string& context) {
  if (!status.ok()) throw std::runtime_error(context + ": " + status.ToString());
}
template <class T>
T take(arrow::Result<T> result, const std::string& context) {
  ok(result.status(), context);
  return std::move(result).ValueUnsafe();
}
template <class T>
void rejects(arrow::Result<T> result, const std::string& context,
             const std::string& expected = {}) {
  require(!result.ok(), context + " unexpectedly succeeded");
  if (!expected.empty()) {
    require(result.status().ToString().find(expected) != std::string::npos,
            context + " returned an unexpected error: " + result.status().ToString());
  }
}
Field field(const std::string& name, Type type, bool nullable = true, int scale = 0) {
  Field result;
  result.set_name(name);
  result.set_type(type);
  result.set_nullable(nullable);
  result.set_decimal_scale(scale);
  return result;
}
Field list_field(const std::string& name, Field child, bool nullable = true) {
  auto result = field(name, dugres::LIST, nullable);
  *result.add_children() = std::move(child);
  return result;
}
Value null(Type type) {
  Value result;
  result.set_type(type);
  result.set_is_null(true);
  return result;
}
Value integer(std::int64_t number) {
  Value result;
  result.set_type(dugres::INT64);
  result.set_int64_value(number);
  return result;
}
Value floating(double number) {
  Value result;
  result.set_type(dugres::FLOAT64);
  result.set_float64_value(number);
  return result;
}
Value text(std::string string) {
  Value result;
  result.set_type(dugres::UTF8);
  result.set_string_value(std::move(string));
  return result;
}
Value boolean(bool value) {
  Value result;
  result.set_type(dugres::BOOL);
  result.set_bool_value(value);
  return result;
}
Value decimal(std::string unscaled, int scale) {
  Value result;
  result.set_type(dugres::DECIMAL);
  result.set_string_value(std::move(unscaled));
  result.set_decimal_scale(scale);
  return result;
}
Value list(std::vector<Value> values = {}) {
  Value result;
  result.set_type(dugres::LIST);
  for (auto& value : values) *result.add_elements() = std::move(value);
  return result;
}
void row(RowBatch* batch, std::vector<Value> values) {
  auto* output = batch->add_rows();
  for (auto& value : values) *output->add_values() = std::move(value);
}

RowBatch fixture() {
  RowBatch batch;
  *batch.add_schema() = field("integer", dugres::INT64);
  *batch.add_schema() = field("double", dugres::FLOAT64);
  *batch.add_schema() = field("text", dugres::UTF8);
  *batch.add_schema() = field("boolean", dugres::BOOL);
  *batch.add_schema() = field("decimal", dugres::DECIMAL, true, 7);
  *batch.add_schema() = list_field("strings", field("item", dugres::UTF8));
  *batch.add_schema() = list_field(
      "nested", list_field("item", field("item", dugres::INT64)));
  *batch.add_schema() = list_field(
      "amounts", field("item", dugres::DECIMAL, false, 18));
  std::string unicode = "snowman \xe2\x98\x83 and \xf0\x9f\x8c\x8d";
  unicode.push_back('\0');
  unicode += "after NUL";
  row(&batch, {
      integer(std::numeric_limits<std::int64_t>::min()), floating(-0.0), text(unicode),
      boolean(false), decimal("99999999999999999999999999999999999999", 7),
      list({text("first"), null(dugres::UTF8), text("")}),
      list({list({integer(1), null(dugres::INT64)}), list(), null(dugres::LIST)}),
      list({decimal("12345678901234567890123456789012345678", 18), decimal("-1", 18)})});
  row(&batch, {
      integer(std::numeric_limits<std::int64_t>::max()),
      floating(std::numeric_limits<double>::max()), text(""), boolean(true),
      decimal("-99999999999999999999999999999999999999", 7),
      list(), list(), null(dugres::LIST)});
  row(&batch, {null(dugres::INT64), null(dugres::FLOAT64), null(dugres::UTF8),
               null(dugres::BOOL), null(dugres::DECIMAL), null(dugres::LIST),
               null(dugres::LIST), list()});
  return batch;
}

void same(const RowBatch& expected, const RowBatch& actual,
          const std::string& context) {
  auto left = take(bridge::to_record_batch(expected), context + " expected conversion");
  auto right = take(bridge::to_record_batch(actual), context + " actual conversion");
  require(left->Equals(*right), context + " changed Arrow schema, nulls or exact values");
  require(expected.schema_size() == actual.schema_size(), context + " changed schema width");
  for (int i = 0; i < expected.schema_size(); ++i) {
    require(expected.schema(i).SerializeAsString() == actual.schema(i).SerializeAsString(),
            context + " changed recursive field metadata at column " + std::to_string(i));
  }
}

void conversion_and_ipc() {
  const auto batch = fixture();
  auto converted = take(bridge::to_record_batch(batch), "to Arrow");
  ok(converted->ValidateFull(), "full Arrow validation");
  auto roundtrip = take(bridge::from_record_batch(*converted), "from Arrow");
  same(batch, roundtrip, "Arrow roundtrip");
  require(roundtrip.rows(0).values(4).string_value() ==
              "99999999999999999999999999999999999999",
          "DECIMAL128 lost its exact 38 digit unscaled integer");
  require(roundtrip.rows(0).values(4).decimal_scale() == 7,
          "DECIMAL128 lost its scale");
  require(std::signbit(roundtrip.rows(0).values(1).float64_value()),
          "FLOAT64 lost negative zero");
  require(roundtrip.rows(0).values(2).string_value() == batch.rows(0).values(2).string_value(),
          "UTF8 lost Unicode or embedded NUL");
  require(!roundtrip.rows(1).values(5).is_null() &&
              roundtrip.rows(1).values(5).elements_size() == 0 &&
              roundtrip.rows(2).values(5).is_null(),
          "LIST empty and NULL became indistinguishable");

  auto buffer = take(bridge::write_ipc(batch), "write Arrow IPC");
  same(batch, take(bridge::read_ipc(buffer), "read Arrow IPC"), "IPC roundtrip");
  rejects(bridge::read_ipc(arrow::SliceBuffer(buffer, 0, buffer->size() / 2)),
          "truncated Arrow IPC");
  rejects(bridge::read_ipc(arrow::Buffer::FromString("not Arrow IPC")), "invalid Arrow IPC");
  rejects(bridge::read_ipc(nullptr), "null Arrow IPC input");

  auto empty = batch;
  empty.clear_rows();
  same(empty, take(bridge::read_ipc(take(bridge::write_ipc(empty), "write empty IPC")),
                   "read empty IPC"), "typed empty IPC roundtrip");
}

void validation_errors() {
  RowBatch ambiguous;
  *ambiguous.add_schema() = field("untyped", dugres::LIST);
  row(&ambiguous, {list()});
  rejects(bridge::to_record_batch(ambiguous), "ambiguous empty LIST", "ambiguous LIST");
  ambiguous.mutable_rows(0)->mutable_values(0)->set_is_null(true);
  rejects(bridge::to_record_batch(ambiguous), "ambiguous NULL LIST", "ambiguous LIST");

  RowBatch inferred;
  *inferred.add_schema() = field("legacy_list", dugres::LIST);
  row(&inferred, {list({integer(7), null(dugres::INT64)})});
  auto inferred_arrow = take(bridge::to_record_batch(inferred), "legacy LIST inference");
  auto inferred_back = take(bridge::from_record_batch(*inferred_arrow), "legacy LIST result");
  require(inferred_back.schema(0).children_size() == 1 &&
              inferred_back.schema(0).children(0).type() == dugres::INT64,
          "legacy LIST inference lost the declared element type");
  row(&inferred, {list({text("mixed")})});
  rejects(bridge::to_record_batch(inferred), "mixed LIST elements", "value type differs");

  auto invalid = fixture();
  invalid.mutable_schema(0)->set_nullable(false);
  rejects(bridge::to_record_batch(invalid), "NULL in required scalar", "non-nullable");
  invalid = fixture();
  invalid.mutable_rows(0)->mutable_values(7)->mutable_elements(0)->CopyFrom(null(dugres::DECIMAL));
  rejects(bridge::to_record_batch(invalid), "NULL in required list element", "non-nullable");
  invalid = fixture();
  invalid.mutable_rows(0)->mutable_values()->RemoveLast();
  rejects(bridge::to_record_batch(invalid), "row width mismatch", "row width");
  invalid = fixture();
  invalid.mutable_rows(0)->mutable_values(0)->set_type(dugres::UTF8);
  rejects(bridge::to_record_batch(invalid), "scalar type mismatch", "value type differs");

  for (int scale : {-1, 19}) {
    invalid = fixture();
    invalid.mutable_schema(4)->set_decimal_scale(scale);
    rejects(bridge::to_record_batch(invalid), "invalid decimal scale", "scale");
  }
  invalid = fixture();
  invalid.mutable_rows(0)->mutable_values(4)->set_decimal_scale(8);
  rejects(bridge::to_record_batch(invalid), "decimal scale mismatch", "scale differs");
  invalid = fixture();
  invalid.mutable_rows(0)->mutable_values(4)->set_string_value("100000000000000000000000000000000000000");
  rejects(bridge::to_record_batch(invalid), "decimal precision overflow", "38 digits");
  for (const std::string malformed : {"01", "-0", "1.5", "1e3", "+1"}) {
    invalid = fixture();
    invalid.mutable_rows(0)->mutable_values(4)->set_string_value(malformed);
    rejects(bridge::to_record_batch(invalid), "noncanonical decimal " + malformed, "canonical");
  }
  invalid = fixture();
  invalid.mutable_schema(6)->add_children()->set_type(dugres::INT64);
  rejects(bridge::to_record_batch(invalid), "multiple LIST children", "exactly one");
  invalid = fixture();
  invalid.mutable_rows(0)->mutable_values(2)->set_string_value(std::string(1, '\xff'));
  rejects(bridge::to_record_batch(invalid), "invalid UTF8");

  arrow::Int32Builder builder;
  ok(builder.Append(1), "unsupported Arrow type fixture");
  auto array = take(builder.Finish(), "unsupported Arrow array");
  auto unsupported = arrow::RecordBatch::Make(
      arrow::schema({arrow::field("smallint", arrow::int32())}), 1, {array});
  rejects(bridge::from_record_batch(*unsupported), "unsupported Arrow INT32", "cannot be represented");

  // Parquet preserves logical LIST names in field metadata. Treat that
  // metadata as untrusted and check it against the actual Arrow arrays.
  auto valid = take(bridge::to_record_batch(fixture()), "metadata validation fixture");
  for (const auto& encoded : {std::string("not a protobuf"),
                              field("integer", dugres::UTF8).SerializeAsString()}) {
    auto forged_field = valid->schema()->field(0)->WithMetadata(
        arrow::key_value_metadata({"dugres.plan_ir.field"}, {encoded}));
    auto forged_schema = take(valid->schema()->SetField(0, forged_field), "forged metadata schema");
    auto forged = arrow::RecordBatch::Make(forged_schema, valid->num_rows(), valid->columns());
    rejects(bridge::from_record_batch(*forged), "invalid logical metadata", "metadata");
  }
}

class TemporaryParquet {
 public:
  TemporaryParquet() {
    auto pattern = (std::filesystem::temp_directory_path() / "dugres-arrow-XXXXXX").string();
    std::vector<char> writable(pattern.begin(), pattern.end());
    writable.push_back('\0');
    const int descriptor = ::mkstemp(writable.data());
    if (descriptor < 0) throw std::runtime_error("creating temporary Parquet file failed");
    ::close(descriptor);
    path_ = writable.data();
  }
  ~TemporaryParquet() { std::remove(path_.c_str()); }
  const std::string& path() const { return path_; }
 private:
  std::string path_;
};

void parquet_roundtrip() {
  TemporaryParquet temporary;
  auto batch = fixture();
  ok(bridge::write_parquet(batch, temporary.path()), "write real Parquet");
  same(batch, take(bridge::read_parquet(temporary.path()), "read real Parquet"),
       "Parquet roundtrip");
  batch.clear_rows();
  ok(bridge::write_parquet(batch, temporary.path()), "write empty Parquet");
  same(batch, take(bridge::read_parquet(temporary.path()), "read empty Parquet"),
       "typed empty Parquet roundtrip");
}

class TestFlightServer final : public arrow::flight::FlightServerBase {
 public:
  explicit TestFlightServer(RowBatch batch) : batch_(std::move(batch)) {}
  arrow::Status DoGet(const arrow::flight::ServerCallContext&,
                      const arrow::flight::Ticket& ticket,
                      std::unique_ptr<arrow::flight::FlightDataStream>* stream) override {
    if (ticket.ticket != "typed-record-batch") return arrow::Status::Invalid("unknown test ticket");
    ARROW_ASSIGN_OR_RAISE(*stream, bridge::make_flight_stream(batch_));
    return arrow::Status::OK();
  }
 private:
  RowBatch batch_;
};

class RunningFlight {
 public:
  explicit RunningFlight(arrow::flight::FlightServerBase& server) : server_(server) {
    auto location = take(arrow::flight::Location::ForGrpcTcp("127.0.0.1", 0), "Flight listen location");
    ok(server_.Init(arrow::flight::FlightServerOptions(location)), "initialize real Flight server");
    thread_ = std::thread([this] { serve_status_ = server_.Serve(); });
  }
  ~RunningFlight() {
    if (thread_.joinable()) {
      (void)server_.Shutdown();
      thread_.join();
    }
  }
  int port() const { return server_.port(); }
  void finish() {
    ok(server_.Shutdown(), "shutdown Flight server");
    thread_.join();
    ok(serve_status_, "serve Flight requests");
  }
 private:
  arrow::flight::FlightServerBase& server_;
  arrow::Status serve_status_;
  std::thread thread_;
};

void flight_roundtrip() {
  const auto batch = fixture();
  TestFlightServer implementation(batch);
  RunningFlight server(implementation);
  require(server.port() > 0, "Flight server did not bind an ephemeral localhost port");
  auto location = take(arrow::flight::Location::ForGrpcTcp("127.0.0.1", server.port()),
                       "Flight client location");
  auto client = take(arrow::flight::FlightClient::Connect(location), "connect real Flight client");
  arrow::flight::FlightCallOptions options;
  options.timeout = std::chrono::seconds(5);
  auto reader = take(client->DoGet(options, arrow::flight::Ticket("typed-record-batch")),
                     "Flight DoGet");
  auto table = take(reader->ToTable(), "receive Flight table");
  auto expected = take(arrow::Table::FromRecordBatches(
      {take(bridge::to_record_batch(batch), "expected Flight Arrow batch")}), "expected Flight table");
  require(expected->Equals(*table), "Flight transport changed exact Arrow schema, values or nulls");
  ok(client->Close(), "close Flight client");
  server.finish();
}
#ifdef DUGRES_HAVE_ARROW_FLIGHT_SQL
class TestFlightSqlServer final : public arrow::flight::sql::FlightSqlServerBase {
 public:
  explicit TestFlightSqlServer(RowBatch batch) : batch_(std::move(batch)) {}
  arrow::Result<std::unique_ptr<arrow::flight::FlightInfo>> GetFlightInfoStatement(
      const arrow::flight::ServerCallContext&,
      const arrow::flight::sql::StatementQuery& command,
      const arrow::flight::FlightDescriptor& descriptor) override {
    if (command.query != "SELECT * FROM typed_fixture") {
      return arrow::Status::Invalid("unexpected Flight SQL test statement");
    }
    ARROW_ASSIGN_OR_RAISE(auto batch, bridge::to_record_batch(batch_));
    ARROW_ASSIGN_OR_RAISE(auto ticket,
        arrow::flight::sql::CreateStatementQueryTicket("typed-statement"));
    arrow::flight::FlightEndpoint endpoint;
    endpoint.ticket = arrow::flight::Ticket(std::move(ticket));
    ARROW_ASSIGN_OR_RAISE(auto info, arrow::flight::FlightInfo::Make(
        *batch->schema(), descriptor, {endpoint}, batch->num_rows(), -1));
    return std::make_unique<arrow::flight::FlightInfo>(std::move(info));
  }
  arrow::Result<std::unique_ptr<arrow::flight::FlightDataStream>> DoGetStatement(
      const arrow::flight::ServerCallContext&,
      const arrow::flight::sql::StatementQueryTicket& command) override {
    if (command.statement_handle != "typed-statement") {
      return arrow::Status::Invalid("unexpected Flight SQL statement handle");
    }
    return bridge::make_flight_stream(batch_);
  }
 private:
  RowBatch batch_;
};

void flight_sql_roundtrip() {
  const auto batch = fixture();
  TestFlightSqlServer implementation(batch);
  RunningFlight server(implementation);
  auto location = take(arrow::flight::Location::ForGrpcTcp("127.0.0.1", server.port()),
                       "Flight SQL client location");
  std::shared_ptr<arrow::flight::FlightClient> transport = take(
      arrow::flight::FlightClient::Connect(location), "connect real Flight SQL transport");
  arrow::flight::sql::FlightSqlClient client(transport);
  arrow::flight::FlightCallOptions options;
  options.timeout = std::chrono::seconds(5);
  // Execute uses the upstream protobuf command encoder. The server base class
  // decodes it and dispatches GetFlightInfoStatement; DoGet dispatches the
  // upstream statement ticket through DoGetStatement over real localhost gRPC.
  auto info = take(client.Execute(options, "SELECT * FROM typed_fixture"),
                   "Flight SQL Execute statement");
  require(info->endpoints().size() == 1, "Flight SQL returned no statement endpoint");
  require(info->total_records() == batch.rows_size(), "Flight SQL lost result row count");
  auto reader = take(client.DoGet(options, info->endpoints()[0].ticket),
                     "Flight SQL statement DoGet");
  auto table = take(reader->ToTable(), "receive Flight SQL table");
  auto expected = take(arrow::Table::FromRecordBatches(
      {take(bridge::to_record_batch(batch), "expected Flight SQL Arrow batch")}),
      "expected Flight SQL table");
  require(expected->Equals(*table), "Flight SQL changed exact Arrow schema, values or nulls");
  ok(client.Close(), "close Flight SQL client");
  server.finish();
}
#endif
}  // namespace

int main() {
  try {
    require(arrow::GetBuildInfo().version_string == ARROW_VERSION_STRING,
            "Arrow C++ headers and loaded binary have different versions");
    conversion_and_ipc();
    validation_errors();
    parquet_roundtrip();
    flight_roundtrip();
#ifdef DUGRES_HAVE_ARROW_FLIGHT_SQL
    flight_sql_roundtrip();
    std::cout << "Arrow Flight SQL C++ Execute/DoGet protocol test passed\n";
#endif
    std::cout << "Arrow C++ conversion, IPC, Parquet and localhost Flight tests passed\n";
    return 0;
  } catch (const std::exception& error) {
    std::cerr << "Arrow bridge test failed: " << error.what() << '\n';
    return 1;
  }
}
