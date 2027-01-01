#ifndef PHONECAM_GL_BEAUTY_H
#define PHONECAM_GL_BEAUTY_H

#include <cstdint>
#include <EGL/egl.h>
#include <GLES3/gl3.h>

// 第二阶段实验：GL 旋转 + 美颜，原地处理（输入横屏 RGBA → 输出竖屏 RGBA，同一缓冲区）
class BeautyGpu {
public:
  static BeautyGpu& instance();
  // io: 原地缓冲区，长度 w*h*4 字节。rot: 0=不旋转, 1=顺时针90°, 2=顺时针270°
  // 返回 true 成功（io 内已是旋转后的输出）；false 失败（io 内容未定义，调用方需回退）
  bool process(uint8_t* io, int w, int h, int rot,
               float smooth, float whiten, float bright);
  ~BeautyGpu();

private:
  BeautyGpu() = default;
  bool init();
  bool ensureSize(int w, int h, int ow, int oh);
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
  int inW_ = 0, inH_ = 0;    // 输入横屏尺寸
  int outW_ = 0, outH_ = 0;  // 输出竖屏尺寸
  GLint blurPos_ = -1, blurUv_ = -1, blurTex_ = -1, blurDir_ = -1, blurRot_ = -1;
  GLint combPos_ = -1, combUv_ = -1, combOrig_ = -1, combBlur_ = -1;
  GLint combMix_ = -1, combWhite_ = -1, combBright_ = -1, combRot_ = -1;
};

#endif
