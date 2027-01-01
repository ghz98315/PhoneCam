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

## 结论与后续方向

**沿 ArkTS CPU 逐像素实现原生美颜不可行**。若仍要推进，需换执行单元：

- **GPU 路径**：ArkGraphics / Native EGL 着色器处理 PixelMap 或 Surface（与网页 WebGL 等价），是唯一可能达到实时帧率的方案，但开发量大、需处理相机缓冲与签名权限；
- **Native C++ (NAPI) 路径**：用 SIMD/多线程优化盒式模糊，仍受限于手机 CPU 与内存带宽，720×1280 下能否到 15fps 需实测；
- **降分辨率路径**：将采集降到 360×640 再 CPU 美颜，计算量降 4×，预计 3–5fps，画质与流畅度均不及现有网页模式。

当前建议沿用方案 A：需要美颜用网页模式，原生模式作为稳定兜底与原生麦克风通道。
