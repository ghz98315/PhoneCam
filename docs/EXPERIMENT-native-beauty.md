# 实验记录：原生模式手机端 CPU 美颜（分支 exp/native-beauty）

日期：2027-01-01
状态：**失败 / 不建议继续沿此路径投入**
隔离方式：独立 git worktree `D:\github\PhoneCam-exp-beauty`，分支 `exp/native-beauty`，未合并 `main`、未 push。

## 目标

验证能否在鸿蒙原生模式下（Camera Kit → ImageReceiver → JPEG 推流）于手机端对帧做美颜，使电脑端控制台的美颜滑杆对原生模式生效，且不影响推流可用性。

## 实现

在 `NativePage.applyBeauty(pm)` 中，于 `pm.rotate(rot)` 之后、`packToData` 之前同步执行：

- 从 `config.beauty` 解析 `on / smooth / whiten / brightness`（电脑端设置实时下发）；
- `readPixelsToBufferSync` 读取 RGBA_8888 像素；
- 1/4 降采样 + 两轮 1D 分离盒式模糊（近似高斯）做磨皮；
- 双线性上采样与原图按 `smooth * 0.65` 混合，叠加美白与亮度偏移；
- `writeAllPixelsFromBufferSync` 写回，再编码 JPEG 推流。

编译：`hvigor BUILD SUCCESSFUL`（25s）。

## 真机实测（nova CRS-AL00 / HarmonyOS 7.0 API 26，720×1280 后置）

| 阶段 | 帧率 | 现象 |
|---|---|---|
| 正式版基线（无美颜） | 8–9.4 fps | 收帧、推流、缩略预览稳定 |
| 实验版默认美颜开启（smooth 30 / whiten 16） | **0.74 fps** | UI 线程被同步逐像素处理阻塞 |
| 下发 `beauty_on=false` 后 7 秒 | 0.98 fps（未恢复） | `config` 已由服务端推送，但手机 UI/WS 回调线程仍阻塞，无法处理关闭指令 |
| 日志 `diag` | `sent` 停在 20，`reads` 停在 38，`rejects` 由 115 涨至 408 | 收帧循环停摆，缓冲池耗尽 |

验后已卸载实验 HAP 并恢复正式版，原生采集回到 8.97 fps，恢复正常。

## 根因

1. 720×1280 RGBA 共 921,600 像素（约 3.7 MB 缓冲），ArkTS 逐像素双线性插值 + 缓冲读写为同步执行，单帧耗时约 1 秒量级，比原本 100–150 ms 的编码推流链路慢一个数量级。
2. 该阻塞发生在 ArkUI/WS 同一线程，导致配置下发与收帧循环同时失效，无法运行时回退。
3. 相比网页模式 WebGL 着色器（GPU 并行、约 30fps），CPU 逐像素路径不具备可比性。

## 结论（第一阶段）

**沿 ArkTS CPU 逐像素实现原生美颜不可行**。需换执行单元到 GPU。

---

## 第二阶段：NAPI + EGL/GLES3 GPU 着色器（技术验证成功）

在同一隔离分支增加原生 C++ 模块 `libnativebeauty.so`（CMake + NAPI + EGL + GLES3）：

- 链路：`PixelMap.readPixelsToBufferSync` → `nativeBeauty.process(rgba, w, h, smooth, whiten, bright)` → 半分辨率两遍分离高斯模糊 + 原图混合/美白合成 → `glReadPixels` → `writeAllPixelsFromBufferSync` → JPEG 编码推流；
- 参数实时读取电脑端 `config.beauty`，状态栏显示「美颜xx/xx」。

### 关键环境发现（踩坑）

1. `eglGetDisplay(EGL_DEFAULT_DISPLAY)` + `EGL_OPENGL_ES2_BIT` 在本机返回**空壳上下文**：`eglMakeCurrent` 成功、`glGetError=0`，但 `glGetString(GL_RENDERER)=(null)`、`glCreateShader` 返回 0，所有 GL 调用为空操作。
2. 必须改用 `eglGetPlatformDisplay(EGL_PLATFORM_OHOS_KHR, nullptr, nullptr)` + `EGL_OPENGL_ES3_BIT` + `EGL_CONTEXT_CLIENT_VERSION=3` + `libGLESv3.so`，才能激活真实 GPU：`Maleoon 920C / OpenGL ES 3.2`，shader 全部编译通过。
3. NDK 日志用 `<hilog/log.h>` 的 `OH_LOG_Print`，字符串与数字需 `%{public}s` / `%{public}d` 才会明文输出（否则显示 `<private>`）。

### 真机实测（nova CRS-AL00，720×1280 后置）

| 配置 | 帧率 | 平均亮度 | 高频细节方差 | 说明 |
|---|---|---|---|---|
| 正式版基线（无美颜） | 8.9–9.4 fps | 104.27 | 46.79 | — |
| GPU 美颜 默认 smooth30/whiten16 | **4.07 fps** | 105.60 | 30.76（−34%） | 温和磨皮，可用 |
| GPU 美颜 强 smooth90/whiten60/bright20 | 4.31 fps | 121.59（+17.3） | 7.55（−84%） | 效果显著但偏糊 |

**结论**：GPU 路径技术上跑通，美颜真实生效且参数可由电脑端控制，帧率相对 CPU 路径提升约 5.5×（0.74 → 4.07fps）；但受限于每帧两次 3.7MB 像素往返拷贝与 `glReadPixels` 同步等待，帧率仍只有无美颜基线的一半，未达到网页模式（WebGL 约 30fps）水平。

### 若要继续优化

- 消除 CPU 像素往返：让相机帧直接进入 GPU 纹理、GPU 渲染结果直接送编码器，避免 `readPixelsToBufferSync` / `glReadPixels` / `writeAllPixelsFromBufferSync` 三次搬运（改动大，需重构相机与编码链路）；
- 或维持方案 A：需要美颜用网页模式，原生模式作为稳定兜底与原生麦克风通道。

实验后已卸载实验 HAP 并恢复正式版（9.41 fps、rotate 0、beauty 默认参数）。
