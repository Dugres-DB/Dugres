# SPDX-License-Identifier: MIT
# Build Apache Arrow's unmodified Flight SQL C++ component against the selected
# Arrow C++ installation. This is useful for pyarrow distributions, which ship
# Arrow/Flight/Parquet but omit the separate Flight SQL library and headers.
# Include after resolving _dugres_arrow/_dugres_flight and before requiring SQL.
set(DUGRES_ARROW_SOURCE_ROOT "" CACHE PATH "Matching Apache Arrow source checkout for Flight SQL")

if(NOT DUGRES_ARROW_SOURCE_ROOT OR _dugres_flight_sql)
  return()
endif()

get_filename_component(_dugres_arrow_source_root "${DUGRES_ARROW_SOURCE_ROOT}" REALPATH)
set(_dugres_arrow_cpp_source "${_dugres_arrow_source_root}/cpp/src")
set(_dugres_flight_sql_source "${_dugres_arrow_cpp_source}/arrow/flight/sql")
set(_dugres_flight_sql_proto "${_dugres_arrow_source_root}/format/FlightSql.proto")
foreach(required "cpp/CMakeLists.txt" "format/FlightSql.proto"
                 "cpp/src/arrow/flight/sql/CMakeLists.txt"
                 "cpp/src/arrow/flight/sql/server.h"
                 "cpp/src/arrow/flight/serialization_internal.h")
  if(NOT EXISTS "${_dugres_arrow_source_root}/${required}")
    message(FATAL_ERROR "DUGRES_ARROW_SOURCE_ROOT is missing ${required}")
  endif()
endforeach()
file(STRINGS "${_dugres_arrow_source_root}/cpp/CMakeLists.txt"
  _dugres_arrow_source_version_line REGEX "^set\\(ARROW_VERSION \"")
string(REGEX REPLACE ".*\"([^\"]+)\".*" "\\1"
  _dugres_arrow_source_version "${_dugres_arrow_source_version_line}")
if(NOT _dugres_arrow_source_version STREQUAL DUGRES_ARROW_VERSION)
  message(FATAL_ERROR "Flight SQL source ${_dugres_arrow_source_version} does not match selected Arrow C++ ${DUGRES_ARROW_VERSION}")
endif()
if(NOT _dugres_arrow OR NOT _dugres_flight)
  message(FATAL_ERROR "Resolve Arrow C++ and Flight before building Flight SQL")
endif()

find_package(Protobuf REQUIRED)
if(NOT TARGET protobuf::protoc)
  message(FATAL_ERROR "Building Arrow Flight SQL requires the real protobuf::protoc compiler target")
endif()

set(_dugres_flight_sql_generated_include "${CMAKE_CURRENT_BINARY_DIR}/flight_sql_generated")
set(_dugres_flight_sql_generated_dir "${_dugres_flight_sql_generated_include}/arrow/flight/sql")
set(_dugres_flight_sql_generated_header "${_dugres_flight_sql_generated_dir}/FlightSql.pb.h")
set(_dugres_flight_sql_generated_source "${_dugres_flight_sql_generated_dir}/FlightSql.pb.cc")
set(_dugres_flight_sql_protoc_arguments)
if(Protobuf_VERSION VERSION_LESS 3.15)
  list(APPEND _dugres_flight_sql_protoc_arguments --experimental_allow_proto3_optional)
endif()
add_custom_command(
  OUTPUT "${_dugres_flight_sql_generated_header}" "${_dugres_flight_sql_generated_source}"
  COMMAND ${CMAKE_COMMAND} -E make_directory "${_dugres_flight_sql_generated_dir}"
  COMMAND protobuf::protoc
    "-I${_dugres_arrow_source_root}/format"
    "--cpp_out=dllexport_decl=ARROW_FLIGHT_SQL_EXPORT:${_dugres_flight_sql_generated_dir}"
    ${_dugres_flight_sql_protoc_arguments} "${_dugres_flight_sql_proto}"
  DEPENDS "${_dugres_flight_sql_proto}" protobuf::protoc
  VERBATIM)
add_custom_target(dugres_flight_sql_protobuf
  DEPENDS "${_dugres_flight_sql_generated_header}" "${_dugres_flight_sql_generated_source}")

# Keep this list synchronized with the matching upstream component's
# ARROW_FLIGHT_SQL_SRCS. protocol_internal.cc includes FlightSql.pb.cc itself;
# compiling that generated file separately would define the protocol twice.
set(_dugres_flight_sql_sources)
foreach(source server.cc sql_info_internal.cc column_metadata.cc client.cc
               protocol_internal.cc server_session_middleware.cc)
  if(NOT EXISTS "${_dugres_flight_sql_source}/${source}")
    message(FATAL_ERROR "Arrow Flight SQL source component is incomplete: ${source}")
  endif()
  list(APPEND _dugres_flight_sql_sources "${_dugres_flight_sql_source}/${source}")
endforeach()
add_library(dugres_arrow_flight_sql SHARED ${_dugres_flight_sql_sources}
  "${_dugres_flight_sql_generated_header}")
add_dependencies(dugres_arrow_flight_sql dugres_flight_sql_protobuf)
add_library(DugresArrow::flight_sql ALIAS dugres_arrow_flight_sql)
target_compile_features(dugres_arrow_flight_sql PUBLIC cxx_std_17)
target_compile_definitions(dugres_arrow_flight_sql PRIVATE ARROW_FLIGHT_SQL_EXPORTING)
target_include_directories(dugres_arrow_flight_sql
  PUBLIC "$<BUILD_INTERFACE:${_dugres_arrow_cpp_source}>"
  PRIVATE "${_dugres_flight_sql_generated_include}")
target_link_libraries(dugres_arrow_flight_sql
  PUBLIC ${_dugres_arrow} ${_dugres_flight}
  PRIVATE protobuf::libprotobuf)
set_target_properties(dugres_arrow_flight_sql PROPERTIES
  OUTPUT_NAME dugres_arrow_flight_sql
  CXX_VISIBILITY_PRESET hidden VISIBILITY_INLINES_HIDDEN YES)
install(TARGETS dugres_arrow_flight_sql LIBRARY DESTINATION lib
  RUNTIME DESTINATION bin ARCHIVE DESTINATION lib)
install(DIRECTORY "${_dugres_flight_sql_source}/" DESTINATION include/arrow/flight/sql
  FILES_MATCHING PATTERN "*.h" PATTERN "*_internal.h" EXCLUDE)

set(_dugres_flight_sql DugresArrow::flight_sql)
set(DUGRES_ARROW_HAS_FLIGHT_SQL TRUE)
list(APPEND DUGRES_ARROW_LIBRARIES DugresArrow::flight_sql)
list(REMOVE_DUPLICATES DUGRES_ARROW_LIBRARIES)
message(STATUS "Dugres Flight SQL C++: build upstream ${_dugres_arrow_source_version} component from ${_dugres_arrow_source_root}")
