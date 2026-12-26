# SPDX-License-Identifier: MIT
# Only the actual pinned source framework can satisfy this product test gate.
set(DUGRES_GOOGLETEST_SOURCE_ROOT "/workspace/dependencies/googletest" CACHE PATH
    "Verified full GoogleTest source checkout")
if(TARGET GTest::gtest OR TARGET GTest::gtest_main OR TARGET gtest OR TARGET gtest_main)
  message(FATAL_ERROR "DUGRES requires its verified source-built GoogleTest; an existing framework target conflicts")
endif()
if(NOT EXISTS "${DUGRES_GOOGLETEST_SOURCE_ROOT}/googletest/src/gtest-all.cc")
  message(FATAL_ERROR "GoogleTest source is required for the product tests. Acquire its locked checkout and set DUGRES_GOOGLETEST_SOURCE_ROOT")
endif()
find_package(Python3 COMPONENTS Interpreter REQUIRED)
execute_process(
  COMMAND "${Python3_EXECUTABLE}" "${PROJECT_SOURCE_DIR}/tools/dependencies/verify_git_source.py"
          --name googletest --source "${DUGRES_GOOGLETEST_SOURCE_ROOT}"
          --lock "${PROJECT_SOURCE_DIR}/tools/dependencies/sources.lock.json"
  RESULT_VARIABLE _dugres_gtest_verified
  OUTPUT_VARIABLE _dugres_gtest_source_report
  ERROR_VARIABLE _dugres_gtest_source_error
)
if(NOT _dugres_gtest_verified EQUAL 0)
  message(FATAL_ERROR "GoogleTest source verification failed: ${_dugres_gtest_source_error}")
endif()
file(MAKE_DIRECTORY "${CMAKE_BINARY_DIR}/reports/components")
file(WRITE "${CMAKE_BINARY_DIR}/reports/components/googletest-source.json" "${_dugres_gtest_source_report}")
function(_dugres_build_google_test)
  # Normal variables are scoped to this framework, leaving product linkage and
  # the separate upstream Velox testing switches unchanged.
  set(BUILD_SHARED_LIBS OFF)
  set(BUILD_GMOCK OFF)
  set(INSTALL_GTEST OFF)
  set(gtest_build_tests OFF)
  set(gtest_build_samples OFF)
  set(GTEST_HAS_ABSL OFF)
  add_subdirectory("${DUGRES_GOOGLETEST_SOURCE_ROOT}"
                   "${CMAKE_BINARY_DIR}/dugres-googletest" EXCLUDE_FROM_ALL)
endfunction()
_dugres_build_google_test()
if(NOT TARGET GTest::gtest_main)
  message(FATAL_ERROR "The verified GoogleTest source did not produce its real gtest_main target")
endif()
message(STATUS "DUGRES GoogleTest: verified pinned source at ${DUGRES_GOOGLETEST_SOURCE_ROOT}")
