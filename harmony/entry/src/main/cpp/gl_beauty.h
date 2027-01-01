#ifndef PHONECAM_GL_BEAUTY_H
#define PHONECAM_GL_BEAUTY_H

#include <cstdint>
#include <EGL/egl.h>
#include <GLES3/gl3.h>

class BeautyGpu {
public:
  static BeautyGpu& instance();
  bool process(const uint8_t* rgba, int w, int h,
               float smooth, float whiten, float bright,
               uint8_t* out);
  ~BeautyGpu();

private:
  BeautyGpu() = default;
  bool init();
  bool ensureSize(int w, int h);
  GLuint compileShader(GLenum type, const char* src);
  GLuint linkProgram(const char* vs, const char* fs);
  GLuint createTexture(int w, int h);
  void destroyTargets();

  bool ready_ = false;
  EGLDisplay dpy_ = EGL_NO_DISPLAY;
  EGLContext ctx_ = EGL_NO_CONTEXT;
  EGLSurface surf_ = EGL_NO_SURFACE;

  GLuint progBlur_ = 0;
  GLuint progCombine_ = 0;
  GLuint vbo_ = 0;
  GLuint texOrig_ = 0;
  GLuint texA_ = 0;
  GLuint texB_ = 0;
  GLuint texOut_ = 0;
  GLuint fboA_ = 0;
  GLuint fboB_ = 0;
  GLuint fboOut_ = 0;
  int width_ = 0;
  int height_ = 0;
  GLint blurPos_ = -1, blurUv_ = -1, blurTex_ = -1, blurDir_ = -1;
  GLint combPos_ = -1, combUv_ = -1, combOrig_ = -1, combBlur_ = -1;
  GLint combMix_ = -1, combWhite_ = -1, combBright_ = -1;
};

#endif
