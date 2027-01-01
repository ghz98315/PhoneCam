#include "gl_beauty.h"
#include <cstdio>
#include <cstring>
#include <hilog/log.h>
#include <EGL/eglext.h>

#define NB_LOG(fmt, ...) OH_LOG_Print(LOG_APP, LOG_INFO, 0xFF00, "nativebeauty", fmt, ##__VA_ARGS__)

namespace {

const char* kVS =
  "attribute vec2 a_pos;\n"
  "varying vec2 v_uv;\n"
  "void main(){\n"
  "  v_uv = a_pos * 0.5 + 0.5;\n"
  "  gl_Position = vec4(a_pos, 0.0, 1.0);\n"
  "}\n";

// 9-tap 分离高斯（5 次采样），水平/垂直各一遍
const char* kFSBlur =
  "precision mediump float;\n"
  "varying vec2 v_uv;\n"
  "uniform sampler2D u_tex;\n"
  "uniform vec2 u_dir;\n"
  "void main(){\n"
  "  vec4 c = texture2D(u_tex, v_uv) * 0.227027;\n"
  "  c += texture2D(u_tex, v_uv + u_dir * 1.384615) * 0.316216;\n"
  "  c += texture2D(u_tex, v_uv - u_dir * 1.384615) * 0.316216;\n"
  "  c += texture2D(u_tex, v_uv + u_dir * 3.230769) * 0.070270;\n"
  "  c += texture2D(u_tex, v_uv - u_dir * 3.230769) * 0.070270;\n"
  "  gl_FragColor = c;\n"
  "}\n";

const char* kFSCombine =
  "precision mediump float;\n"
  "varying vec2 v_uv;\n"
  "uniform sampler2D u_orig;\n"
  "uniform sampler2D u_blur;\n"
  "uniform float u_mix;\n"
  "uniform float u_white;\n"
  "uniform float u_bright;\n"
  "void main(){\n"
  "  vec4 o = texture2D(u_orig, v_uv);\n"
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
  GLenum e0 = glGetError();
  glShaderSource(sh, 1, &src, nullptr);
  glCompileShader(sh);
  GLint ok = 0;
  glGetShaderiv(sh, GL_COMPILE_STATUS, &ok);
  char log[512] = {0};
  GLsizei logLen = 0;
  glGetShaderInfoLog(sh, sizeof(log) - 1, &logLen, log);
  log[sizeof(log) - 1] = '\0';
  NB_LOG("shader type=%{public}d id=%{public}u e0=0x%{public}x ok=%{public}d logLen=%{public}d glErr=0x%{public}x log=%{public}s",
         type, sh, e0, ok, logLen, glGetError(), log);
  if (!ok) {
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
    char log[512];
    glGetProgramInfoLog(p, sizeof(log), nullptr, log);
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
  width_ = height_ = 0;
}

bool BeautyGpu::init() {
  dpy_ = eglGetPlatformDisplay(EGL_PLATFORM_OHOS_KHR, nullptr, nullptr);
  NB_LOG("platform display ok=%{public}d", dpy_ != EGL_NO_DISPLAY ? 1 : 0);
  if (dpy_ == EGL_NO_DISPLAY) {
    dpy_ = eglGetDisplay(EGL_DEFAULT_DISPLAY);
  }
  if (dpy_ == EGL_NO_DISPLAY || !eglInitialize(dpy_, nullptr, nullptr)) {
    NB_LOG("nativebeauty eglInitialize fail\n");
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
    NB_LOG("nativebeauty eglChooseConfig fail\n");
    return false;
  }
  EGLint pbufAttr[] = { EGL_WIDTH, 1, EGL_HEIGHT, 1, EGL_NONE };
  surf_ = eglCreatePbufferSurface(dpy_, cfg, pbufAttr);
  EGLint ctxAttr[] = { EGL_CONTEXT_CLIENT_VERSION, 3, EGL_NONE };
  ctx_ = eglCreateContext(dpy_, cfg, EGL_NO_CONTEXT, ctxAttr);
  if (surf_ == EGL_NO_SURFACE || ctx_ == EGL_NO_CONTEXT ||
      !eglMakeCurrent(dpy_, surf_, surf_, ctx_)) {
    NB_LOG("nativebeauty eglMakeCurrent fail\n");
    return false;
  }
  NB_LOG("EGL current, renderer=%{public}s, version=%{public}s, glErr=0x%{public}x",
         glGetString(GL_RENDERER), glGetString(GL_VERSION), glGetError());
  progBlur_ = linkProgram(kVS, kFSBlur);
  progCombine_ = linkProgram(kVS, kFSCombine);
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
  combPos_ = glGetAttribLocation(progCombine_, "a_pos");
  combUv_ = glGetAttribLocation(progCombine_, "v_uv");
  combOrig_ = glGetUniformLocation(progCombine_, "u_orig");
  combBlur_ = glGetUniformLocation(progCombine_, "u_blur");
  combMix_ = glGetUniformLocation(progCombine_, "u_mix");
  combWhite_ = glGetUniformLocation(progCombine_, "u_white");
  combBright_ = glGetUniformLocation(progCombine_, "u_bright");
  ready_ = true;
  NB_LOG("EGL/GLES2 ready, renderer=%{public}s, version=%{public}s",
         glGetString(GL_RENDERER), glGetString(GL_VERSION));
  return true;
}

bool BeautyGpu::ensureSize(int w, int h) {
  if (width_ == w && height_ == h && texOrig_) return true;
  destroyTargets();
  int hw = w / 2;
  int hh = h / 2;
  if (hw < 1) hw = 1;
  if (hh < 1) hh = 1;
  texOrig_ = createTexture(w, h);
  texA_ = createTexture(hw, hh);
  texB_ = createTexture(hw, hh);
  texOut_ = createTexture(w, h);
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
    NB_LOG("nativebeauty FBO incomplete\n");
    destroyTargets();
    return false;
  }
  width_ = w;
  height_ = h;
  return true;
}

bool BeautyGpu::process(const uint8_t* rgba, int w, int h,
                        float smooth, float whiten, float bright,
                        uint8_t* out) {
  if (w < 2 || h < 2 || !rgba || !out) return false;
  if (!ready_ && !init()) return false;
  static int calls = 0;
  bool logThis = (calls++ % 30 == 0);
  if (logThis) {
    NB_LOG("process w=%d h=%d smooth=%.3f whiten=%.3f bright=%.3f", w, h, smooth, whiten, bright);
  }
  if (!ensureSize(w, h)) return false;
  if (eglMakeCurrent(dpy_, surf_, surf_, ctx_) != EGL_TRUE) return false;

  int hw = w / 2;
  int hh = h / 2;
  if (hw < 1) hw = 1;
  if (hh < 1) hh = 1;

  // 上传原图 RGBA（确保活动纹理单元为 0）
  glActiveTexture(GL_TEXTURE0);
  glBindTexture(GL_TEXTURE_2D, texOrig_);
  glTexSubImage2D(GL_TEXTURE_2D, 0, 0, 0, w, h, GL_RGBA, GL_UNSIGNED_BYTE, rgba);

  glBindBuffer(GL_ARRAY_BUFFER, vbo_);
  glEnableVertexAttribArray(0);

  auto drawQuad = [](GLint posLoc, GLint uvLoc) {
    if (posLoc >= 0) {
      glVertexAttribPointer(posLoc, 2, GL_FLOAT, GL_FALSE, 0, nullptr);
      glEnableVertexAttribArray(posLoc);
    }
    if (uvLoc >= 0) {
      // v_uv 由 a_pos 推导，无需单独 buffer，但确保 uv varying 由顶点着色器输出
      (void)uvLoc;
    }
    glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);
  };

  // Pass1: 水平模糊（半分辨率）
  glBindFramebuffer(GL_FRAMEBUFFER, fboA_);
  glViewport(0, 0, hw, hh);
  glUseProgram(progBlur_);
  glActiveTexture(GL_TEXTURE0);
  glBindTexture(GL_TEXTURE_2D, texOrig_);
  glUniform1i(blurTex_, 0);
  glUniform2f(blurDir_, 1.0f / hw, 0.0f);
  drawQuad(blurPos_, blurUv_);

  // Pass2: 垂直模糊
  glBindFramebuffer(GL_FRAMEBUFFER, fboB_);
  glViewport(0, 0, hw, hh);
  glBindTexture(GL_TEXTURE_2D, texA_);
  glUniform2f(blurDir_, 0.0f, 1.0f / hh);
  drawQuad(blurPos_, blurUv_);

  // Pass3: 原图与模糊混合 + 美白/提亮
  glBindFramebuffer(GL_FRAMEBUFFER, fboOut_);
  glViewport(0, 0, w, h);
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
  drawQuad(combPos_, combUv_);

  glReadPixels(0, 0, w, h, GL_RGBA, GL_UNSIGNED_BYTE, out);
  GLenum err = glGetError();
  if (logThis) {
    NB_LOG("px in=%d,%d,%d,%d out=%d,%d,%d,%d err=0x%x",
           rgba[0], rgba[1], rgba[2], rgba[3], out[0], out[1], out[2], out[3], err);
  }
  if (err != GL_NO_ERROR) {
    return false;
  }
  return true;
}
