# 实验记录：原生模式手机端 CPU 美颜（分支 exp/native-beauty）

日期：2027-01-01
状态：**第一阶段 CPU 美颜失败；第五阶段 GPU + H.264 统一管线验证通过，已合回 `main`（2.9.0）**
隔离方式：研发期间位于独立 git worktree `D:\github\PhoneCam-exp-beauty`，分支 `exp/native-beauty`；验证通过后已合并 `main`。下文保留各阶段原始记录与踩坑。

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

---

## 第三阶段：GPU 原地管线（消除 CPU 往返，帧率回到正式版基线）

### 改动（`gl_beauty.h/.cpp`、`napi_init.cpp`、`NativePage.ets`）

1. **旋转并入 GL**：顶点/采样用 `u_rot` uniform 做坐标映射（1=顺时针 90°，2=顺时针 270°），GL 直接输出竖屏（横屏 1280×720 → 竖屏 720×1280），删除 `PixelMap.rotate()` 的全帧重采样；`rotate180` 设置走 `u_rot=2` 分支。
2. **原地缓冲**：ArkTS 复用单个 3.7MB `ArrayBuffer`（横屏读入）→ `nativeBeauty.process(buf, w, h, rot, smooth, whiten, bright)` 原地读入/写回（返回 boolean，不再每帧 `napi_create_arraybuffer` + 回传拷贝）→ 写回复用竖屏 `PixelMap`（`createPixelMapSync` 空图一次创建）。每帧省掉 2 次 3.7MB 分配 + 2 次整帧拷贝。
3. **安全回退**：GL 连续失败 3 次自动关闭 GPU 路径，回到 `PixelMap.rotate + packToData` 旧链路（无美颜）。
4. **分段计时**：`NativePage` 每 3s 在 `diag` 日志输出 read / native / write / pack 平均毫秒；native 侧每 60 帧打印上传/绘制/回读耗时。

### 真机实测（nova CRS-AL00，720×1280 后置，桌面细节场景）

| 配置 | phone_fps 采样 | stream fps | 码率 |
|---|---|---|---|
| 正式版 2008003 基线（同场景） | 10.4 / 8.4 / 7.1 | 7–9 | 10–13 Mbps |
| 实验版 GPU 美颜 默认 30/16（第三阶段） | 8.6 / 8.5 | 7–8 | 8–9 Mbps |
| 实验版 美颜关（仅 GL 旋转） | 7.4 / 6.9 / 7.2 | 7–8 | 2.1–2.2 Mbps* |
| 实验版 强美颜 90/60/20 | 9.3 / 7.9 / 9.2 | 7–11 | 1.5–2.4 Mbps* |
| 第二阶段（读/写中间缓冲） | 4.07 | — | — |

\* 关美颜/强美颜两组为镜头被遮挡的模糊场景，码率不可与桌面场景比较，只看帧率。

分段耗时（`diag` 日志，ms/帧，桌面场景）：`read=1`、`native=11–14`（上传 5–7 + 绘制约 1 + 回读 4–5）、`write=1`、`pack=35–55`。美颜开关与强度不改变帧率，瓶颈回到 JPEG 编码 `packToData` 与相机 JPEG 解码（正式版同样存在）。

### 功能验证

| 项目 | 结果 |
|---|---|
| 美颜强度排序（同构图，3×3 高频能量） | 关 1.92 > 默认 1.66 > 强 0.90 ✓ |
| 亮度均值（同构图） | 关 115.8 → 默认 119.3 → 强 131.3 ✓ |
| 方向与正式版对照 | 同构图（瓶/书/鼠标/黄盖位置一致），未镜像未旋转 ✓ |
| `rotate=180` | 快照与 180° 旋转后的基准 ncc 0.84 / 0.64，与未旋转基准 ncc −0.07 / −0.04 → `u_rot=2` 分支正确 ✓ |

### 结论

- 第三阶段把「读像素 → GL 处理 → 写像素」的三次 CPU 搬运压到最小（读 1ms、写 1ms、GL 约 12ms），GPU 美颜的帧率代价降到与正式版基线同一水平（7–9 fps 对 7–10 fps，差异在场景波动范围内）。
- 原生模式剩余瓶颈是每帧 JPEG 编码（约 35–55ms）与相机 JPEG 解码，和是否美颜无关。若要再上帧率（目标 25–30fps），下一步应把逐帧 JPEG 换成硬件 H.264（AVCodec Surface 输入，走 PC 端已有的 `PCV1` H.264 接收/直通链路），而不是继续在像素拷贝上抠。
- 实验代码保留在 `exp/native-beauty` 分支（未合并 main、未 push）。验后已卸载实验 HAP 并恢复正式版（2008003，设置恢复默认：rotate 0、beauty 30/16/0）。

---

## 第四阶段：原生模式硬件 H.264 编码探针（30fps 打通）

动机：第三阶段后原生模式帧率上限卡在 JPEG 编解码（pack 35–55ms/帧）。本轮验证「相机 → AVCodec 硬编 → PCV1 → PC 现有 H.264 管线」端到端可行性与实际帧率。

### 实现（`harmony/entry/src/main/cpp/h264_probe.cpp` → `libnativeh264.so`；`NativePage.ets` 探针路径）

- 原生模块导出 `encStart(w,h,fps,kbps,gopMs) -> surfaceId`、`encPoll() -> PCV1 包`、`encStat()`、`encStop()`；用 OH_VideoEncoder（surface 模式，OMX/AVC，Main，VBR，GOP 2000ms）编码。
- 相机改用 `getSupportedOutputCapability(dev, SceneMode.NORMAL_VIDEO)` + `videoProfiles`（`CAMERA_FORMAT_YUV_420_SP`，1280×720）+ `createVideoOutput(profile, encoderSurfaceId)`，相机直接把 NV21 帧写入编码器 surface（零 CPU 拷贝、零美颜/旋转）。
- 输出回调里按 `AVCODEC_BUFFER_FLAGS_CODEC_DATA` 缓存 SPS/PPS，IDR 关键帧前拼上；输出本身已是 Annex-B（`00 00 00 01 67/68…`、关键帧 `…65…`），直接按 `PCV1 + flag + [SPS/PPS] + Annex-B` 打包；ArkTS 3ms 定时器 `encPoll` 轮询 → `ws.send`，PC 端 `H264Ingest` 代码零改动接入。

### 踩坑（都已验证）

1. `OH_VideoEncoder_GetSurface` 必须在 `Configure` 之后、`Prepare` 之前调用；放到 `Prepare` 之后全部返回 0 但**编码器不出帧**（frames=0）。
2. 相机侧必须用 `createVideoOutput(videoProfile, sid)`（NORMAL_VIDEO 能力）；用 `createPreviewOutput(previewProfile, sid)` 指向编码器 surface 同样不出帧。
3. `OH_MD_KEY_BITRATE` 是 int64：必须 `OH_AVFormat_SetLongValue`；用 `SetIntValue` 会被忽略（码率漂到 ~9 Mbps），改后 stream kbps=2500 精确命中目标。

### 真机实测（nova CRS-AL00，后置 1280×720 视频流）

| 指标 | 结果 |
|---|---|
| 手机上报 fps | 29.9 / 30.0 / 29.0 |
| PC stream fps / kbps | 30.0 / 2500（目标 2500） |
| 虚拟摄像头 | `raw_frames` 约 +33/秒（H.264 直通在线），`jpeg_frames` 不再增长 |
| 快照（H.264→ffmpeg→JPEG） | 720p 正常解码出图 |
| 录制（直存不转码） | 4.5s 录得 `h264 + aac`（麦克风音频正常） |

### 发现 / 待解决

1. **录制时长/帧率异常**：直存 4.5s 得到 100 帧、ffprobe 报 `r_frame_rate=60`、duration 1.67s（播放 2 倍速）。原因指向编码器 SPS 带 VUI timing（被 ffmpeg 判为 60fps），与 PC 录制器 `-framerate 30` 不一致。下一阶段需在手机端（编码器时序配置）或 PC 录制器（忽略码流 timing / 重新打散时间戳）修正后再启用原生 H.264 录制。
2. **方向**：相机视频流是横屏 1280×720，实测 `CCW90` 后与正式版竖屏画面同向（ncc 0.753 vs CW90 0.061）——与旧 JPEG 预览流（需 CW90）方向相反，后续接入旋转时以此为准。
3. **颜色**：设置了 `NV21`（与相机 `YUV_420_SP=NV21` 一致），与正式版同场景平均色同属暖色调，未见 U/V 互换迹象（未做严格色卡校验）。
4. 尚无：旋转、美颜、手机缩略预览、配置变更/切换摄像头/重连处理。
5. 下一阶段方案：相机 → `OH_NativeImage`(OES 纹理，把其 surfaceId 交给相机) → GL（旋转 CCW90 + 美颜）→ 渲染到编码器 NativeWindow（`OH_NativeWindow_CreateNativeWindowFromSurfaceId` + `eglCreateWindowSurface`）→ AVCodec → PCV1，一并进行方向、美颜与 30fps。备选：手机发横屏流、PC 端 RawFeed/h264in 加旋转滤镜。

验后已卸载实验版（2009010）并重装正式版 2008003；新装后首次需在弹窗点「允许」授予相机/麦克风权限（坐标约 789,1445，两次）；正式版已恢复推流（JPEG ~8.7fps），设置恢复默认（record_dir=Downloads、rotate 0、beauty 30/16/0）。

---

## 第五阶段：原生 H.264 统一 GL 管线（相机 → OES 纹理 → GL 旋转+美颜 → 编码器 Surface → 30fps 打通）

目标：在第四阶段「相机直送编码器 30fps」的基础上补齐**旋转（竖屏）、美颜、手机缩略预览、前后摄切换**，同时修掉录制 2 倍速问题。实现为独立原生库 `libnativecam.so`（`harmony/entry/src/main/cpp/cam_pipe.cpp`，约 1000 行），`NativePage.ets` 原生路径改为调用它（`nativeCam.start / config / poll / preview / stat / stop`）。

### 管线结构

```
相机 VideoOutput（NORMAL_VIDEO，YUV_420_SP 1280×720，surface = NativeImage 的 surfaceId）
  → OH_NativeImage（OES 外部纹理，onFrameAvailable 唤醒渲染线程）
  → GLES3（Maleoon 920C，单线程渲染，每帧 ~6ms）：
       P0  取样 OES + 方向映射（CCW90 竖屏 / 再加 180°，shader 内 u_rot，不再用 PixelMap.rotate）
       P1/P2  半分辨率分离高斯（横 + 纵）
       P3  合成：磨皮 mix、美白、提亮（参数原子变量热更新）
       P4  拷贝到编码器窗口（eglCreateWindowSurface 的 EGLSurface，eglSwapBuffers 送帧）
       P5  每 300ms 回读 180×320 RGBA 作手机缩略预览
  → OH_VideoEncoder（AVC Main / VBR / 2500kbps / GOP 2000ms）输出 Annex-B
  → 回调拼 PCV1 包入队 → ArkTS 3ms 定时器 poll() → WS 发送 → PC 端 H264Ingest（零改动）
```

### 本轮踩坑与修复

1. **`eglCreateWindowSurface(编码器 NativeWindow)` 返回 `EGL_BAD_MATCH (0x3009)`**
   - 先对编码器窗口 `OH_NativeWindow_NativeWindowHandleOpt(win, SET_BUFFER_GEOMETRY, outW, outH)`（否则后续 eglSwapBuffers 会 BAD_ALLOC，官方 FAQ 明确要求）。
   - 真正的坑：原 EGLConfig 属性没有 `EGL_ALPHA_SIZE 8`，选出的配置与该窗口格式（GET_FORMAT=12，RGBA_8888）不匹配。
   - 解决：改为 `eglGetConfigs` 枚举全部 25 个配置逐个尝试 `eglCreateWindowSurface`，第 0 个（r8g8b8a8）即成功。
2. **画面镜面（自拍文字左右颠倒）**：P0 映射 `c = (1-s.y, s.x)` 实际是沿副对角线的**反射**（det=-1），竖屏构图看似正常但左右颠倒（前摄外套字样 "SNOWFLYING" 被拍成镜像可证）。改为 `c = (1-s.y, 1-s.x)`（真 CCW90 旋转）；`u_rot=1`（旋转 180°）对应 `c = (s.y, s.x)`。修正后前摄文字正常可读、后摄左右也一致。
3. **手机上报 kbps 偏小 1000 倍**（显示 2.5 kbps）：`bytesSent*8/dt/1000` 多除了一次 1000（字节×8 / 毫秒 = kbps），改为 `bytesSent*8/dt`，实测上报 2.2–3.3 Mbps，与 PC 端线速一致。
4. **录制 2 倍速**（30fps 码流录成 60fps、时长减半）：鸿蒙硬件编码器写出的 SPS 带 VUI timing，ffmpeg 优先信码流时序，输入端 `-framerate` 无效；改为输入选项 **`-r <fps>` 放在 `-i` 之前**（PC 端 `app/recorder.py`），154 帧从 1.67s 恢复为 5.13s@30fps。录制帧率取值同时改为：手机上报帧率与配置帧率相差 ≤3 时用配置值（消除 ±1 抖动导致的时长偏差）。

### 真机验证（nova CRS-AL00，后置/前置均测，实验版 2009015）

| 项目 | 结果 |
|---|---|
| 手机上报 | 29.9–31 fps，2.2–3.3 Mbps，codec=h264 |
| PC stream | 28–30 fps，2.2–2.8 Mbps（目标 2500，命中） |
| 虚拟摄像头直通 | `raw_frames` ≈ +30/s，`jpeg_frames` 冻结不变 |
| GL 耗时 | render 5.1–6.8 ms/帧，swap 2.0–2.8 ms，90 帧/3s 稳定；`updErr=0` |
| 编码输出 | 30fps（110.8s 共 3306 帧） |
| 旋转 180° | 快照与基准旋转 180° ncc=1.000，与基准 0.391/0.499 |
| 美颜三档 | 高频能量 关 1.58 > 默认(30/16) 1.32 > 强(90/60/20) 0.76；均值 131.1 → 132.3 → 135.8 |
| 前后摄切换 | 切前摄 6s 后 29.97fps/2.66Mbps，切回后 29.9fps，画面正常 |
| 录制（直存+麦克风） | h264 720×1280 **30/1 fps**，141 帧 / 4.70s + AAC 48k 立体声 4.69s（另两次 5.0s/5.8s 同样 30fps） |
| 画面方向 | 前摄自拍文字 "SNOWFLYING" 正向可读、人脸朝上；后摄房间构图正常 |

### 现状与遗留

- 实验分支 `exp/native-beauty`（`D://github//PhoneCam-exp-beauty`）已具备完整原生 H.264 管线；手机当前装的是实验版 2009015（应用名 PhoneCam Lab）。
- PC 端 `app/recorder.py` 的两处修改（`-r` 帧率覆盖、帧率取值策略）在 **main 工作区**，属通用修复（网页 H.264 直存同样受益），待 main 提交；`dist\PhoneCam.exe` 尚未重打包，合并后需重新构建并升级安装。
- 待决定：是否将 exp 分支合回 main 作为正式的原生模式（合并后原生模式从 8.6fps JPEG 升级为 30fps H.264 GL 管线；HAP 版本号、应用名需改回正式）。
