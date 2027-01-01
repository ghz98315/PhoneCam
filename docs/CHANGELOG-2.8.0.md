# PhoneCam v2.8.0 变更说明

发布时间：2027-01-01 ｜ 发布形式：GitHub Release v2.8.0（id 505589251）
提交链：`ed2bfa8`（鸿蒙原生采集）→ `cda4300`（原生麦克风音频）→ `2163ff2`（双手机）
资产：`PhoneCam.exe`（sha256 前缀 60cc5663…）、`PhoneCamSetup.exe`（sha256 前缀 12fea82c…）

本次 2.8.0 包含三大块：**① 鸿蒙原生采集（HAP 阶段二）**、**② 鸿蒙原生麦克风录音（阶段三音频）**、**③ 主/副机双手机**。

---

## 一、鸿蒙原生采集（HAP 阶段二）

### 新增
- `harmony/entry/src/main/ets/pages/NativePage.ets`（新增，729 行）：脱离 ArkWeb 的原生采集页面。
  - Camera Kit（`camera` 模块）→ NV21 → PixelMap → 按设置旋转（90/180）→ `ImagePacker.packToData` 编码 JPEG → WebSocket 二进制上传。
  - **串行收帧循环**（读帧 → 转换 → 立即释放 → tick）：规避固件级缺陷——ImageReceiver 依赖"不读帧自动丢弃"路径时固件不归还缓冲，约 2 秒后预览停摆（`RequestSurfaceBuffer failed: 40601000`）。
  - **编码单飞门**（encoding 标志）：同一 ImagePacker 并发 `packToData` 非线程安全，曾导致 libjpeg `ExtWStream::write` SIGSEGV（崩溃栈 5 次一致）。
  - 自动重连：断线后 2 秒间隔重试 5 次，重连不清采集管线。
- `Index.ets`：新增"原生模式"入口按钮；地址校验收紧（`normalizeAddr`：IPv4 四段每段 ≤255 + 端口范围校验）。
- `EntryAbility.ets`：支持 `aa start --ps server <addr>` 启动参数覆盖服务地址。
- `tools/wsdump.py`（新增，97 行）：协议级 WS 探针，含 PONG 应答（0x9→0xA），用于排查连接问题。

### 修复 / 已知系统问题（已在代码中规避，README 记录）
1. 缓冲饥饿：见上，串行收帧循环修复。
2. packToData 并发崩溃：见上，单飞门修复。
3. netstack webSocket 自带协议层心跳（30s PING，无 PONG 约 60s 断连）：PC 端 wsproto 本就回 PONG，探针与客户端补齐；App 加自动重连。

### 真机验证
- nova CRS-AL00（HarmonyOS 7.0 / API 26）：探针 208s+ @8fps 零断连零崩溃；端到端 720×1280 6.8fps、RTT 144ms；虚拟摄像头输出与录制均通过。

## 二、鸿蒙原生麦克风录音（阶段三音频）

### 新增 / 改动
- `NativePage.ets`：录制开启时启动 `AudioCapturer`（48kHz / 16bit / 单声道，`SOURCE_TYPE_MIC`），PCM 按 `PCA1 + 0x01 标志字节` 分片经同一 WebSocket 上传；录制关闭即停止采集。`module.json5` 增加 MICROPHONE 权限。
- `app/recorder.py`：`feed_audio` 按首字节分流——
  - `0x01`（原生 PCM）：惰性建 `.audio.wav` 临时文件（写 44 字节头），stop 时回填 RIFF 尺寸；
  - `0x1A`（浏览器 WebM 分片）：路径不变。
  - ffmpeg 第二遍按内容嗅探合成音轨，逻辑不变。

### 真机验证
- 8.8 秒录制成片含 AAC 48kHz 立体声 126kbps 音轨（ffprobe 确认）。

## 三、主/副机双手机

### 改动
- `app/hub.py`：同时最多 2 个手机会话（`self.phone` 主 + `self._others` 副机，副机上限 1）。
  - 新连接成为主机，原主机自动降为副机；满员时替换最旧副机（replaced）；主机断开后副机自动升为主机。
  - 画面/音频只接收**主会话**；H.264 ingest 的会话绑定在切换时自动重建。
- `web/console.html`：手机信息卡显示副机信息 + 一键切换按钮（`switch_phone` action，录制中拒绝切换）。
- `/api/status` 新增 `second_phone` 字段。

### 测试
- 假手机实测：双会话、切换、副机升主全过。
- `tests/smoke_test.py` 8.x 段按新语义重写 → **100 通过 / 0 失败**。
- `tests/browser_e2e.mjs` 新增 `PHONECAM_PYTHON` 环境变量（原 spawn("python") 落到无 pyvirtualcam 的解释器导致 3 项 vcam 假失败）→ **65 通过 / 0 失败**。

---

## 变更文件清单

| 提交 | 文件 | 变更 |
|---|---|---|
| ed2bfa8 | harmony/…/NativePage.ets | 新增 729 行（原生采集） |
| ed2bfa8 | harmony/…/Index.ets、EntryAbility.ets、main_pages.json | 入口/校验/启动参数 |
| ed2bfa8 | tools/wsdump.py | 新增 97 行（WS 探针） |
| ed2bfa8 | app/__init__.py、tools/setup_app.py、README、harmony/README | 版本 2.8.0 / 文档 |
| cda4300 | app/recorder.py | +78 行（PCM→WAV 合流） |
| cda4300 | harmony/…/NativePage.ets | +97 行（AudioCapturer） |
| 2163ff2 | app/hub.py | 双会话主/副机（+104 行改动） |
| 2163ff2 | web/console.html | 副机显示 + 切换按钮 |
| 2163ff2 | tests/smoke_test.py、tests/browser_e2e.mjs | 测试语义更新 |

## 升级说明
- 本机已静默升级至 `D:\Program Files (x86)\PhoneCam`（注册表确认 2.8.0），`data\` 设置保留。
- 手机端：HarmonyOS 用户建议改用 HAP 原生模式（画面更稳、支持原生麦克风录音）；PWA 模式仍可用。
- 遗留事项：测试期间曾在真实"下载"文件夹误录 `rec_20270101_001433.mp4`（1.1MB，可删）；手机屏幕超时曾被改为 10 分钟（可按需还原）。

---

## 2.8.0 后续修订（2027-01-01，commit cd2c7ea / 92d5cae / 2bd3a45）

发版后真机使用中发现并修复的问题，已同步进桌面安装包、手机 HAP 与 Release v2.8.0 资产：

1. **原生模式后置优先**：原逻辑仅选第一个内置相机，nova 上会开到前摄；改为 `CAMERA_POSITION_BACK` 优先。
2. **原生模式前后摄翻转**：页面新增「翻转到前置/后置摄像头」按钮；切换时只重建相机管线、保活 WebSocket，引入 `loopGen` 代数守卫避免新旧收帧循环并发。
3. **三端翻转入口**：手机网页设置面板的「镜头」行改为可点击切换（并中文化显示「前置/后置」，默认改后置）；电脑控制台「画面设置」新增「翻转摄像头」按钮，通过 `switch_camera` action 下发。
4. **版本与署名**：手机 HAP 主页显示「HAP v2.8.0 · 开发 Engine Dad」，PC 控制台页脚显示「PhoneCam PC v2.8.0 · 开发 Engine Dad」；`app.json5` versionName 2.8.0 / versionCode 2008002 / vendor Engine Dad。
5. **文档**：新增本变更说明与 `docs/MANUAL-TEST-PLAN-2.8.0.md` 人工实操测试方案。

最终资产 SHA256：`PhoneCam.exe` b465f2de…、`PhoneCamSetup.exe` 36df25f9…。

### 2.8.0 后续修订（2027-01-01，commit 8b8ec36）

- **原生模式手机端缩略预览窗**：复用推流前已编码的 JPEG 帧解码为 `desiredSize 180×320` 的 `PixelMap`（350ms 节流、单飞异步、旧帧及时 release），不新增相机 PreviewOutput，规避缓冲饥饿；停止/切换相机时清空预览。真机验证：后置/前置画面均正确显示、切换无残影、推流帧率 7–9fps 与改动前持平。HAP `versionCode` 2008003。
