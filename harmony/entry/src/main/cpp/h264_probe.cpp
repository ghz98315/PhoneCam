// 实验：原生模式硬件 H.264 编码探针（AVCodec Surface 输入 → Annex-B 分片 → PCV1 包）
#include <napi/native_api.h>
#include <hilog/log.h>
#include <cstdio>
#include <cstring>
#include <ctime>
#include <deque>
#include <mutex>
#include <string>
#include <vector>
#include <multimedia/player_framework/native_avcodec_videoencoder.h>
#include <multimedia/player_framework/native_avcodec_base.h>
#include <multimedia/player_framework/native_avformat.h>
#include <multimedia/player_framework/native_avbuffer.h>
#include <native_window/external_window.h>

#define HP_LOG(fmt, ...) OH_LOG_Print(LOG_APP, LOG_INFO, 0xFF00, "h264probe", fmt, ##__VA_ARGS__)

namespace {

struct Packet {
  bool key = false;
  std::vector<uint8_t> data;
};

std::mutex g_mu;
OH_AVCodec* g_codec = nullptr;
OHNativeWindow* g_win = nullptr;
std::deque<Packet> g_q;
std::vector<uint8_t> g_cfg;      // SPS/PPS（Annex-B）
std::string g_hex;               // 前几个输出包十六进制样本（调试格式）
int g_frames = 0;
int g_keys = 0;
int g_cfgCount = 0;
int g_outW = 0;
int g_outH = 0;
int g_needIn = 0;
bool g_keyed = false;
double g_t0 = 0;
double g_tLast = 0;

double nowMs() {
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  return ts.tv_sec * 1000.0 + ts.tv_nsec / 1e6;
}

std::string toHex(const uint8_t* p, size_t n, size_t maxN = 48) {
  static const char* dig = "0123456789abcdef";
  std::string s;
  size_t m = n < maxN ? n : maxN;
  for (size_t i = 0; i < m; i++) {
    s.push_back(dig[p[i] >> 4]);
    s.push_back(dig[p[i] & 15]);
  }
  return s;
}

bool isAnnexB(const uint8_t* p, size_t n) {
  if (n >= 4 && p[0] == 0 && p[1] == 0 && p[2] == 0 && p[3] == 1) return true;
  if (n >= 3 && p[0] == 0 && p[1] == 0 && p[2] == 1) return true;
  return false;
}

// AVCC（4 字节长度前缀）→ Annex-B；已经是 Annex-B 则原样拷贝
std::vector<uint8_t> toAnnexB(const uint8_t* p, size_t n) {
  if (isAnnexB(p, n)) return std::vector<uint8_t>(p, p + n);
  std::vector<uint8_t> out;
  out.reserve(n + 64);
  size_t off = 0;
  while (off + 4 <= n) {
    uint32_t len = (uint32_t(p[off]) << 24) | (uint32_t(p[off + 1]) << 16) |
                   (uint32_t(p[off + 2]) << 8) | uint32_t(p[off + 3]);
    off += 4;
    if (len == 0 || off + len > n) break;
    out.push_back(0);
    out.push_back(0);
    out.push_back(0);
    out.push_back(1);
    out.insert(out.end(), p + off, p + off + len);
    off += len;
  }
  return out;
}

// Annex-B 中是否含 IDR（NAL type 5）或 SPS（type 7）
bool hasNalType(const uint8_t* p, size_t n, int type) {
  for (size_t i = 0; i + 3 < n; i++) {
    if (p[i] == 0 && p[i + 1] == 0 && p[i + 2] == 1) {
      int h = p[i + 3] & 0x1f;
      if (h == type) return true;
    }
  }
  return false;
}

void OnError(OH_AVCodec* codec, int32_t errorCode, void* userData) {
  (void)codec;
  (void)userData;
  HP_LOG("codec error %{public}d", errorCode);
}

void OnStreamChanged(OH_AVCodec* codec, OH_AVFormat* format, void* userData) {
  (void)codec;
  (void)userData;
  int w = 0, h = 0;
  OH_AVFormat_GetIntValue(format, OH_MD_KEY_WIDTH, &w);
  OH_AVFormat_GetIntValue(format, OH_MD_KEY_HEIGHT, &h);
  uint8_t* cfgAddr = nullptr;
  size_t cfgSize = 0;
  bool hasCfg = OH_AVFormat_GetBuffer(format, OH_MD_KEY_CODEC_CONFIG, &cfgAddr, &cfgSize) && cfgAddr && cfgSize > 0;
  {
    std::lock_guard<std::mutex> lk(g_mu);
    g_outW = w;
    g_outH = h;
    if (hasCfg) {
      std::string hex = toHex(cfgAddr, cfgSize, 64);
      HP_LOG("stream changed w=%{public}d h=%{public}d codecCfg size=%{public}d hex=%{public}s",
             w, h, (int)cfgSize, hex.c_str());
      if (isAnnexB(cfgAddr, cfgSize)) {
        g_cfg.assign(cfgAddr, cfgAddr + cfgSize);
      }
    } else {
      HP_LOG("stream changed w=%{public}d h=%{public}d (no codec cfg in format)", w, h);
    }
  }
}

void OnNeedInputBuffer(OH_AVCodec* codec, uint32_t index, OH_AVBuffer* buffer, void* userData) {
  (void)codec;
  (void)buffer;
  (void)userData;
  // surface 模式正常不会回调；若回调，计数观察即可（输入数据由 surface 提供）
  std::lock_guard<std::mutex> lk(g_mu);
  g_needIn++;
  (void)index;
}

void OnNewOutputBuffer(OH_AVCodec* codec, uint32_t index, OH_AVBuffer* buffer, void* userData) {
  (void)userData;
  OH_AVCodecBufferAttr attr;
  memset(&attr, 0, sizeof(attr));
  if (buffer && OH_AVBuffer_GetBufferAttr(buffer, &attr) == AV_ERR_OK && attr.size > 0) {
    uint8_t* addr = OH_AVBuffer_GetAddr(buffer);
    if (addr) {
      const uint8_t* p = addr + attr.offset;
      size_t n = (size_t)attr.size;
      bool isCfg = (attr.flags & AVCODEC_BUFFER_FLAGS_CODEC_DATA) != 0;
      bool isSync = (attr.flags & AVCODEC_BUFFER_FLAGS_SYNC_FRAME) != 0;
      std::lock_guard<std::mutex> lk(g_mu);
      if (g_hex.size() < 400) {
        if (!g_hex.empty()) g_hex += " | ";
        g_hex += (isCfg ? "CFG:" : (isSync ? "K:" : "P:")) + toHex(p, n, 40);
      }
      if (isCfg) {
        g_cfg = toAnnexB(p, n);
        g_cfgCount++;
      } else {
        std::vector<uint8_t> body = toAnnexB(p, n);
        bool key = isSync || hasNalType(body.data(), body.size(), 5);
        if (key) g_keys++;
        g_frames++;
        g_tLast = nowMs();
        Packet pk;
        pk.key = key;
        pk.data = std::move(body);
        if (g_q.size() >= 12) g_q.pop_front();   // 消费端跟不上时保最新
        g_q.push_back(std::move(pk));
      }
    }
  }
  if (g_codec) OH_VideoEncoder_FreeOutputBuffer(g_codec, index);
}

void TeardownLocked() {
  if (g_codec) {
    OH_VideoEncoder_Stop(g_codec);
    OH_VideoEncoder_Destroy(g_codec);
    g_codec = nullptr;
  }
  g_win = nullptr;
  g_q.clear();
  g_cfg.clear();
}

} // namespace

// encStart(w, h, fps, bitrateKbps, gopMs) -> surfaceId string（失败返回 ""）
static napi_value EncStart(napi_env env, napi_callback_info info) {
  size_t argc = 5;
  napi_value args[5] = {nullptr};
  napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
  int32_t w = 0, h = 0, fps = 30, kbps = 2500, gopMs = 2000;
  if (argc >= 5) {
    napi_get_value_int32(env, args[0], &w);
    napi_get_value_int32(env, args[1], &h);
    napi_get_value_int32(env, args[2], &fps);
    napi_get_value_int32(env, args[3], &kbps);
    napi_get_value_int32(env, args[4], &gopMs);
  }
  std::string sid;
  {
    std::lock_guard<std::mutex> lk(g_mu);
    TeardownLocked();
    g_frames = g_keys = g_cfgCount = g_needIn = 0;
    g_hex.clear();
    g_keyed = false;
    g_t0 = nowMs();
  }
  if (w < 64 || h < 64) {
    napi_value ret = nullptr;
    napi_create_string_utf8(env, "", NAPI_AUTO_LENGTH, &ret);
    return ret;
  }
  OH_AVCodec* codec = OH_VideoEncoder_CreateByMime(OH_AVCODEC_MIMETYPE_VIDEO_AVC);
  if (!codec) {
    HP_LOG("CreateByMime(avc) fail");
    napi_value ret = nullptr;
    napi_create_string_utf8(env, "", NAPI_AUTO_LENGTH, &ret);
    return ret;
  }
  OH_AVCodecCallback cb;
  cb.onError = OnError;
  cb.onStreamChanged = OnStreamChanged;
  cb.onNeedInputBuffer = OnNeedInputBuffer;
  cb.onNewOutputBuffer = OnNewOutputBuffer;
  OH_AVErrCode r = OH_VideoEncoder_RegisterCallback(codec, cb, nullptr);
  HP_LOG("RegisterCallback r=%{public}d", (int)r);
  OH_AVFormat* fmt = OH_AVFormat_Create();
  OH_AVFormat_SetStringValue(fmt, OH_MD_KEY_CODEC_MIME, OH_AVCODEC_MIMETYPE_VIDEO_AVC);
  OH_AVFormat_SetIntValue(fmt, OH_MD_KEY_WIDTH, w);
  OH_AVFormat_SetIntValue(fmt, OH_MD_KEY_HEIGHT, h);
  OH_AVFormat_SetIntValue(fmt, OH_MD_KEY_PIXEL_FORMAT, AV_PIXEL_FORMAT_NV21);
  OH_AVFormat_SetDoubleValue(fmt, OH_MD_KEY_FRAME_RATE, (double)fps);
  OH_AVFormat_SetLongValue(fmt, OH_MD_KEY_BITRATE, (int64_t)kbps * 1000);
  OH_AVFormat_SetIntValue(fmt, OH_MD_KEY_VIDEO_ENCODE_BITRATE_MODE, BITRATE_MODE_VBR);
  OH_AVFormat_SetIntValue(fmt, OH_MD_KEY_I_FRAME_INTERVAL, gopMs);
  OH_AVFormat_SetIntValue(fmt, OH_MD_KEY_PROFILE, AVC_PROFILE_MAIN);
  r = OH_VideoEncoder_Configure(codec, fmt);
  OH_AVFormat_Destroy(fmt);
  HP_LOG("Configure r=%{public}d", (int)r);
  if (r != AV_ERR_OK) {
    OH_VideoEncoder_Destroy(codec);
    napi_value ret = nullptr;
    napi_create_string_utf8(env, "", NAPI_AUTO_LENGTH, &ret);
    return ret;
  }
  // 顺序要求：GetSurface 必须在 Configure 之后、Prepare 之前
  OHNativeWindow* win = nullptr;
  r = OH_VideoEncoder_GetSurface(codec, &win);
  uint64_t surfaceId = 0;
  if (win) OH_NativeWindow_GetSurfaceId(win, &surfaceId);
  HP_LOG("GetSurface r=%{public}d win=%{public}d surfaceId=%{public}s", (int)r, win != nullptr ? 1 : 0,
         std::to_string((unsigned long long)surfaceId).c_str());
  r = OH_VideoEncoder_Prepare(codec);
  HP_LOG("Prepare r=%{public}d", (int)r);
  r = OH_VideoEncoder_Start(codec);
  HP_LOG("Start r=%{public}d", (int)r);
  if (r != AV_ERR_OK || !win || surfaceId == 0) {
    OH_VideoEncoder_Destroy(codec);
    napi_value ret = nullptr;
    napi_create_string_utf8(env, "", NAPI_AUTO_LENGTH, &ret);
    return ret;
  }
  {
    std::lock_guard<std::mutex> lk(g_mu);
    g_codec = codec;
    g_win = win;
  }
  sid = std::to_string((unsigned long long)surfaceId);
  napi_value ret = nullptr;
  napi_create_string_utf8(env, sid.c_str(), NAPI_AUTO_LENGTH, &ret);
  return ret;
}

// encPoll() -> ArrayBuffer（完整 PCV1 包：PCV1 + flag + [SPS/PPS] + Annex-B）或 null
static napi_value EncPoll(napi_env env, napi_callback_info info) {
  (void)info;
  Packet pk;
  std::vector<uint8_t> cfg;
  bool has = false;
  {
    std::lock_guard<std::mutex> lk(g_mu);
    if (!g_q.empty()) {
      pk = std::move(g_q.front());
      g_q.pop_front();
      has = true;
      if (pk.key && !g_cfg.empty()) cfg = g_cfg;
    }
  }
  if (!has) {
    napi_value nul = nullptr;
    napi_get_null(env, &nul);
    return nul;
  }
  size_t total = 5 + cfg.size() + pk.data.size();
  napi_value out = nullptr;
  void* dst = nullptr;
  if (napi_create_arraybuffer(env, total, &dst, &out) != napi_ok || !dst) {
    napi_value nul = nullptr;
    napi_get_null(env, &nul);
    return nul;
  }
  uint8_t* p = static_cast<uint8_t*>(dst);
  p[0] = 'P';
  p[1] = 'C';
  p[2] = 'V';
  p[3] = '1';
  p[4] = pk.key ? 1 : 0;
  size_t off = 5;
  if (!cfg.empty()) {
    memcpy(p + off, cfg.data(), cfg.size());
    off += cfg.size();
  }
  memcpy(p + off, pk.data.data(), pk.data.size());
  return out;
}

// encStat() -> string: "frames=..;keys=..;bytes=..;cfg=..;q=..;needIn=..;w=..;h=..;ms=..;hex=.."
static napi_value EncStat(napi_env env, napi_callback_info info) {
  (void)info;
  std::string s;
  {
    std::lock_guard<std::mutex> lk(g_mu);
    double ms = nowMs() - g_t0;
    char buf[256];
    snprintf(buf, sizeof(buf), "frames=%d;keys=%d;cfg=%d;q=%d;needIn=%d;w=%d;h=%d;ms=%.0f;hex=", g_frames,
             g_keys, g_cfgCount, (int)g_q.size(), g_needIn, g_outW, g_outH, ms);
    s = buf;
    s += g_hex;
  }
  napi_value ret = nullptr;
  napi_create_string_utf8(env, s.c_str(), NAPI_AUTO_LENGTH, &ret);
  return ret;
}

// encStop()
static napi_value EncStop(napi_env env, napi_callback_info info) {
  (void)info;
  std::lock_guard<std::mutex> lk(g_mu);
  TeardownLocked();
  napi_value undef = nullptr;
  napi_get_undefined(env, &undef);
  return undef;
}

static napi_value Init(napi_env env, napi_value exports) {
  napi_property_descriptor desc[] = {
    {"encStart", nullptr, EncStart, nullptr, nullptr, nullptr, napi_default, nullptr},
    {"encPoll", nullptr, EncPoll, nullptr, nullptr, nullptr, napi_default, nullptr},
    {"encStat", nullptr, EncStat, nullptr, nullptr, nullptr, napi_default, nullptr},
    {"encStop", nullptr, EncStop, nullptr, nullptr, nullptr, napi_default, nullptr},
  };
  napi_define_properties(env, exports, sizeof(desc) / sizeof(desc[0]), desc);
  return exports;
}

NAPI_MODULE(NODE_GYP_MODULE_NAME, Init)
