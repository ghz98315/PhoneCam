cmake_minimum_required(VERSION 3.4.1)
project(nativebeauty)

add_library(nativebeauty SHARED
  napi_init.cpp
  gl_beauty.cpp
)

target_include_directories(nativebeauty PRIVATE ${CMAKE_CURRENT_SOURCE_DIR})
target_link_libraries(nativebeauty libace_napi.z.so libEGL.so libGLESv3.so libhilog_ndk.z.so)
