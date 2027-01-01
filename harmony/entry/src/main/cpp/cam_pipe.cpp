// cam_pipe.cpp — 原生模式统一管线（实验分支）
//
//  相机 NV21 视频流 → OH_NativeImage（OES 纹理）→ GLES3：
//    P0  OES → texO（方向映射：CCW90 竖屏 / 可选 +180，叠加相机 transform 矩阵）
//    P1  texO → fboA（半分辨率横向高斯）
//    P2  fba → fboB（半分辨率纵向高斯）
//    P3  texO + texB → texOut（磨皮混合 + 美白/提亮）
//    P4  texOut → 编码器 NativeWindow（EGL window surface）
//    Pv  texOut → fboPv（180×320 缩略预览，glReadPixels 回读给 ArkTS）
//  编码器：OH_VideoEncoder H.264（surface 模式），输出 Annex-B → PCV1 包 → ArkTS 轮询取走
//
//  NAPI：start(camW,camH,outW,outH,fps,kbps,gopMs) -> surfaceId | "ERR:..."
//        poll() -> ArrayBuffer(PCV1) | null
//        preview() -> ArrayBuffer(RGBA) | null
//        config(smooth, whiten, bright, on, rot180) -> void
//        stat() -> string
//        stop() -> void
#include <napi/native_api.h>
#include <hilog/log.h>
#include <EGL/egl.h>
#include <EGL/eglext.h>
#include <GLES3/gl3.h>
#include <GLES2/gl2ext.h>
#include <native_image/native_image.h>
#include <native_window/external_window.h>
#include <multimedia/player_framework/native_avcodec_videoencoder.h>
#include <multimedia/player_framework/native_avcodec_base.h>
#include <multimedia/player_framework/native_avformat.h>
#include <multimedia/player_framework/native_avbuffer.h>

#include <atomic>
#include <condition_variable>
#include <cstdio>
#include <cstring>
#include <ctime>
#include <deque>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#define CP_LOG(fmt, ...) OH_LOG_Print(LOG_APP, LOG_INFO, 0xFF00, "nativecam", fmt, ##__VA_ARGS__)

namespace {

double nowMs() {
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  return ts.tv_sec * 1000.0 + ts.tv_nsec / 1e6;
}

// ---------------- 全局共享状态（worker 与 NAPI 线程） ----------------

struct Packet {
  bool key = false;
  std::vector<uint8_t> data;
};

std::mutex g_mu;
std::condition_variable g_cv;

// 生命周期
std::thread g_thr;
std::atomic<bool> g_stop{false};
std::atomic<bool> g_frameFlag{false};
bool g_ready = false;
std::string g_readyMsg;          // 成功为 surfaceId（十进制），失败为 "ERR:..."
std::atomic<bool> g_running{false};

// 配置（可在运行中热更新）
std::atomic<int> g_cfgSmooth{30};
std::atomic<int> g_cfgWhiten{16};
std::atomic<int> g_cfgBright{0};
std::atomic<int> g_cfgBeautyOn{1};
std::atomic<int> g_cfgRot180{0};
// 调试：GL 呈现到窗口时的纵向翻转（0/1），及 P0 相机取样附加 Y 翻转（0/1）
std::atomic<int> g_dbgWinFlip{1};
std::atomic<int> g_dbgCamFlip{0};

// 编码输出
std::mutex g_outMu;
std::deque<Packet> g_q;
std::vector<uint8_t> g_cfgAnnexB;
int g_pktFrames = 0;
int g_pktKeys = 0;
int g_pktCfg = 0;
int g_pktDropQ = 0;
OH_AVCodec* g_codec = nullptr;

// 统计
double g_tStat0 = 0;
double g_glAcc = 0;
double g_swapAcc = 0;
int g_glN = 0;
int g_renderFrames = 0;
int g_pvCount = 0;
int g_updErr = 0;
int g_encW = 0;
int g_encH = 0;

// 预览
std::mutex g_pvMu;
std::vector<uint8_t> g_pvBuf;
int g_pvW = 0;
int g_pvH = 0;
bool g_pvNew = false;

// ---------------- 编码器回调（与探针一致） ----------------

bool hasNalType(const uint8_t* p, size_t n, int type) {
  for (size_t i = 0; i + 3 < n; i++) {
    if (p[i] == 0 && p[i + 1] == 0 && p[i + 2] == 1) {
      int h = p[i + 3] & 0x1f;
      if (h == type) return true;
    }
  }
  return false;
}

bool isAnnexB(const uint8_t* p, size_t n) {
  if (n >= 4 && p[0] == 0 && p[1] == 0 && p[2] == 0 && p[3] == 1) return true;
  if (n >= 3 && p[0] == 0 && p[1] == 0 && p[2] == 1) return true;
  return false;
}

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

void OnError(OH_AVCodec* codec, int32_t errorCode, void* userData) {
  (void)codec;
  (void)userData;
  CP_LOG("codec error %{public}d", errorCode);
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
  std::lock_guard<std::mutex> lk(g_outMu);
  if (hasCfg && isAnnexB(cfgAddr, cfgSize)) {
    g_cfgAnnexB.assign(cfgAddr, cfgAddr + cfgSize);
  }
  CP_LOG("stream changed w=%{public}d h=%{public}d cfg=%{public}d (%{public}s)", w, h, hasCfg ? (int)cfgSize : 0,
         hasCfg ? toHex(cfgAddr, cfgSize, 24).c_str() : "");
}

void OnNeedInputBuffer(OH_AVCodec* codec, uint32_t index, OH_AVBuffer* buffer, void* userData) {
  (void)codec;
  (void)index;
  (void)buffer;
  (void)userData;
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
      std::lock_guard<std::mutex> lk(g_outMu);
      if (isCfg) {
        g_cfgAnnexB = toAnnexB(p, n);
        g_pktCfg++;
      } else {
        std::vector<uint8_t> body = toAnnexB(p, n);
        bool key = isSync || hasNalType(body.data(), body.size(), 5);
        if (key) g_pktKeys++;
        g_pktFrames++;
        Packet pk;
        pk.key = key;
        pk.data = std::move(body);
        if (g_q.size() >= 12) {
          g_q.pop_front();
          g_pktDropQ++;
        }
        g_q.push_back(std::move(pk));
      }
    }
  }
  if (codec) OH_VideoEncoder_FreeOutputBuffer(codec, index);
}

// ---------------- GL 着色器 ----------------

const char* kVS =
  "#version 300 es\n"
  "layout(location = 0) in vec2 a_pos;\n"
  "out vec2 v_uv;\n"
  "void main(){\n"
  "  v_uv = a_pos * 0.5 + 0.5;\n"
  "  gl_Position = vec4(a_pos, 0.0, 1.0);\n"
  "}\n";

// P0：OES 取样 + 方向映射。s 为输出（竖屏）坐标，v_uv.y=0 对应输出图像顶行（与 glReadPixels 行序一致）。
// 相机矩阵按「y 向上、x 向右」的相机显示坐标取样（c.y=0 为画面底部）。
//   rot=0: 相机横屏原图逆时针 90° → 竖屏：输出顶行 = 相机右列（上→下）→ camUV = (1 - s.y, 1 - s.x)
//   rot=1: 再旋转 180°：camUV = (s.y, s.x)
// 注意：不可写成 (1 - s.y, s.x)，那是沿副对角线的反射（镜面），自拍文字会左右颠倒（实测已证）。
const char* kFSRot =
  "#version 300 es\n"
  "#extension GL_OES_EGL_image_external_essl3 : require\n"
  "precision mediump float;\n"
  "in vec2 v_uv;\n"
  "out vec4 o;\n"
  "uniform samplerExternalOES u_tex;\n"
  "uniform mat4 u_texMat;\n"
  "uniform float u_rot;\n"
  "uniform float u_camFlip;\n"
  "void main(){\n"
  "  vec2 s = v_uv;\n"
  "  vec2 c;\n"
  "  if (u_rot > 0.5) c = vec2(s.y, s.x);\n"
  "  else             c = vec2(1.0 - s.y, 1.0 - s.x);\n"
  "  if (u_camFlip > 0.5) c.y = 1.0 - c.y;\n"
  "  vec2 tc = (u_texMat * vec4(c, 0.0, 1.0)).xy;\n"
  "  o = vec4(texture(u_tex, tc).rgb, 1.0);\n"
  "}\n";

const char* kFSBlur =
  "#version 300 es\n"
  "precision mediump float;\n"
  "in vec2 v_uv;\n"
  "out vec4 o;\n"
  "uniform sampler2D u_tex;\n"
  "uniform vec2 u_dir;\n"
  "void main(){\n"
  "  vec4 c = texture(u_tex, v_uv) * 0.227027;\n"
  "  c += texture(u_tex, v_uv + u_dir * 1.384615) * 0.316216;\n"
  "  c += texture(u_tex, v_uv - u_dir * 1.384615) * 0.316216;\n"
  "  c += texture(u_tex, v_uv + u_dir * 3.230769) * 0.070270;\n"
  "  c += texture(u_tex, v_uv - u_dir * 3.230769) * 0.070270;\n"
  "  o = vec4(c.rgb, 1.0);\n"
  "}\n";

const char* kFSCombine =
  "#version 300 es\n"
  "precision mediump float;\n"
  "in vec2 v_uv;\n"
  "out vec4 o;\n"
  "uniform sampler2D u_orig;\n"
  "uniform sampler2D u_blur;\n"
  "uniform float u_mix;\n"
  "uniform float u_white;\n"
  "uniform float u_bright;\n"
  "void main(){\n"
  "  vec3 a = texture(u_orig, v_uv).rgb;\n"
  "  vec3 b = texture(u_blur, v_uv).rgb;\n"
  "  vec3 c = mix(a, b, u_mix);\n"
  "  c = c + (1.0 - c) * u_white * 0.25 + u_bright;\n"
  "  o = vec4(clamp(c, 0.0, 1.0), 1.0);\n"
  "}\n";

const char* kFSCopy =
  "#version 300 es\n"
  "precision mediump float;\n"
  "in vec2 v_uv;\n"
  "out vec4 o;\n"
  "uniform sampler2D u_tex;\n"
  "uniform float u_flip;\n"
  "void main(){\n"
  "  vec2 uv = vec2(v_uv.x, u_flip > 0.5 ? 1.0 - v_uv.y : v_uv.y);\n"
  "  o = vec4(texture(u_tex, uv).rgb, 1.0);\n"
  "}\n";

GLuint compileShader(GLenum type, const char* src) {
  GLuint sh = glCreateShader(type);
  glShaderSource(sh, 1, &src, nullptr);
  glCompileShader(sh);
  GLint ok = 0;
  glGetShaderiv(sh, GL_COMPILE_STATUS, &ok);
  if (!ok) {
    char log[512] = {0};
    GLsizei n = 0;
    glGetShaderInfoLog(sh, sizeof(log) - 1, &n, log);
    CP_LOG("shader compile fail: %{public}s", log);
    glDeleteShader(sh);
    return 0;
  }
  return sh;
}

GLuint linkProgram(const char* vs, const char* fs) {
  GLuint v = compileShader(GL_VERTEX_SHADER, vs);
  GLuint f = compileShader(GL_FRAGMENT_SHADER, fs);
  if (!v || !f) return 0;
  GLuint p = glCreateProgram();
  glAttachShader(p, v);
  glAttachShader(p, f);
  glLinkProgram(p);
  glDeleteShader(v);
  glDeleteShader(f);
  GLint ok = 0;
  glGetProgramiv(p, GL_LINK_STATUS, &ok);
  if (!ok) {
    char log[512] = {0};
    GLint n = 0;
    glGetProgramInfoLog(p, sizeof(log) - 1, &n, log);
    CP_LOG("program link fail: %{public}s", log);
    glDeleteProgram(p);
    return 0;
  }
  return p;
}

GLuint makeTex(int w, int h) {
  GLuint t = 0;
  glGenTextures(1, &t);
  glBindTexture(GL_TEXTURE_2D, t);
  glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA8, w, h, 0, GL_RGBA, GL_UNSIGNED_BYTE, nullptr);
  glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR);
  glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR);
  glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
  glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
  return t;
}

GLuint makeFbo(GLuint tex) {
  GLuint f = 0;
  glGenFramebuffers(1, &f);
  glBindFramebuffer(GL_FRAMEBUFFER, f);
  glFramebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, tex, 0);
  bool ok = glCheckFramebufferStatus(GL_FRAMEBUFFER) == GL_FRAMEBUFFER_COMPLETE;
  glBindFramebuffer(GL_FRAMEBUFFER, 0);
  return ok ? f : 0;
}

struct Gfx {
  EGLDisplay dpy = EGL_NO_DISPLAY;
  EGLConfig cfg = nullptr;
  EGLContext ctx = EGL_NO_CONTEXT;
  EGLSurface surf = EGL_NO_SURFACE;
  EGLSurface pbuf = EGL_NO_SURFACE;
  OH_NativeImage* img = nullptr;
  GLuint texOes = 0;
  GLuint vbo = 0;
  GLuint progRot = 0, progBlur = 0, progComb = 0, progCopy = 0;
  GLuint texO = 0, texA = 0, texB = 0, texOut = 0, texPv = 0;
  GLuint fboO = 0, fboA = 0, fboB = 0, fboOut = 0, fboPv = 0;
  int outW = 0, outH = 0;
  int pvW = 0, pvH = 0;
  int animW = 0, animH = 0;   // 相机帧尺寸（仅日志）

  // 坐标
  GLint locRotTex = -1, locRotMat = -1, locRotRot = -1, locRotFlip = -1;
  GLint locBlurTex = -1, locBlurDir = -1;
  GLint locCombOrig = -1, locCombBlur = -1, locCombMix = -1, locCombWhite = -1, locCombBright = -1;
  GLint locCopyTex = -1, locCopyFlip = -1;

  GLuint quadVbo = 0;
};

void onFrameAvailable(void* ctx) {
  (void)ctx;
  g_frameFlag.store(true);
  g_cv.notify_all();
}

void drawQuad(Gfx& g) {
  glBindBuffer(GL_ARRAY_BUFFER, g.quadVbo);
  glEnableVertexAttribArray(0);
  glVertexAttribPointer(0, 2, GL_FLOAT, GL_FALSE, 0, nullptr);
  glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
}

bool gfxInit(Gfx& g, OHNativeWindow* win, int camW, int camH, int outW, int outH) {
  g.outW = outW;
  g.outH = outH;
  g.pvW = 180;
  int ph = (int)((180.0 * outH) / outW + 0.5);
  ph &= ~1;
  if (ph < 2) ph = 2;
  g.pvH = ph;

  g.dpy = eglGetPlatformDisplay(EGL_PLATFORM_OHOS_KHR, nullptr, nullptr);
  if (g.dpy == EGL_NO_DISPLAY) g.dpy = eglGetDisplay(EGL_DEFAULT_DISPLAY);
  if (g.dpy == EGL_NO_DISPLAY || !eglInitialize(g.dpy, nullptr, nullptr)) {
    g_readyMsg = "ERR:eglInitialize";
    return false;
  }
  eglBindAPI(EGL_OPENGL_ES_API);
  // 编码器 NativeWindow 作为 EGL 窗口：先设置 buffer 几何（否则 create/swap 会 BAD_MATCH/BAD_ALLOC）
  int32_t gr0 = OH_NativeWindow_NativeWindowHandleOpt(win, SET_BUFFER_GEOMETRY, outW, outH);
  int32_t gfmt0 = -1;
  OH_NativeWindow_NativeWindowHandleOpt(win, GET_FORMAT, &gfmt0);
  int32_t gh0 = -1, gw0 = -1;
  OH_NativeWindow_NativeWindowHandleOpt(win, GET_BUFFER_GEOMETRY, &gh0, &gw0);
  CP_LOG("enc win geom set r=%{public}d fmt=%{public}d geom=%{public}dx%{public}d", gr0, gfmt0, gw0, gh0);

  // 逐个枚举 EGLConfig 尝试创建窗口表面（不同配置对窗口格式的匹配不同）
  EGLConfig cfgs[96];
  EGLint ncfg = 0;
  eglGetConfigs(g.dpy, cfgs, 96, &ncfg);
  if (ncfg > 96) ncfg = 96;
  CP_LOG("egl configs=%{public}d", ncfg);
  int tried = 0;
  EGLint lastErr = EGL_SUCCESS;
  for (int i = 0; i < ncfg && g.surf == EGL_NO_SURFACE; i++) {
    EGLint st = 0, rt = 0, r = 0, gg = 0, b = 0, a = 0;
    eglGetConfigAttrib(g.dpy, cfgs[i], EGL_SURFACE_TYPE, &st);
    eglGetConfigAttrib(g.dpy, cfgs[i], EGL_RENDERABLE_TYPE, &rt);
    if (!(st & EGL_WINDOW_BIT)) continue;
    eglGetConfigAttrib(g.dpy, cfgs[i], EGL_RED_SIZE, &r);
    eglGetConfigAttrib(g.dpy, cfgs[i], EGL_GREEN_SIZE, &gg);
    eglGetConfigAttrib(g.dpy, cfgs[i], EGL_BLUE_SIZE, &b);
    eglGetConfigAttrib(g.dpy, cfgs[i], EGL_ALPHA_SIZE, &a);
    tried++;
    EGLSurface s2 = eglCreateWindowSurface(g.dpy, cfgs[i], (EGLNativeWindowType)win, nullptr);
    if (s2 != EGL_NO_SURFACE) {
      g.surf = s2;
      g.cfg = cfgs[i];
      CP_LOG("cfg %{public}d ok r%{public}d g%{public}d b%{public}d a%{public}d rt=0x%{public}x", i, r, gg, b, a, (unsigned)rt);
      break;
    }
    lastErr = eglGetError();
    if (tried <= 6) {
      CP_LOG("cfg %{public}d fail r%{public}d g%{public}d b%{public}d a%{public}d rt=0x%{public}x err=0x%{public}x", i, r, gg, b, a, (unsigned)rt, (unsigned)lastErr);
    }
  }
  CP_LOG("window surface tried=%{public}d ok=%{public}d", tried, g.surf != EGL_NO_SURFACE ? 1 : 0);
  if (g.surf == EGL_NO_SURFACE) {
    char b[64];
    snprintf(b, sizeof(b), "ERR:eglCreateWindowSurface(0x%x)", (unsigned)lastErr);
    g_readyMsg = b;
    return false;
  }
  EGLint ctxAttr[] = { EGL_CONTEXT_CLIENT_VERSION, 3, EGL_NONE };
  g.ctx = eglCreateContext(g.dpy, g.cfg, EGL_NO_CONTEXT, ctxAttr);
  if (g.ctx == EGL_NO_CONTEXT) {
    g_readyMsg = "ERR:eglCreateContext";
    return false;
  }
  if (!eglMakeCurrent(g.dpy, g.surf, g.surf, g.ctx)) {
    g_readyMsg = "ERR:eglMakeCurrent";
    return false;
  }
  CP_LOG("GL init ok: renderer=%{public}s version=%{public}s", glGetString(GL_RENDERER), glGetString(GL_VERSION));
  {
    const char* ext = (const char*)glGetString(GL_EXTENSIONS);
    bool has = ext && strstr(ext, "GL_OES_EGL_image_external") != nullptr;
    CP_LOG("ext OES_EGL_image_external=%{public}d", has ? 1 : 0);
  }

  g.progRot = linkProgram(kVS, kFSRot);
  g.progBlur = linkProgram(kVS, kFSBlur);
  g.progComb = linkProgram(kVS, kFSCombine);
  g.progCopy = linkProgram(kVS, kFSCopy);
  if (!g.progRot || !g.progBlur || !g.progComb || !g.progCopy) {
    g_readyMsg = "ERR:shader";
    return false;
  }
  g.locRotTex = glGetUniformLocation(g.progRot, "u_tex");
  g.locRotMat = glGetUniformLocation(g.progRot, "u_texMat");
  g.locRotRot = glGetUniformLocation(g.progRot, "u_rot");
  g.locRotFlip = glGetUniformLocation(g.progRot, "u_camFlip");
  g.locBlurTex = glGetUniformLocation(g.progBlur, "u_tex");
  g.locBlurDir = glGetUniformLocation(g.progBlur, "u_dir");
  g.locCombOrig = glGetUniformLocation(g.progComb, "u_orig");
  g.locCombBlur = glGetUniformLocation(g.progComb, "u_blur");
  g.locCombMix = glGetUniformLocation(g.progComb, "u_mix");
  g.locCombWhite = glGetUniformLocation(g.progComb, "u_white");
  g.locCombBright = glGetUniformLocation(g.progComb, "u_bright");
  g.locCopyTex = glGetUniformLocation(g.progCopy, "u_tex");
  g.locCopyFlip = glGetUniformLocation(g.progCopy, "u_flip");

  glGenBuffers(1, &g.quadVbo);
  glBindBuffer(GL_ARRAY_BUFFER, g.quadVbo);
  static const float quad[] = { -1, -1, 1, -1, -1, 1, 1, 1 };
  glBufferData(GL_ARRAY_BUFFER, sizeof(quad), quad, GL_STATIC_DRAW);
  glDisable(GL_DEPTH_TEST);
  glDisable(GL_BLEND);

  int hw = outW / 2;
  int hh = outH / 2;
  if (hw < 1) hw = 1;
  if (hh < 1) hh = 1;
  g.texO = makeTex(outW, outH);
  g.texA = makeTex(hw, hh);
  g.texB = makeTex(hw, hh);
  g.texOut = makeTex(outW, outH);
  g.texPv = makeTex(g.pvW, g.pvH);
  g.fboO = makeFbo(g.texO);
  g.fboA = makeFbo(g.texA);
  g.fboB = makeFbo(g.texB);
  g.fboOut = makeFbo(g.texOut);
  g.fboPv = makeFbo(g.texPv);
  if (!g.fboO || !g.fboA || !g.fboB || !g.fboOut || !g.fboPv) {
    g_readyMsg = "ERR:fbo";
    return false;
  }

  // OES 纹理 + NativeImage 消费者
  glGenTextures(1, &g.texOes);
  glBindTexture(GL_TEXTURE_EXTERNAL_OES, g.texOes);
  glTexParameteri(GL_TEXTURE_EXTERNAL_OES, GL_TEXTURE_MIN_FILTER, GL_LINEAR);
  glTexParameteri(GL_TEXTURE_EXTERNAL_OES, GL_TEXTURE_MAG_FILTER, GL_LINEAR);
  glTexParameteri(GL_TEXTURE_EXTERNAL_OES, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
  glTexParameteri(GL_TEXTURE_EXTERNAL_OES, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
  g.img = OH_NativeImage_Create(g.texOes, GL_TEXTURE_EXTERNAL_OES);
  if (!g.img) {
    g_readyMsg = "ERR:NativeImageCreate";
    return false;
  }
  int32_t ar = OH_NativeImage_AttachContext(g.img, g.texOes);
  uint64_t sid = 0;
  int32_t sr = OH_NativeImage_GetSurfaceId(g.img, &sid);
  OH_OnFrameAvailableListener lst;
  lst.context = nullptr;
  lst.onFrameAvailable = onFrameAvailable;
  int32_t lr = OH_NativeImage_SetOnFrameAvailableListener(g.img, lst);
  CP_LOG("nativeImage attach=%{public}d sid=%{public}s getSid=%{public}d listen=%{public}d cam=%{public}dx%{public}d out=%{public}dx%{public}d",
         ar, std::to_string((unsigned long long)sid).c_str(), sr, lr, camW, camH, outW, outH);
  if (sid == 0) {
    g_readyMsg = "ERR:NativeImageSurfaceId";
    return false;
  }
  char buf[32];
  snprintf(buf, sizeof(buf), "%llu", (unsigned long long)sid);
  g_readyMsg = buf;
  g_tStat0 = nowMs();
  g_glAcc = 0;
  g_swapAcc = 0;
  g_glN = 0;
  g_renderFrames = 0;
  g_pvCount = 0;
  g_updErr = 0;
  return true;
}

void gfxDestroy(Gfx& g) {
  if (g.dpy != EGL_NO_DISPLAY) {
    eglMakeCurrent(g.dpy, g.surf, g.surf, g.ctx);
    if (g.img) {
      OH_NativeImage_UnsetOnFrameAvailableListener(g.img);
      OH_NativeImage_DetachContext(g.img);
      OH_NativeImage_Destroy(&g.img);
    }
    if (g.surf != EGL_NO_SURFACE) eglDestroySurface(g.dpy, g.surf);
    if (g.ctx != EGL_NO_CONTEXT) eglDestroyContext(g.dpy, g.ctx);
    eglTerminate(g.dpy);
    eglReleaseThread();
    g.dpy = EGL_NO_DISPLAY;
  }
  g.surf = EGL_NO_SURFACE;
  g.ctx = EGL_NO_CONTEXT;
}

// 单帧渲染：相机帧已在 OES 纹理中；mat 为相机 transform 矩阵
void gfxRender(Gfx& g, const float mat[16], bool doPreview) {
  const int outW = g.outW;
  const int outH = g.outH;
  const int hw = outW / 2;
  const int hh = outH / 2;
  const bool bOn = g_cfgBeautyOn.load() != 0;
  float smooth = bOn ? g_cfgSmooth.load() / 100.0f : 0.0f;
  float whiten = bOn ? g_cfgWhiten.load() / 100.0f : 0.0f;
  float bright = bOn ? g_cfgBright.load() / 100.0f : 0.0f;
  if (smooth < 0.02f && whiten < 0.02f && bright < 0.0f) {
    // 仍走完整流程（smooth=0 → mix=0，等价直通）
  }
  const float rotF = g_cfgRot180.load() != 0 ? 1.0f : 0.0f;
  const float camFlip = g_dbgCamFlip.load() != 0 ? 1.0f : 0.0f;

  // P0: OES → texO（输出尺寸，竖屏方向）
  glBindFramebuffer(GL_FRAMEBUFFER, g.fboO);
  glViewport(0, 0, outW, outH);
  glUseProgram(g.progRot);
  glActiveTexture(GL_TEXTURE0);
  glBindTexture(GL_TEXTURE_EXTERNAL_OES, g.texOes);
  glUniform1i(g.locRotTex, 0);
  glUniformMatrix4fv(g.locRotMat, 1, GL_FALSE, mat);
  glUniform1f(g.locRotRot, rotF);
  glUniform1f(g.locRotFlip, camFlip);
  drawQuad(g);
  // 恢复默认 2D 纹理绑定目标（避免 sampler2D 单元 0 仍绑在 OES 上）
  glBindTexture(GL_TEXTURE_EXTERNAL_OES, 0);

  // P1: texO → fboA 横向模糊
  glBindFramebuffer(GL_FRAMEBUFFER, g.fboA);
  glViewport(0, 0, hw, hh);
  glUseProgram(g.progBlur);
  glActiveTexture(GL_TEXTURE0);
  glBindTexture(GL_TEXTURE_2D, g.texO);
  glUniform1i(g.locBlurTex, 0);
  glUniform2f(g.locBlurDir, 2.0f / outW, 0.0f);
  drawQuad(g);

  // P2: texA → fboB 纵向模糊
  glBindFramebuffer(GL_FRAMEBUFFER, g.fboB);
  glBindTexture(GL_TEXTURE_2D, g.texA);
  glUniform2f(g.locBlurDir, 0.0f, 2.0f / outH);
  drawQuad(g);

  // P3: texO + texB → texOut（磨皮 + 美白/提亮）
  glBindFramebuffer(GL_FRAMEBUFFER, g.fboOut);
  glViewport(0, 0, outW, outH);
  glUseProgram(g.progComb);
  glActiveTexture(GL_TEXTURE0);
  glBindTexture(GL_TEXTURE_2D, g.texO);
  glUniform1i(g.locCombOrig, 0);
  glActiveTexture(GL_TEXTURE1);
  glBindTexture(GL_TEXTURE_2D, g.texB);
  glUniform1i(g.locCombBlur, 1);
  glUniform1f(g.locCombMix, smooth * 0.65f);
  glUniform1f(g.locCombWhite, whiten * 0.25f);
  glUniform1f(g.locCombBright, bright * 0.6f / 255.0f);
  drawQuad(g);
  glActiveTexture(GL_TEXTURE0);

  // P4: texOut → 编码器窗口（窗口纵向按 g_dbgWinFlip 决定是否翻转取样）
  glBindFramebuffer(GL_FRAMEBUFFER, 0);
  glViewport(0, 0, outW, outH);
  glUseProgram(g.progCopy);
  glBindTexture(GL_TEXTURE_2D, g.texOut);
  glUniform1i(g.locCopyTex, 0);
  glUniform1f(g.locCopyFlip, g_dbgWinFlip.load() != 0 ? 1.0f : 0.0f);
  drawQuad(g);

  // 预览：texOut → fboPv（不翻转）→ glReadPixels
  if (doPreview && g.fboPv) {
    glBindFramebuffer(GL_FRAMEBUFFER, g.fboPv);
    glViewport(0, 0, g.pvW, g.pvH);
    glBindTexture(GL_TEXTURE_2D, g.texOut);
    glUniform1f(g.locCopyFlip, 0.0f);
    drawQuad(g);
    std::vector<uint8_t> tmp((size_t)g.pvW * g.pvH * 4);
    glReadPixels(0, 0, g.pvW, g.pvH, GL_RGBA, GL_UNSIGNED_BYTE, tmp.data());
    {
      std::lock_guard<std::mutex> lk(g_pvMu);
      g_pvBuf.swap(tmp);
      g_pvNew = true;
    }
    g_pvCount++;
  }

  glBindFramebuffer(GL_FRAMEBUFFER, 0);
}

// 编码器启动（与探针一致，w/h 为竖屏输出尺寸）
OH_AVCodec* createEncoder(int w, int h, int fps, int kbps, int gopMs, OHNativeWindow** winOut) {
  OH_AVCodec* codec = OH_VideoEncoder_CreateByMime(OH_AVCODEC_MIMETYPE_VIDEO_AVC);
  if (!codec) return nullptr;
  OH_AVCodecCallback cb;
  cb.onError = OnError;
  cb.onStreamChanged = OnStreamChanged;
  cb.onNeedInputBuffer = OnNeedInputBuffer;
  cb.onNewOutputBuffer = OnNewOutputBuffer;
  OH_VideoEncoder_RegisterCallback(codec, cb, nullptr);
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
  OH_AVErrCode r = OH_VideoEncoder_Configure(codec, fmt);
  OH_AVFormat_Destroy(fmt);
  if (r != AV_ERR_OK) {
    CP_LOG("encoder configure fail r=%{public}d", (int)r);
    OH_VideoEncoder_Destroy(codec);
    return nullptr;
  }
  OHNativeWindow* win = nullptr;
  r = OH_VideoEncoder_GetSurface(codec, &win);
  if (r != AV_ERR_OK || !win) {
    CP_LOG("encoder GetSurface fail r=%{public}d", (int)r);
    OH_VideoEncoder_Destroy(codec);
    return nullptr;
  }
  r = OH_VideoEncoder_Prepare(codec);
  if (r != AV_ERR_OK) {
    CP_LOG("encoder Prepare fail r=%{public}d", (int)r);
    OH_VideoEncoder_Destroy(codec);
    return nullptr;
  }
  r = OH_VideoEncoder_Start(codec);
  if (r != AV_ERR_OK) {
    CP_LOG("encoder Start fail r=%{public}d", (int)r);
    OH_VideoEncoder_Destroy(codec);
    return nullptr;
  }
  *winOut = win;
  return codec;
}

struct Params {
  int camW, camH, outW, outH, fps, kbps, gopMs;
};

void workerMain(Params p) {
  OHNativeWindow* win = nullptr;
  OH_AVCodec* codec = createEncoder(p.outW, p.outH, p.fps, p.kbps, p.gopMs, &win);
  if (!codec) {
    std::lock_guard<std::mutex> lk(g_mu);
    if (g_readyMsg.rfind("ERR:", 0) != 0) g_readyMsg = "ERR:encoder";
    g_ready = true;
    g_cv.notify_all();
    return;
  }
  g_codec = codec;
  g_encW = p.outW;
  g_encH = p.outH;

  Gfx g;
  g.animW = p.camW;
  g.animH = p.camH;
  bool ok = gfxInit(g, win, p.camW, p.camH, p.outW, p.outH);
  {
    std::lock_guard<std::mutex> lk(g_mu);
    g_ready = true;
    g_cv.notify_all();
  }
  if (!ok) {
    CP_LOG("gfxInit fail: %{public}s", g_readyMsg.c_str());
    gfxDestroy(g);
    OH_VideoEncoder_Stop(codec);
    OH_VideoEncoder_Destroy(codec);
    g_codec = nullptr;
    g_running.store(false);
    return;
  }
  g_running.store(true);
  CP_LOG("pipe ready surfaceId=%{public}s", g_readyMsg.c_str());

  double lastPvMs = 0;
  int logN = 0;
  float lastMat[16] = {0};
  int frameCount = 0;

  while (!g_stop.load()) {
    bool got = false;
    {
      std::unique_lock<std::mutex> lk(g_mu);
      g_cv.wait_for(lk, std::chrono::milliseconds(100), [] { return g_frameFlag.load() || g_stop.load(); });
      if (g_frameFlag.exchange(false)) got = true;
    }
    if (g_stop.load()) break;
    if (!got) continue;
    int32_t ur = OH_NativeImage_UpdateSurfaceImage(g.img);
    if (ur != 0) {
      g_updErr++;
      if (g_updErr < 5 || g_updErr % 60 == 0) CP_LOG("UpdateSurfaceImage r=%{public}d (%{public}d)", ur, g_updErr);
      continue;
    }
    float mat[16];
    OH_NativeImage_GetTransformMatrixV2(g.img, mat);
    double t0 = nowMs();
    bool doPv = (t0 - lastPvMs) >= 300.0;
    if (doPv) lastPvMs = t0;
    gfxRender(g, mat, doPv);
    double t1 = nowMs();
    EGLBoolean sw = eglSwapBuffers(g.dpy, g.surf);
    double t2 = nowMs();
    g_renderFrames++;
    g_glAcc += (t1 - t0);
    g_swapAcc += (t2 - t1);
    g_glN++;
    if (frameCount == 0) {
      for (int i = 0; i < 16; i++) lastMat[i] = mat[i];
      CP_LOG("first frame mat=[%{public}.3f %{public}.3f %{public}.3f %{public}.3f | %{public}.3f %{public}.3f %{public}.3f %{public}.3f | %{public}.3f %{public}.3f %{public}.3f %{public}.3f | %{public}.3f %{public}.3f %{public}.3f %{public}.3f] swap=%{public}d",
             mat[0], mat[1], mat[2], mat[3], mat[4], mat[5], mat[6], mat[7], mat[8], mat[9], mat[10], mat[11], mat[12], mat[13], mat[14], mat[15], (int)sw);
    }
    frameCount++;
    if (g_glN >= 90) {
      CP_LOG("gl avg render=%{public}.1fms swap=%{public}.1fms frames=%{public}d q=%{public}d pv=%{public}d updErr=%{public}d",
             g_glAcc / g_glN, g_swapAcc / g_glN, g_renderFrames, (int)g_q.size(), g_pvCount, g_updErr);
      g_glAcc = 0;
      g_swapAcc = 0;
      g_glN = 0;
    }
    (void)logN;
    (void)lastMat;
  }

  CP_LOG("worker stopping, frames=%{public}d", g_renderFrames);
  gfxDestroy(g);
  OH_VideoEncoder_Stop(codec);
  OH_VideoEncoder_Destroy(codec);
  g_codec = nullptr;
  g_running.store(false);
}

// ---------------- NAPI ----------------

// start(camW, camH, outW, outH, fps, kbps, gopMs) -> surfaceId | "ERR:..."
napi_value Start(napi_env env, napi_callback_info info) {
  size_t argc = 7;
  napi_value args[7] = {nullptr};
  napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
  Params p{1280, 720, 720, 1280, 30, 2500, 2000};
  if (argc >= 7) {
    napi_get_value_int32(env, args[0], &p.camW);
    napi_get_value_int32(env, args[1], &p.camH);
    napi_get_value_int32(env, args[2], &p.outW);
    napi_get_value_int32(env, args[3], &p.outH);
    napi_get_value_int32(env, args[4], &p.fps);
    napi_get_value_int32(env, args[5], &p.kbps);
    napi_get_value_int32(env, args[6], &p.gopMs);
  }
  // 清理旧实例
  if (g_thr.joinable()) {
    g_stop.store(true);
    g_cv.notify_all();
    g_thr.join();
  }
  {
    std::lock_guard<std::mutex> lk(g_outMu);
    g_q.clear();
    g_cfgAnnexB.clear();
    g_pktFrames = g_pktKeys = g_pktCfg = g_pktDropQ = 0;
  }
  {
    std::lock_guard<std::mutex> lk(g_pvMu);
    g_pvNew = false;
    g_pvBuf.clear();
  }
  g_stop.store(false);
  g_frameFlag.store(false);
  {
    std::lock_guard<std::mutex> lk(g_mu);
    g_ready = false;
    g_readyMsg.clear();
  }
  if (p.camW < 64 || p.camH < 64 || p.outW < 64 || p.outH < 64) {
    napi_value ret = nullptr;
    napi_create_string_utf8(env, "ERR:badSize", NAPI_AUTO_LENGTH, &ret);
    return ret;
  }
  g_thr = std::thread(workerMain, p);
  std::string msg;
  {
    std::unique_lock<std::mutex> lk(g_mu);
    g_cv.wait_for(lk, std::chrono::milliseconds(5000), [] { return g_ready; });
    msg = g_readyMsg;
    if (!g_ready) msg = "ERR:timeout";
  }
  napi_value ret = nullptr;
  napi_create_string_utf8(env, msg.c_str(), NAPI_AUTO_LENGTH, &ret);
  return ret;
}

// poll() -> ArrayBuffer(PCV1) | null
napi_value Poll(napi_env env, napi_callback_info info) {
  (void)info;
  Packet pk;
  std::vector<uint8_t> cfg;
  bool has = false;
  {
    std::lock_guard<std::mutex> lk(g_outMu);
    if (!g_q.empty()) {
      pk = std::move(g_q.front());
      g_q.pop_front();
      has = true;
      if (pk.key && !g_cfgAnnexB.empty()) cfg = g_cfgAnnexB;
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
  uint8_t* q = static_cast<uint8_t*>(dst);
  q[0] = 'P';
  q[1] = 'C';
  q[2] = 'V';
  q[3] = '1';
  q[4] = pk.key ? 1 : 0;
  size_t off = 5;
  if (!cfg.empty()) {
    memcpy(q + off, cfg.data(), cfg.size());
    off += cfg.size();
  }
  memcpy(q + off, pk.data.data(), pk.data.size());
  return out;
}

// preview() -> ArrayBuffer(RGBA, pvW×pvH) | null
napi_value Preview(napi_env env, napi_callback_info info) {
  (void)info;
  std::vector<uint8_t> buf;
  {
    std::lock_guard<std::mutex> lk(g_pvMu);
    if (!g_pvNew || g_pvBuf.empty()) {
      napi_value nul = nullptr;
      napi_get_null(env, &nul);
      return nul;
    }
    buf.swap(g_pvBuf);
    g_pvNew = false;
  }
  napi_value out = nullptr;
  void* dst = nullptr;
  if (napi_create_arraybuffer(env, buf.size(), &dst, &out) != napi_ok || !dst) {
    napi_value nul = nullptr;
    napi_get_null(env, &nul);
    return nul;
  }
  memcpy(dst, buf.data(), buf.size());
  return out;
}

// config(smooth, whiten, bright, on, rot180)
napi_value Config(napi_env env, napi_callback_info info) {
  size_t argc = 5;
  napi_value args[5] = {nullptr};
  napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
  int v[5] = {30, 16, 0, 1, 0};
  for (int i = 0; i < 5 && i < (int)argc; i++) {
    napi_get_value_int32(env, args[i], &v[i]);
  }
  g_cfgSmooth.store(v[0]);
  g_cfgWhiten.store(v[1]);
  g_cfgBright.store(v[2]);
  g_cfgBeautyOn.store(v[3] ? 1 : 0);
  g_cfgRot180.store(v[4] ? 1 : 0);
  napi_value undef = nullptr;
  napi_get_undefined(env, &undef);
  return undef;
}

// debug(winFlip, camFlip)
napi_value Debug(napi_env env, napi_callback_info info) {
  size_t argc = 2;
  napi_value args[2] = {nullptr};
  napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
  int a = 1, b = 0;
  if (argc >= 2) {
    napi_get_value_int32(env, args[0], &a);
    napi_get_value_int32(env, args[1], &b);
  }
  g_dbgWinFlip.store(a ? 1 : 0);
  g_dbgCamFlip.store(b ? 1 : 0);
  napi_value undef = nullptr;
  napi_get_undefined(env, &undef);
  return undef;
}

// stat() -> string
napi_value Stat(napi_env env, napi_callback_info info) {
  (void)info;
  char buf[400];
  int qsz = 0;
  {
    std::lock_guard<std::mutex> lk(g_outMu);
    qsz = (int)g_q.size();
  }
  double ms = nowMs() - g_tStat0;
  int n = g_glN > 0 ? g_glN : 1;
  snprintf(buf, sizeof(buf),
           "frames=%d;keys=%d;cfg=%d;q=%d;drop=%d;gl=%.1f;sw=%.1f;pv=%d;updErr=%d;w=%d;h=%d;ms=%.0f",
           g_pktFrames, g_pktKeys, g_pktCfg, qsz, g_pktDropQ, g_glAcc / n, g_swapAcc / n, g_pvCount,
           g_updErr, g_encW, g_encH, ms);
  napi_value ret = nullptr;
  napi_create_string_utf8(env, buf, NAPI_AUTO_LENGTH, &ret);
  return ret;
}

// stop()
napi_value Stop(napi_env env, napi_callback_info info) {
  (void)info;
  g_stop.store(true);
  g_frameFlag.store(false);
  g_cv.notify_all();
  if (g_thr.joinable()) {
    g_thr.join();
  }
  napi_value undef = nullptr;
  napi_get_undefined(env, &undef);
  return undef;
}

napi_value Init(napi_env env, napi_value exports) {
  napi_property_descriptor desc[] = {
    {"start", nullptr, Start, nullptr, nullptr, nullptr, napi_default, nullptr},
    {"poll", nullptr, Poll, nullptr, nullptr, nullptr, napi_default, nullptr},
    {"preview", nullptr, Preview, nullptr, nullptr, nullptr, napi_default, nullptr},
    {"config", nullptr, Config, nullptr, nullptr, nullptr, napi_default, nullptr},
    {"debug", nullptr, Debug, nullptr, nullptr, nullptr, napi_default, nullptr},
    {"stat", nullptr, Stat, nullptr, nullptr, nullptr, napi_default, nullptr},
    {"stop", nullptr, Stop, nullptr, nullptr, nullptr, napi_default, nullptr},
  };
  napi_define_properties(env, exports, sizeof(desc) / sizeof(desc[0]), desc);
  return exports;
}

} // namespace

NAPI_MODULE(NODE_GYP_MODULE_NAME, Init)
