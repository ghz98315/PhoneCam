#include <napi/native_api.h>
#include <cstring>
#include "gl_beauty.h"

// process(io: ArrayBuffer, w, h, rot, smooth, whiten, bright) -> boolean
// io 原地：输入为横屏 RGBA（w×h），输出为竖屏 RGBA（h×w），同一缓冲区
static napi_value Process(napi_env env, napi_callback_info info) {
  size_t argc = 7;
  napi_value args[7] = {nullptr};
  napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
  if (argc < 7) {
    napi_throw_error(env, nullptr, "nativebeauty.process expects 7 arguments");
    return nullptr;
  }
  void* data = nullptr;
  size_t len = 0;
  if (napi_get_arraybuffer_info(env, args[0], &data, &len) != napi_ok || !data) {
    napi_throw_error(env, nullptr, "nativebeauty.process needs ArrayBuffer");
    return nullptr;
  }
  int32_t w = 0, h = 0, rot = 0;
  double smooth = 0, whiten = 0, bright = 0;
  napi_get_value_int32(env, args[1], &w);
  napi_get_value_int32(env, args[2], &h);
  napi_get_value_int32(env, args[3], &rot);
  napi_get_value_double(env, args[4], &smooth);
  napi_get_value_double(env, args[5], &whiten);
  napi_get_value_double(env, args[6], &bright);
  if (w < 2 || h < 2 || w > 4096 || h > 4096) {
    napi_throw_error(env, nullptr, "nativebeauty invalid size");
    return nullptr;
  }
  size_t need = static_cast<size_t>(w) * static_cast<size_t>(h) * 4;
  if (len < need) {
    napi_throw_error(env, nullptr, "nativebeauty buffer too small");
    return nullptr;
  }
  bool ok = BeautyGpu::instance().process(
    static_cast<uint8_t*>(data), w, h, rot,
    static_cast<float>(smooth / 100.0),
    static_cast<float>(whiten / 100.0),
    static_cast<float>(bright));
  napi_value ret = nullptr;
  napi_get_boolean(env, ok, &ret);
  return ret;
}

static napi_value Init(napi_env env, napi_value exports) {
  napi_property_descriptor desc[] = {
    { "process", nullptr, Process, nullptr, nullptr, nullptr, napi_default, nullptr }
  };
  napi_define_properties(env, exports, sizeof(desc) / sizeof(desc[0]), desc);
  return exports;
}

NAPI_MODULE(NODE_GYP_MODULE_NAME, Init)
