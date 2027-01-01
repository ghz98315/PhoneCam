#include "gl_beauty.h"
#include <cstdio>
#include <cstring>
#include <ctime>
#include <string>
#include <hilog/log.h>
#include <EGL/eglext.h>

#define NB_LOG(fmt, ...) OH_LOG_Print(LOG_APP, LOG_INFO, 0xFF00, "nativebeauty", fmt, ##__VA_ARGS__)

static double nowMs() {
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  return ts.tv_sec * 1000.0 + ts.tv_nsec / 1e6;
}

namespace {

// 顶点：v_uv 为输出（竖屏）归一化坐标 s（0,0=输出左上；glReadPixels 从底行返回，
// 与 PixelMap 行序约定经上一阶段实测一致：identity 时 v_uv=s）。
const char* kVS =
  "attribute vec2 a_pos;\n"
  "varying vec2 v_uv;\n"
  "void main(){\n"
  "  v_uv = a_pos * 0.5 + 0.5;\n"
  "  gl_Position = vec4(a_pos, 0.0, 1.0);\n"
  "}\n";

// 输入原图坐标映射：s 为输出竖屏坐标；u_rot 1=顺时针90°（横→竖）, 2=顺时针270°
const char* kRotFn =
  "uniform float u_rot;\n"
  "vec2 mapUV(vec2 s){\n"
  "  if (u_rot > 1.5) return vec2(1.0 - s.y, s.x);\n"
  "  if (u_rot > 0.5) return vec2(s.y, 1.0 - s.x);\n"
  "  return s;\n"
  "}\n";

// 9-tap 分离高斯（5 次采样）；对原图采样时经 mapUV 旋转，对中间纹理（texA）时 u_rot=0
const char* kFSBlurHead =
  "precision mediump float;\n"
  "varying vec2 v_uv;\n"
  "uniform sampler2D u_tex;\n"
  "uniform vec2 u_dir;\n";

const char* kFSBlurBody =
  "void main(){\n"
  "  vec2 c0 = mapUV(v_uv);\n"
  "  vec4 c = texture2D(u_tex, c0) * 0.227027;\n"
  "  c += texture2D(u_tex, c0 + u_dir * 1.384615) * 0.316216;\n"
  "  c += texture2D(u_tex, c0 - u_dir * 1.384615) * 0.316216;\n"
  "  c += texture2D(u_tex, c0 + u_dir * 3.230769) * 0.070270;\n"
  "  c += texture2D(u_tex, c0 - u_dir * 3.230769) * 0.070270;\n"
  "  gl_FragColor = c;\n"
  "}\n";

const char* kFSCombineHead =
  "precision mediump float;\n"
  "varying vec2 v_uv;\n"
  "uniform sampler2D u_orig;\n"
  "uniform sampler2D u_blur;\n"
  "uniform float u_mix;\n"
  "uniform float u_white;\n"
  "uniform float u_bright;\n";

const char* kFSCombineBody =
  "void main(){\n"
  "  vec4 o = texture2D(u_orig, mapUV(v_uv));\n"
  "  vec4 b = texture2D(u_blur, v_uv);\n"
  "  vec3 c = mix(o.rgb, b.rgb, u_mix);\n"
  "  c = c + (1.0 - c) * u_white * 0.25 + u_bright;\n"
  "  gl_FragColor = vec4(clamp(c, 0.0, 1.0), o.a);\n"
  "}\n";

} // namespace

BeautyGpu& BeautyGpu::instance() {
  static BeautyGpu inst;
  return inst;
}

BeautyGpu::~BeautyGpu() {
  destroyTargets();
  if (progBlur_) glDeleteProgram(progBlur_);
  if (progCombine_) glDeleteProgram(progCombine_);
  if (vbo_) glDeleteBuffers(1, &vbo_);
  if (dpy_ != EGL_NO_DISPLAY) {
    eglMakeCurrent(dpy_, EGL_NO_SURFACE, EGL_NO_SURFACE, EGL_NO_CONTEXT);
    if (ctx_ != EGL_NO_CONTEXT) eglDestroyContext(dpy_, ctx_);
    if (surf_ != EGL_NO_SURFACE) eglDestroySurface(dpy_, surf_);
    eglTerminate(dpy_);
  }
}

GLuint BeautyGpu::compileShader(GLenum type, const char* src) {
  GLuint sh = glCreateShader(type);
  glShaderSource(sh, 1, &src, nullptr);
  glCompileShader(sh);
  GLint ok = 0;
  glGetShaderiv(sh, GL_COMPILE_STATUS, &ok);
  if (!ok) {
    char log[512] = {0};
    GLsizei logLen = 0;
    glGetShaderInfoLog(sh, sizeof(log) - 1, &logLen, log);
    NB_LOG("shader compile fail: %{public}s", log);
    glDeleteShader(sh);
    return 0;
  }
  return sh;
}

GLuint BeautyGpu::linkProgram(const char* vs, const char* fs) {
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
    glGetProgramInfoLog(p, sizeof(log) - 1, nullptr, log);
    NB_LOG("program link fail: %{public}s", log);
    glDeleteProgram(p);
    return 0;
  }
  return p;
}

GLuint BeautyGpu::createTexture(int w, int h) {
  GLuint tex = 0;
  glGenTextures(1, &tex);
  glBindTexture(GL_TEXTURE_2D, tex);
  glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, w, h, 0, GL_RGBA, GL_UNSIGNED_BYTE, nullptr);
  glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR);
  glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR);
  glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE);
  glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE);
  return tex;
}

void BeautyGpu::destroyTargets() {
  if (fboA_) glDeleteFramebuffers(1, &fboA_);
  if (fboB_) glDeleteFramebuffers(1, &fboB_);
  if (fboOut_) glDeleteFramebuffers(1, &fboOut_);
  if (texOrig_) glDeleteTextures(1, &texOrig_);
  if (texA_) glDeleteTextures(1, &texA_);
  if (texB_) glDeleteTextures(1, &texB_);
  if (texOut_) glDeleteTextures(1, &texOut_);
  fboA_ = fboB_ = fboOut_ = 0;
  texOrig_ = texA_ = texB_ = texOut_ = 0;
  inW_ = inH_ = outW_ = outH_ = 0;
}

bool BeautyGpu::init() {
  dpy_ = eglGetPlatformDisplay(EGL_PLATFORM_OHOS_KHR, nullptr, nullptr);
  if (dpy_ == EGL_NO_DISPLAY) {
    dpy_ = eglGetDisplay(EGL_DEFAULT_DISPLAY);
  }
  if (dpy_ == EGL_NO_DISPLAY || !eglInitialize(dpy_, nullptr, nullptr)) {
    NB_LOG("nativebeauty eglInitialize fail");
    return false;
  }
  eglBindAPI(EGL_OPENGL_ES_API);
  EGLint cfgAttr[] = {
    EGL_SURFACE_TYPE, EGL_PBUFFER_BIT,
    EGL_RENDERABLE_TYPE, EGL_OPENGL_ES3_BIT,
    EGL_NONE
  };
  EGLConfig cfg = nullptr;
  EGLint num = 0;
  if (!eglChooseConfig(dpy_, cfgAttr, &cfg, 1, &num) || num < 1) {
    NB_LOG("nativebeauty eglChooseConfig fail");
    return false;
  }
  EGLint pbufAttr[] = { EGL_WIDTH, 1, EGL_HEIGHT, 1, EGL_NONE };
  surf_ = eglCreatePbufferSurface(dpy_, cfg, pbufAttr);
  EGLint ctxAttr[] = { EGL_CONTEXT_CLIENT_VERSION, 3, EGL_NONE };
  ctx_ = eglCreateContext(dpy_, cfg, EGL_NO_CONTEXT, ctxAttr);
  if (surf_ == EGL_NO_SURFACE || ctx_ == EGL_NO_CONTEXT ||
      !eglMakeCurrent(dpy_, surf_, surf_, ctx_)) {
    NB_LOG("nativebeauty eglMakeCurrent fail");
    return false;
  }
  NB_LOG("EGL current, renderer=%{public}s, version=%{public}s",
         glGetString(GL_RENDERER), glGetString(GL_VERSION));

  std::string fsBlur = std::string(kFSBlurHead) + kRotFn + kFSBlurBody;
  std::string fsComb = std::string(kFSCombineHead) + kRotFn + kFSCombineBody;
  progBlur_ = linkProgram(kVS, fsBlur.c_str());
  progCombine_ = linkProgram(kVS, fsComb.c_str());
  if (!progBlur_ || !progCombine_) return false;
  glGenBuffers(1, &vbo_);
  glBindBuffer(GL_ARRAY_BUFFER, vbo_);
  static const float quad[] = { -1, -1, 1, -1, -1, 1, 1, 1 };
  glBufferData(GL_ARRAY_BUFFER, sizeof(quad), quad, GL_STATIC_DRAW);
  glDisable(GL_DEPTH_TEST);
  glDisable(GL_BLEND);

  blurPos_ = glGetAttribLocation(progBlur_, "a_pos");
  blurUv_ = glGetAttribLocation(progBlur_, "v_uv");
  blurTex_ = glGetUniformLocation(progBlur_, "u_tex");
  blurDir_ = glGetUniformLocation(progBlur_, "u_dir");
  blurRot_ = glGetUniformLocation(progBlur_, "u_rot");
  combPos_ = glGetAttribLocation(progCombine_, "a_pos");
  combUv_ = glGetAttribLocation(progCombine_, "v_uv");
  combOrig_ = glGetUniformLocation(progCombine_, "u_orig");
  combBlur_ = glGetUniformLocation(progCombine_, "u_blur");
  combMix_ = glGetUniformLocation(progCombine_, "u_mix");
  combWhite_ = glGetUniformLocation(progCombine_, "u_white");
  combBright_ = glGetUniformLocation(progCombine_, "u_bright");
  combRot_ = glGetUniformLocation(progCombine_, "u_rot");
  ready_ = true;
  return true;
}

bool BeautyGpu::ensureSize(int w, int h, int ow, int oh) {
  if (inW_ == w && inH_ == h && outW_ == ow && outH_ == oh && texOrig_) return true;
  destroyTargets();
  int hw = ow / 2;
  int hh = oh / 2;
  if (hw < 1) hw = 1;
  if (hh < 1) hh = 1;
  texOrig_ = createTexture(w, h);
  texA_ = createTexture(hw, hh);
  texB_ = createTexture(hw, hh);
  texOut_ = createTexture(ow, oh);
  glGenFramebuffers(1, &fboA_);
  glGenFramebuffers(1, &fboB_);
  glGenFramebuffers(1, &fboOut_);
  auto attach = [](GLuint fbo, GLuint tex) {
    glBindFramebuffer(GL_FRAMEBUFFER, fbo);
    glFramebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, tex, 0);
    return glCheckFramebufferStatus(GL_FRAMEBUFFER) == GL_FRAMEBUFFER_COMPLETE;
  };
  bool ok = attach(fboA_, texA_) && attach(fboB_, texB_) && attach(fboOut_, texOut_);
  glBindFramebuffer(GL_FRAMEBUFFER, 0);
  if (!ok) {
    NB_LOG("nativebeauty FBO incomplete");
    destroyTargets();
    return false;
  }
  inW_ = w;
  inH_ = h;
  outW_ = ow;
  outH_ = oh;
  return true;
}

bool BeautyGpu::process(uint8_t* io, int w, int h, int rot,
                        float smooth, float whiten, float bright) {
  if (w < 2 || h < 2 || !io) return false;
  if (!ready_ && !init()) return false;
  if (rot != 0 && rot != 1 && rot != 2) return false;
  int ow = rot == 0 ? w : h;
  int oh = rot == 0 ? h : w;
  if (ow < 2 || oh < 2) return false;
  if (!ensureSize(w, h, ow, oh)) return false;
  if (eglMakeCurrent(dpy_, surf_, surf_, ctx_) != EGL_TRUE) return false;

  const float rotF = rot == 0 ? 0.0f : (rot == 1 ? 1.0f : 2.0f);
  int hw = ow / 2;
  int hh = oh / 2;
  if (hw < 1) hw = 1;
  if (hh < 1) hh = 1;

  double t0 = nowMs();
  // 上传原图 RGBA（io 横屏 w×h）
  glActiveTexture(GL_TEXTURE0);
  glBindTexture(GL_TEXTURE_2D, texOrig_);
  glTexSubImage2D(GL_TEXTURE_2D, 0, 0, 0, w, h, GL_RGBA, GL_UNSIGNED_BYTE, io);

  glBindBuffer(GL_ARRAY_BUFFER, vbo_);
  glEnableVertexAttribArray(0);
  double t1 = nowMs();

  // Pass1: 模糊方向取"输出横向"：rot=0 时原图 u 轴，旋转时原图 v 轴（映射到输出横向）
  float dir1x = rot == 0 ? 2.0f / w : 0.0f;
  float dir1y = rot == 0 ? 0.0f : 2.0f / h;
  glBindFramebuffer(GL_FRAMEBUFFER, fboA_);
  glViewport(0, 0, hw, hh);
  glUseProgram(progBlur_);
  glBindTexture(GL_TEXTURE_2D, texOrig_);
  glUniform1i(blurTex_, 0);
  glUniform2f(blurDir_, dir1x, dir1y);
  glUniform1f(blurRot_, rotF);
  glVertexAttribPointer(blurPos_, 2, GL_FLOAT, GL_FALSE, 0, nullptr);
  glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);

  // Pass2: 垂直模糊（中间纹理无旋转，u_rot=0）
  glBindFramebuffer(GL_FRAMEBUFFER, fboB_);
  glViewport(0, 0, hw, hh);
  glBindTexture(GL_TEXTURE_2D, texA_);
  glUniform2f(blurDir_, 0.0f, 2.0f / oh);
  glUniform1f(blurRot_, 0.0f);
  glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);

  // Pass3: 原图(旋转采样) 与模糊(输出坐标)混合 + 美白/提亮
  glBindFramebuffer(GL_FRAMEBUFFER, fboOut_);
  glViewport(0, 0, ow, oh);
  glUseProgram(progCombine_);
  glActiveTexture(GL_TEXTURE0);
  glBindTexture(GL_TEXTURE_2D, texOrig_);
  glUniform1i(combOrig_, 0);
  glActiveTexture(GL_TEXTURE1);
  glBindTexture(GL_TEXTURE_2D, texB_);
  glUniform1i(combBlur_, 1);
  glUniform1f(combMix_, smooth * 0.65f);
  glUniform1f(combWhite_, whiten * 0.25f);
  glUniform1f(combBright_, bright * 0.6f / 255.0f);
  glUniform1f(combRot_, rotF);
  glVertexAttribPointer(combPos_, 2, GL_FLOAT, GL_FALSE, 0, nullptr);
  glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
  double t2 = nowMs();

  // 读回竖屏输出，原地写入 io（w*h*4 与 ow*oh*4 相等）
  glReadPixels(0, 0, ow, oh, GL_RGBA, GL_UNSIGNED_BYTE, io);
  GLenum err = glGetError();
  double t3 = nowMs();

  static int calls = 0;
  if (calls++ % 60 == 0) {
    NB_LOG("process w=%{public}d h=%{public}d rot=%{public}d up=%{public}d draw=%{public}d read=%{public}d ms err=0x%{public}x",
           w, h, rot, (int)(t1 - t0), (int)(t2 - t1), (int)(t3 - t2), err);
  }
  return err == GL_NO_ERROR;
}
