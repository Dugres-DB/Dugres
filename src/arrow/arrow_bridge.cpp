// SPDX-License-Identifier: MIT
#include "dugres/arrow_bridge.hpp"

#include <algorithm>
#include <charconv>
#include <limits>
#include <string_view>
#include <vector>

#include <arrow/io/api.h>
#include <arrow/ipc/api.h>
#include <arrow/util/decimal.h>
#include <arrow/util/key_value_metadata.h>
#include <parquet/arrow/reader.h>
#include <parquet/arrow/writer.h>

namespace dugres::arrow_bridge {
namespace {

constexpr int kMaxDepth = 32;
constexpr std::string_view kFieldMetadata = "dugres.plan_ir.field";

bool same_layout(const Field& left, const Field& right) {
  if (left.type() != right.type() || left.nullable() != right.nullable() ||
      left.decimal_scale() != right.decimal_scale() ||
      left.children_size() != right.children_size()) return false;
  for (int i = 0; i < left.children_size(); ++i) {
    if (!same_layout(left.children(i), right.children(i))) return false;
  }
  return true;
}

arrow::Status validate_scale(int scale) {
  if (scale < 0 || scale > 18) {
    return arrow::Status::Invalid("PlanIR DECIMAL scale must be between 0 and 18");
  }
  return arrow::Status::OK();
}

arrow::Result<std::shared_ptr<arrow::DataType>> arrow_type(const Field& field,
                                                        int depth) {
  if (depth > kMaxDepth) return arrow::Status::Invalid("LIST nesting exceeds 32");
  if (field.type() != LIST && field.children_size() != 0) {
    return arrow::Status::Invalid("only LIST fields can have children");
  }
  switch (field.type()) {
    case INT64: return arrow::int64();
    case FLOAT64: return arrow::float64();
    case UTF8: return arrow::utf8();
    case BOOL: return arrow::boolean();
    case DECIMAL:
      ARROW_RETURN_NOT_OK(validate_scale(field.decimal_scale()));
      return arrow::decimal128(38, field.decimal_scale());
    case LIST: {
      if (field.children_size() != 1) {
        return arrow::Status::Invalid("LIST requires exactly one typed child");
      }
      const auto& child = field.children(0);
      ARROW_ASSIGN_OR_RAISE(auto type, arrow_type(child, depth + 1));
      return arrow::list(arrow::field(child.name(), type, child.nullable()));
    }
    default: return arrow::Status::NotImplemented("unsupported PlanIR type ",
                                                 Type_Name(field.type()));
  }
}

// Old senders omit Field.children. Infer only types that the values actually
// declare; an empty list cannot manufacture an element type.
arrow::Status infer_field(Field* field, const std::vector<const Value*>& values,
                         int depth) {
  if (depth > kMaxDepth) return arrow::Status::Invalid("LIST nesting exceeds 32");
  if (field->type() != LIST) return arrow::Status::OK();
  if (field->children_size() > 1) {
    return arrow::Status::Invalid("LIST requires exactly one typed child");
  }
  std::vector<const Value*> elements;
  for (const auto* value : values) {
    if (value->is_null()) continue;
    for (const auto& element : value->elements()) elements.push_back(&element);
  }
  if (field->children_size() == 0) {
    const Value* witness = nullptr;
    for (const auto* element : elements) {
      if (element->type() != TYPE_UNSPECIFIED) { witness = element; break; }
    }
    if (!witness) {
      return arrow::Status::Invalid("ambiguous LIST element type; supply Field.children");
    }
    auto* child = field->add_children();
    child->set_name("item");
    child->set_type(witness->type());
    child->set_nullable(true);
    if (witness->type() == DECIMAL) child->set_decimal_scale(witness->decimal_scale());
  }
  return infer_field(field->mutable_children(0), elements, depth + 1);
}

arrow::Result<arrow::Decimal128> decimal_value(const Value& value, int scale) {
  if (value.decimal_scale() != scale) {
    return arrow::Status::Invalid("DECIMAL value scale differs from schema scale");
  }
  const std::string text = value.string_value().empty()
                               ? std::to_string(value.decimal_unscaled())
                               : value.string_value();
  const auto offset = !text.empty() && text.front() == '-' ? 1u : 0u;
  if (offset == text.size() || text.size() - offset > 38 ||
      (text.size() - offset > 1 && text[offset] == '0') || text == "-0" ||
      !std::all_of(text.begin() + offset, text.end(),
                   [](char c) { return c >= '0' && c <= '9'; })) {
    return arrow::Status::Invalid("DECIMAL requires canonical unscaled text of at most 38 digits");
  }
  ARROW_ASSIGN_OR_RAISE(auto result, arrow::Decimal128::FromString(text));
  if (!result.FitsInPrecision(38)) {
    return arrow::Status::Invalid("DECIMAL exceeds DECIMAL128 precision 38");
  }
  return result;
}

arrow::Status append_value(const Value& value, const Field& field,
                           arrow::ArrayBuilder* builder, int depth) {
  if (depth > kMaxDepth) return arrow::Status::Invalid("LIST nesting exceeds 32");
  if (value.type() != field.type() &&
      !(value.is_null() && value.type() == TYPE_UNSPECIFIED)) {
    return arrow::Status::Invalid("value type differs from schema for field ", field.name());
  }
  if (value.is_null()) {
    if (!field.nullable()) {
      return arrow::Status::Invalid("NULL in non-nullable field ", field.name());
    }
    return builder->AppendNull();
  }
  switch (field.type()) {
    case INT64: return static_cast<arrow::Int64Builder*>(builder)->Append(value.int64_value());
    case FLOAT64: return static_cast<arrow::DoubleBuilder*>(builder)->Append(value.float64_value());
    case UTF8: return static_cast<arrow::StringBuilder*>(builder)->Append(value.string_value());
    case BOOL: return static_cast<arrow::BooleanBuilder*>(builder)->Append(value.bool_value());
    case DECIMAL: {
      ARROW_ASSIGN_OR_RAISE(auto number, decimal_value(value, field.decimal_scale()));
      return static_cast<arrow::Decimal128Builder*>(builder)->Append(number);
    }
    case LIST: {
      auto* list = static_cast<arrow::ListBuilder*>(builder);
      ARROW_RETURN_NOT_OK(list->Append());
      for (const auto& element : value.elements()) {
        ARROW_RETURN_NOT_OK(append_value(element, field.children(0),
                                         list->value_builder(), depth + 1));
      }
      return arrow::Status::OK();
    }
    default: return arrow::Status::NotImplemented("unsupported PlanIR value type");
  }
}

arrow::Result<Field> plan_field(const arrow::Field& field, int depth) {
  if (depth > kMaxDepth) return arrow::Status::Invalid("LIST nesting exceeds 32");
  Field output;
  output.set_name(field.name());
  output.set_nullable(field.nullable());
  switch (field.type()->id()) {
    case arrow::Type::INT64: output.set_type(INT64); break;
    case arrow::Type::DOUBLE: output.set_type(FLOAT64); break;
    case arrow::Type::STRING: output.set_type(UTF8); break;
    case arrow::Type::BOOL: output.set_type(BOOL); break;
    case arrow::Type::DECIMAL128: {
      const auto& decimal = static_cast<const arrow::Decimal128Type&>(*field.type());
      ARROW_RETURN_NOT_OK(validate_scale(decimal.scale()));
      output.set_type(DECIMAL);
      output.set_decimal_scale(decimal.scale());
      break;
    }
    case arrow::Type::LIST: {
      const auto& list = static_cast<const arrow::ListType&>(*field.type());
      ARROW_ASSIGN_OR_RAISE(auto child, plan_field(*list.value_field(), depth + 1));
      output.set_type(LIST);
      *output.add_children() = std::move(child);
      break;
    }
    default: return arrow::Status::NotImplemented("Arrow type cannot be represented by PlanIR: ",
                                                 field.type()->ToString());
  }
  // Parquet can normalize LIST child names. Preserve the original recursive
  // PlanIR schema as Arrow metadata, and accept it only when it agrees with
  // the actual physical types and every level of nullability.
  if (field.metadata() && field.metadata()->Contains(kFieldMetadata)) {
    ARROW_ASSIGN_OR_RAISE(auto encoded, field.metadata()->Get(kFieldMetadata));
    Field declared;
    if (!declared.ParseFromString(encoded)) {
      return arrow::Status::Invalid("malformed PlanIR Arrow field metadata");
    }
    ARROW_ASSIGN_OR_RAISE(auto declared_type, arrow_type(declared, depth));
    if (declared.name() != field.name() || !same_layout(declared, output) ||
        !declared_type->Equals(field.type())) {
      return arrow::Status::Invalid("PlanIR Arrow field metadata disagrees with physical schema");
    }
    return declared;
  }
  return output;
}

arrow::Status extract_value(const arrow::Array& array, int64_t index,
                            const Field& field, Value* output, int depth) {
  if (depth > kMaxDepth) return arrow::Status::Invalid("LIST nesting exceeds 32");
  output->set_type(field.type());
  if (array.IsNull(index)) {
    if (!field.nullable()) return arrow::Status::Invalid("NULL in non-nullable Arrow field");
    output->set_is_null(true);
    return arrow::Status::OK();
  }
  switch (field.type()) {
    case INT64:
      output->set_int64_value(static_cast<const arrow::Int64Array&>(array).Value(index)); break;
    case FLOAT64:
      output->set_float64_value(static_cast<const arrow::DoubleArray&>(array).Value(index)); break;
    case UTF8:
      output->set_string_value(static_cast<const arrow::StringArray&>(array).GetString(index)); break;
    case BOOL:
      output->set_bool_value(static_cast<const arrow::BooleanArray&>(array).Value(index)); break;
    case DECIMAL: {
      const auto& decimals = static_cast<const arrow::Decimal128Array&>(array);
      // Decimal128Array stores an exact 16-byte unscaled integer. GetScalar
      // exposes it without converting through floating point or scaled text.
      ARROW_ASSIGN_OR_RAISE(auto scalar, decimals.GetScalar(index));
      const auto& number = static_cast<const arrow::Decimal128Scalar&>(*scalar).value;
      const auto integer_text = number.ToIntegerString();
      if (!number.FitsInPrecision(38)) return arrow::Status::Invalid("DECIMAL exceeds precision 38");
      std::int64_t integer = 0;
      const auto parsed = std::from_chars(integer_text.data(), integer_text.data() + integer_text.size(), integer);
      if (parsed.ec == std::errc{} && parsed.ptr == integer_text.data() + integer_text.size()) {
        output->set_decimal_unscaled(integer);
      } else {
        output->set_string_value(integer_text);
      }
      output->set_decimal_scale(field.decimal_scale());
      break;
    }
    case LIST: {
      const auto& list = static_cast<const arrow::ListArray&>(array);
      for (int64_t i = list.value_offset(index);
           i < list.value_offset(index) + list.value_length(index); ++i) {
        ARROW_RETURN_NOT_OK(extract_value(*list.values(), i, field.children(0),
                                          output->add_elements(), depth + 1));
      }
      break;
    }
    default: return arrow::Status::NotImplemented("unsupported PlanIR extraction type");
  }
  return arrow::Status::OK();
}

arrow::Result<RowBatch> consume_reader(arrow::RecordBatchReader* reader) {
  RowBatch output;
  for (const auto& field : reader->schema()->fields()) {
    ARROW_ASSIGN_OR_RAISE(auto converted, plan_field(*field, 0));
    *output.add_schema() = std::move(converted);
  }
  for (;;) {
    ARROW_ASSIGN_OR_RAISE(auto next, reader->Next());
    if (!next) break;
    ARROW_ASSIGN_OR_RAISE(auto converted, from_record_batch(*next));
    for (auto& row : *converted.mutable_rows()) *output.add_rows() = std::move(row);
  }
  return output;
}

}  // namespace

arrow::Result<std::shared_ptr<arrow::RecordBatch>> to_record_batch(
    const RowBatch& batch, arrow::MemoryPool* pool) {
  if (!pool) return arrow::Status::Invalid("missing Arrow memory pool");
  for (const auto& row : batch.rows()) {
    if (row.values_size() != batch.schema_size()) {
      return arrow::Status::Invalid("row width differs from schema width");
    }
  }
  std::vector<std::shared_ptr<arrow::Field>> fields;
  std::vector<std::shared_ptr<arrow::Array>> columns;
  for (int column = 0; column < batch.schema_size(); ++column) {
    auto field = batch.schema(column);
    std::vector<const Value*> values;
    for (const auto& row : batch.rows()) values.push_back(&row.values(column));
    ARROW_RETURN_NOT_OK(infer_field(&field, values, 0));
    ARROW_ASSIGN_OR_RAISE(auto type, arrow_type(field, 0));
    auto metadata = arrow::key_value_metadata(
        {std::string(kFieldMetadata)}, {field.SerializeAsString()});
    fields.push_back(arrow::field(field.name(), type, field.nullable(), std::move(metadata)));
    ARROW_ASSIGN_OR_RAISE(auto builder, arrow::MakeBuilder(type, pool));
    for (const auto* value : values) ARROW_RETURN_NOT_OK(append_value(*value, field, builder.get(), 0));
    ARROW_ASSIGN_OR_RAISE(auto array, builder->Finish());
    columns.push_back(std::move(array));
  }
  auto result = arrow::RecordBatch::Make(arrow::schema(std::move(fields)),
                                        batch.rows_size(), std::move(columns));
  ARROW_RETURN_NOT_OK(result->ValidateFull());
  return result;
}

arrow::Result<RowBatch> from_record_batch(const arrow::RecordBatch& batch) {
  ARROW_RETURN_NOT_OK(batch.ValidateFull());
  RowBatch output;
  for (const auto& field : batch.schema()->fields()) {
    ARROW_ASSIGN_OR_RAISE(auto converted, plan_field(*field, 0));
    *output.add_schema() = std::move(converted);
  }
  for (int64_t row = 0; row < batch.num_rows(); ++row) {
    auto* result = output.add_rows();
    for (int column = 0; column < batch.num_columns(); ++column) {
      ARROW_RETURN_NOT_OK(extract_value(*batch.column(column), row, output.schema(column),
                                        result->add_values(), 0));
    }
  }
  return output;
}

arrow::Result<std::shared_ptr<arrow::Buffer>> write_ipc(const RowBatch& batch) {
  ARROW_ASSIGN_OR_RAISE(auto converted, to_record_batch(batch));
  ARROW_ASSIGN_OR_RAISE(auto sink, arrow::io::BufferOutputStream::Create());
  ARROW_ASSIGN_OR_RAISE(auto writer, arrow::ipc::MakeStreamWriter(sink, converted->schema()));
  ARROW_RETURN_NOT_OK(writer->WriteRecordBatch(*converted));
  ARROW_RETURN_NOT_OK(writer->Close());
  return sink->Finish();
}

arrow::Result<RowBatch> read_ipc(const std::shared_ptr<arrow::Buffer>& buffer) {
  if (!buffer) return arrow::Status::Invalid("missing Arrow IPC buffer");
  auto source = std::make_shared<arrow::io::BufferReader>(buffer);
  ARROW_ASSIGN_OR_RAISE(auto reader, arrow::ipc::RecordBatchStreamReader::Open(source));
  return consume_reader(reader.get());
}

arrow::Status write_parquet(const RowBatch& batch, const std::string& path) {
  ARROW_ASSIGN_OR_RAISE(auto converted, to_record_batch(batch));
  ARROW_ASSIGN_OR_RAISE(auto table, arrow::Table::FromRecordBatches({converted}));
  ARROW_ASSIGN_OR_RAISE(auto sink, arrow::io::FileOutputStream::Open(path));
  parquet::ArrowWriterProperties::Builder properties;
  properties.store_schema();
  ARROW_RETURN_NOT_OK(parquet::arrow::WriteTable(
      *table, arrow::default_memory_pool(), sink,
      std::max<int64_t>(1, table->num_rows()), parquet::default_writer_properties(),
      properties.build()));
  return sink->Close();
}

arrow::Result<RowBatch> read_parquet(const std::string& path) {
  ARROW_ASSIGN_OR_RAISE(auto source, arrow::io::ReadableFile::Open(path));
  ARROW_ASSIGN_OR_RAISE(auto file, parquet::arrow::OpenFile(source, arrow::default_memory_pool()));
  ARROW_ASSIGN_OR_RAISE(auto reader, file->GetRecordBatchReader());
  return consume_reader(reader.get());
}

arrow::Result<std::unique_ptr<arrow::flight::FlightDataStream>> make_flight_stream(
    const RowBatch& batch) {
  ARROW_ASSIGN_OR_RAISE(auto converted, to_record_batch(batch));
  ARROW_ASSIGN_OR_RAISE(auto reader, arrow::RecordBatchReader::Make({converted}, converted->schema()));
  return std::make_unique<arrow::flight::RecordBatchStream>(reader);
}

}  // namespace dugres::arrow_bridge
