add_library(dugres_segments segment.cpp)
target_include_directories(dugres_segments PUBLIC ${PROJECT_SOURCE_DIR}/include)
target_compile_features(dugres_segments PUBLIC cxx_std_20)
target_compile_options(dugres_segments PRIVATE -Wall -Wextra -Wpedantic)

add_executable(dugres-segment main.cpp)
target_link_libraries(dugres-segment PRIVATE dugres_segments)
install(TARGETS dugres-segment RUNTIME DESTINATION bin)

if(BUILD_TESTING)
  add_executable(segment-tests ${PROJECT_SOURCE_DIR}/test/segments/segment_test.cpp)
  target_link_libraries(segment-tests PRIVATE dugres_segments)
  add_test(NAME immutable-segments COMMAND segment-tests)
endif()
