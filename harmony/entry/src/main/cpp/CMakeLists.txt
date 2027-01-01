cmake_minimum_required(VERSION 3.4.1)
project(nativebeauty)

add_library(nativebeauty SHARED
  napi_init.cpp
  gl_beauty.cpp
)

target_include_directories(nativebeauty PRIVATE ${CMAKE_CURRENT_SOURCE_DIR})
target_link_libraries(nativebeauty libace_napi.z.so libEGL.so libGLESv3.so libhilog_ndk.z.so)

add_library(nativeh264 SHARED
  h264_probe.cpp
)

target_include_directories(nativeh264 PRIVATE ${CMAKE_CURRENT_SOURCE_DIR})
target_link_libraries(nativeh264
  libace_napi.z.so
  libhilog_ndk.z.so
  libnative_media_venc.so
  libnative_media_codecbase.so
  libnative_media_core.so
  libnative_window.so
)

add_library(nativecam SHARED
  cam_pipe.cpp
)

target_include_directories(nativecam PRIVATE ${CMAKE_CURRENT_SOURCE_DIR})
target_link_libraries(nativecam
  libace_napi.z.so
  libhilog_ndk.z.so
  libEGL.so
  libGLESv3.so
  libnative_image.so
  libnative_window.so
  libnative_media_venc.so
  libnative_media_codecbase.so
  libnative_media_core.so
)
