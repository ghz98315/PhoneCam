# PhoneCam —— 把手机变成电脑摄像头（iVCam 功能复刻）

> **GitHub**：[ghz98315/PhoneCam](https://github.com/ghz98315/PhoneCam) · **下载**：安装包 `PhoneCamSetup.exe` 与绿色版 `PhoneCam.exe` 见 [Releases](https://github.com/ghz98315/PhoneCam/releases)（构建产物不提交到仓库，`dist/` 已写入 `.gitignore`） · **许可**：MIT

一套「手机当电脑摄像头」的完整软件：手机浏览器采集摄像头画面 → **手机端 WebGL 实时人像美颜** → 局域网 WebSocket 推流 → 电脑端输出到系统虚拟摄像头（OBS Virtual Camera，支持**横屏 1280×720 / 竖屏 720×1280 / 竖屏超清 1080×1920**），会议/直播软件（腾讯会议、视频号直播伴侣、抖音直播伴侣、OBS 等）里直接选它即可。**手机端免装 App**，画面不经过任何云端服务器。电脑端提供安装包 `dist\PhoneCamSetup.exe`（装完即得桌面应用窗口与开始菜单入口），也可直接双击绿色版 `dist\PhoneCam.exe` 或运行 `python run.py`。

> 当前版本 **2.8.0**（2027-01-01）：**鸿蒙原生采集（HAP 阶段二 + 阶段三音频）**。鸿蒙 App 新增「原生模式」：不经浏览器，直接用 Camera Kit 采集 → NV21 转码 JPEG → WebSocket 推流（`harmony/`，HarmonyOS 7.0 / nova CRS-AL00 真机端到端验证：接入 6.8fps、RTT 144ms、虚拟摄像头与录制全链路可用）。**录制含手机麦克风声音**：原生端 AudioCapturer 采集 PCM（48kHz/16bit/单声道），以 `PCA1`+`0x01` 分片上传（与浏览器 WebM 分片首字节 0x1A 永不冲突），电脑端首次收到时写 WAV 头、停止录制时回填 RIFF 尺寸，第二遍 ffmpeg 合流转 AAC——真机 8.8s 录制成片含 AAC 48kHz 音轨。调试中定位并修复三个系统级问题：① ImageReceiver 依赖「不读帧自动丢弃」路径会让固件不归还缓冲，约 2 秒后预览停摆（CameraDaemon `RequestSurfaceBuffer failed: 40601000`）——改为**串行收帧循环**（读→转换→立即释放→下一帧）；② 同一 ImagePacker 并发调用 `packToData` 不线程安全，JPEG 编码内部 SIGSEGV（5 次崩溃栈完全一致，`ExtWStream::write`）——编码加**单飞门**（上一帧未完成则丢帧）；③ 鸿蒙 netstack WebSocket 自带协议层心跳（30s PING，无 PONG 约 60s 断连）——PC 端本就回协议 PONG 无需改动，App 加**自动重连**（每 2s 重试、连续 5 次失败才报错，重连不清采集管线，实测断连 2s 无缝恢复）。另有：**主/副机双手机**（最多 2 台同时在线，新接入自动成为主画面，主断开副机自动升主，控制台一键切换 `switch_phone`，录制中禁切）、地址输入校验收紧（IPv4 段/端口范围）、`record.on` 布尔兼容。原生模式现阶段走 JPEG 链路（720×1280 约 8fps，够会议/低帧场景；H.264 硬编见 Roadmap）。
>
> 2.7.2（2026-12-31）：**真机复测 + 直存兜底精修**。2.7.1 兜底切 JPEG 转码时按 `measured_fps()` 打 PTS，编码器刚停摆时该值偏低（真机 5 s 录制被记成 3.44 s）；2.7.2 改为优先用手机上报 `phone_fps`，兜底巡检窗口 1.5 s → 2 s。真机复测（nova `CRS-AL00` / HarmonyOS 7.0，1080×1920 输出，10.3 s 窗口）：`codec=h264`、手机 28 fps / 2283 kbps、stream 28.9 fps / 2263 kbps、虚拟摄像头 `raw_frames` **32.2 fps**（2.6.0 修复前 17.3 fps，1.86×）、`jpeg_frames` 0 增量；CPU 增量 PhoneCam 主进程 +7.06 s（69% 单核，修复前 106%）、ffmpeg 解码 +6.34 s（62%）、ffmpeg 直通 +3.02 s（29%），合计 160% 单核（修复前约 185%）。真机录制（5 s，含手机麦克风）：`mode=h264` 起录后遇手机编码器回退，兜底自动切 JPEG 转码，成片 3.24 MB / 3.44 s / 31 帧 / H.264 720×1280 + AAC 声音、无警告；H.264 直存在自动化回归中持续通过（8.5b 1.83 s）。新增 `tools/measure_live.py` 可一键复测。
>
> **2.7.1**（2026-12-31）：**H.264 直存录制稳定性修复**。浏览器端到端测试发现 2.7.0 仅在开始时检查解码器进程存活：若手机 WebCodecs 编码器当时已停摆或退回 JPEG（实测 `sess.codec=jpeg`、`ing.last_feed` 已过去 5.62 s），直存模式收不到任何分片、产出 0 字节空文件；同时手机收到「开始录制」时未强制关键帧，低帧率下可能等完整 GOP 才开写。2.7.1 三处修复：① 直存条件收紧为「解码器活着 + 手机当前 `codec=h264` + 1 秒内有真实 H.264 分片到达」；② 直存开始 1.5 s 内仍写入 0 分片而 JPEG 帧持续到达时，自动切换为 JPEG 转码（`Recorder._switch_to_mjpeg`），兜住空文件；③ 手机收到 `record on=true` 立即置 `S.encKey=true` 请求关键帧，不再等周期性 GOP。回归：`smoke_test.py` **98/0**、`browser_e2e.mjs` **65/0**（修复前 60/5，5 项全因该空文件缺陷）。
>
> **2.7.0**（2026-12-31）：**录制 H.264 直存不转码 + 直通在线不回落 JPEG + 断线重连同步修复**。① 手机走 H.264 推流时，录制直接用 `-c:v copy` 把手机码流原样封装进 MP4（不再每帧解成 JPEG 再 libx264 转码）：基准 `tools/bench_record.py`（720×1280@30）录制增量 CPU 从 12.44 ms/帧 降到 0.11 ms/帧（约 118×）、成片 9.12 MB → 2.58 MB（−72%）；JPEG 链路自动沿用原转码路径。② 虚拟摄像头直通在线时（1 秒内有直通帧）JPEG 帧一律跳过：此前每来一帧 JPEG 就多做一次 PIL 解码+放大（1080×1920 约 40 ms），把直通读帧线程饿住、CPU 反而翻倍；修复后 `jpeg_frames` 静止、`raw_frames` 跟住手机帧率（`tests/vcam_unit.py` 四段无驱动单测全过）。③ 手机断线重连后 H.264 解码永久停摆：根因是重连首片为 P 帧残帧，`-probesize 32` 的 ffmpeg 解复用卡死（`non-existing PPS 0 referenced`）；PC 端加关键帧同步门控（首个关键帧前丢弃残帧）+ 手机 `ws.onopen` 强制下一帧关键帧（真机实测重连 330 分片 0 帧 → 恢复 22–32 fps）。详见 2.12。
>
> 2.6.0（2026-12-31）：**H.264 直通虚拟摄像头（性能）**。2.4.0 的 H.264 接入后，电脑端每帧要走「ffmpeg 解 H.264 → 编 MJPEG → vcam 用 PIL 解 JPEG 再放大到 1080×1920 → 写虚拟摄像头」，其中 PIL 解 JPEG + 放大在竖屏超清下单帧就要 ~43ms，30fps 时吃满大半个核。2.6.0 给虚拟摄像头加了一条直通管线：第二条 ffmpeg 把 H.264 直接解成「输出尺寸 + 补边 + 镜像」的 RGB24，vcam 只做 `np.frombuffer` 零拷贝发送；原 MJPEG 管线保留给录制/控制台预览/`/live`/快照，行为不变。基准（`tools/bench_pipeline.py`，720×1280@30 样本）：**1080×1920 输出 19.6→75.2 fps 吞吐、Python CPU 49.7→9.7 ms/帧；720×1280 输出 71.1→177.6 fps、12.8→2.8 ms/帧**。同时修手机页：切前后台后 WebCodecs 编码器被系统回收会永久退回 JPEG，现在 `visibilitychange` 回前台与 `pump()` 每轮会 `syncCodec()` 重建硬编器。详见 2.11。
>
> 2.5.1（2026-12-31）：**修复虚拟摄像头被占用后无法自动恢复** —— 占用的确是 OBS 的「虚拟摄像机」独占驱动；但 2.5.0 存在缺陷：vcam 工作线程在 `enabled=False 且 available=False` 时会卡在内层等待循环，外层「每 3 秒重探」永远执行不到，所以即使 OBS 停止虚拟摄像机，控制台仍一直显示「被占用」、开关也一直灰着。现在占用解除后 3 秒内自动恢复可用，开关恢复可点（实测 2.94 s）。同时：① 占用提示改成两步直白说明（① 去 OBS 底部「控件」点「停止虚拟摄像机」，OBS 不用关 / ② 只想在 OBS 里用画面就加「浏览器源」填 `http://127.0.0.1:8765/live`）；② 控制台虚拟摄像头卡片在驱动不可用时显示**「重新检测」**按钮（`POST /api/control {"action":"vcam_reprobe"}`），点一下立即重探、不用等 3 秒；③ 打开虚拟摄像头开关立即生效（不再等重试周期）。
>
> 2.5.0（2026-12-31）：
> ① **H.264 硬编推流（解决 12 fps / 11 Mbps）**：手机端检测到支持 WebCodecs `VideoEncoder` 且电脑端有 ffmpeg 时，自动改用**硬件 H.264 编码**（720×1280@30 目标码率 2~3 Mbps，替代每帧 100+KB 的 JPEG）；分片以 `PCV1` 魔数走原 WebSocket，电脑端用 ffmpeg 解码并转 JPEG 后接入原有虚拟摄像头/录制/预览/快照管线（下游零改动）。不支持的浏览器或解码失败自动退回 JPEG 链路；控制台「码率」改按手机上传字节统计（不再把 PC 端中间 JPEG 当码率）。
> ② **手机端做成「桌面图标应用」**：`/phone` 增加 PWA 清单 `manifest.webmanifest` 与图标（`icon-192/512/maskable`、`favicon.ico`），手机浏览器「添加到桌面」后像 App 一样打开、自动连回上次的电脑；手机端状态胶囊显示「推流中 · N fps · H.264 硬编」。
> ③ **单实例防重复启动**：`/api/status` 带应用标识；同一端口已有 PhoneCam 在运行时，再次双击 exe 只提示并复用已有窗口，不再起第二个服务抢端口/虚拟摄像头（Windows 的 SO_REUSEADDR 允许重复绑定）。
> ④ **新品牌图标**：亮绿渐变圆角底 + 白色极简相机剪影（镜头为绿环+白点），同时输出 `tools/icon.ico` 供 `PhoneCam.exe` / `PhoneCamSetup.exe` / 快捷方式使用。
> ⑤ 安装器版本号构建时自动与 `app/__init__.py` 同步（此前固定显示 2.0.0）。
>
> 2.3.1 修复：桌面窗口刚打开就退出导致 localhost 拒绝访问 —— Edge 的启动器进程不一定是窗口进程（compat-layer relaunch 会让最初那个 `msedge.exe` 立刻退出），现按独立用户目录 `app-window` 是否仍有存活的 msedge/chrome 进程确认窗口关闭。
>
> 2.3.0 内容：在 2.2（录制声音、2.1 的旋转 180°/手机面板可收起/录制目录）之上新增 —— ① **在 OBS 里直接用手机画面**：新增纯画面页 `http://localhost:8765/live`（OBS「浏览器源」直接加载，**不占用虚拟摄像头驱动**，可与 OBS 自带虚拟摄像机同时用；支持 `?mirror=1`、`?bg=green`、`?bg=transparent`、`?fit=cover`）；② **虚拟摄像头占用诊断与自动恢复**：被 OBS 占用时明确提示「OBS Virtual Camera 正被占用（OBS 已开启虚拟摄像机）」并给出处理办法，不再误报「未安装驱动」；OBS 停止虚拟摄像机后每 3 秒自动重探并接管，无需重启 PhoneCam；③ 控制台虚拟摄像头卡片新增「在 OBS 里使用」两种方式说明。

---

## 1. 与 iVCam 的功能对照

| 能力 | iVCam | PhoneCam |
|---|---|---|
| 手机 → 电脑实时画面 | 原生 App | 手机浏览器打开页面（Chrome/Safari/Edge/微信内置浏览器） |
| 系统虚拟摄像头（Zoom/腾讯会议/钉钉/OBS 可选） | 自带驱动 | `pyvirtualcam` → 本机 **OBS Virtual Camera** 设备 |
| 电脑端实时预览 | 有 | 控制台实时预览（MJPEG），含分辨率/帧率/码率/延迟叠加 |
| 分辨率切换 | 有 | 流畅 640 / 标清 854 / 高清 1280 / 全高清 1920（最宽边上限） |
| 帧率切换 | 有 | 15 / 24 / 30 fps |
| 画质调节 | 有 | JPEG 质量 0.50–0.95 |
| 水平镜像（自拍视角） | 有 | 有（虚拟摄像头、快照、预览、手机预览同步） |
| 前后摄像头切换 | 有 | 有（多摄设备逐镜头循环） |
| 拍照 | 有 | 有（保存 JPEG 到 `data/captures/`） |
| 录制视频 | 有 | 有（ffmpeg 编码 H.264 MP4，**默认保存到系统「下载」文件夹**，控制台可改保存目录） |
| 录制声音 | 有 | 有（**手机麦克风**经 MediaRecorder/Opus 上传，停止时合入 MP4 为 AAC 音轨；手机端可开关麦克风） |
| 接入 OBS | 通过虚拟摄像头 | 两种：**浏览器源 `http://localhost:8765/live`**（不占驱动，推荐，可与 OBS 虚拟摄像机同用）或「视频采集设备 → OBS Virtual Camera」 |
| 画面旋转 | 有 | 有（0° / 180°，手机倒置安装时用） |
| 多手机接入 | 一台手机 | **主/副机双会话**（2.8.0）：最多 2 台同时在线，新接入自动成为主画面；控制台「手机信息」可一键切换主画面；画面/录制/音频只取主会话 |
| 连接方式 | Wi-Fi / USB | **局域网 Wi-Fi**（HTTPS 直连）；USB 未实现 |
| 手机端形态 | 原生 App | 网页（PWA，屏幕常亮，无需安装；可「添加到桌面」像 App 一样全屏打开） |
| 人像美颜 | 基础美颜 | **手机端 WebGL 着色器实时处理**：磨皮 / 美白 / 红润 / 清晰 / 锐化 + 亮度 / 对比度 / 饱和度 / 色温 + 8 种滤镜 + 5 个预设；参考直播伴侣参数口径，手机与控制台双向同步 |
| 竖屏输出（视频号/抖音直播） | 需手动配置 | 控制台一键切换虚拟摄像头为 **720×1280 / 1080×1920 竖屏**，画面铺满不留黑边 |
| 电脑端交付形态 | 安装包 | **`PhoneCamSetup.exe`** 安装包（约 40 MB，向导安装/卸载）或绿色版 **`PhoneCam.exe`**（约 30 MB，PyInstaller 单文件，数据在 exe 同级 `data\`）；桌面应用窗口，不占浏览器标签页 |

**与 iVCam 的核心差异**：PhoneCam 用「手机浏览器 + 自签 HTTPS」替代原生 App，因此省掉了装机与配对的步骤，代价是手机端首次打开需要点一次证书警告与摄像头/麦克风授权，且暂不支持 USB 直连；虚拟摄像头本身只输出画面（会议软件拾音仍用电脑麦克风），手机声音随录制写入 MP4（见 2.7）。**美颜目前不包含瘦脸/大眼/鼻翼等几何整形**（需要人脸关键点模型），详见第 10 节。**画面风格**：iVCam 观感柔和均匀，主要来自相机连续自动对焦/曝光/白平衡、高分辨率下采样、降噪与轻美颜；2.0 已按这个思路补齐（见 2.6 与第 5 节），但不同手机镜头/光线差异大，可在手机面板微调。

---

## 2. 快速开始

### 2.1 一键启动（Windows）

**方式 A（推荐给最终使用者）：双击 `dist\PhoneCamSetup.exe` 安装** —— 安装向导可选安装目录、桌面快捷方式、开机后台启动；装完从桌面/开始菜单的 **PhoneCam** 启动（桌面应用窗口）。无需管理员权限，默认装到 `%LOCALAPPDATA%\Programs\PhoneCam`；卸载在「设置 → 应用」里找 PhoneCam，或运行开始菜单「卸载 PhoneCam」。
静默安装/卸载（批量部署用）：`PhoneCamSetup.exe --silent [--dir D://Apps//PhoneCam] [--desktop] [--autostart] [--no-launch]`；`"<安装目录>\uninstall.exe" --uninstall --silent`。
> **覆盖升级已有安装**：`PhoneCamSetup.exe --silent --no-launch --desktop --dir "<原安装目录>"` —— 只覆盖 `PhoneCam.exe` 与 `uninstall.exe`，安装目录下的 `data\`（设置、证书、快照、录制）**原样保留**。注意静默模式不带 `--desktop` 会**删除**已有的桌面快捷方式（这是「不留桌面图标」的默认行为），原安装有桌面快捷方式时请带 `--desktop`；`--autostart` 同理（不带则会清掉 `HKCU\...\Run\PhoneCam`）。

**方式 B（绿色版 / 免安装）：双击 `dist\PhoneCam.exe`** —— 单文件 exe，自带 Python 运行时与全部依赖，不需要装 Python。数据目录为 exe 同级的 `data\`；录制需要 `ffmpeg.exe` 放在 exe 同目录或在 PATH 中（本机 PATH 已有）。
启动后默认弹出**桌面应用窗口**（无标签页、无地址栏；基于系统自带 Edge/Chrome 的应用模式）；加 `--no-window` 改为默认浏览器打开，加 `--no-browser` 只跑后台服务（测试/服务化用）。

**方式 C（源码运行）**：双击 `start.bat`（首次会自动 `pip install` 缺失的依赖），或在终端执行：

```bat
cd PhoneCam
python run.py
```

> 若启动日志出现「缺少依赖 / 未能生成 HTTPS 证书」，说明当前 `python` 缺包：执行 `python -m pip install -r requirements.txt` 后重试。
> 手机打不开页面或一直转圈：右键 `allow_firewall.bat` →「以管理员身份运行」，放行 TCP 8765。

启动后终端会打印：

```
  电脑控制台 : http://localhost:8765/（桌面窗口）
  手机访问   : https://192.168.3.2:8765/phone
  虚拟摄像头 : 已就绪 → OBS Virtual Camera（输出 1280×720，竖屏直播可在控制台切到 720×1280 / 1080×1920）
  人像美颜   : 已开启 · 预设 natural（手机端与控制台均可调）
```

桌面应用窗口会自动打开控制台；关闭该窗口即退出 PhoneCam。本机窗口走明文 HTTP（同端口，不再弹证书警告），手机仍走 HTTPS。若机器上没有 Edge/Chrome，会自动回退到系统默认浏览器。

### 2.2 手机接入（三步）

1. 手机连接与电脑**同一个 Wi-Fi**；
2. 手机浏览器（Safari / Chrome / 微信扫一扫均可）扫描控制台二维码，或手动输入 `https://<电脑局域网IP>:8765/phone`；
3. 首次出现「连接不是私密连接 / 此连接非私人连接」→ 点「高级」→「继续前往」→ 页面会请求摄像头权限，点允许 → 自动开始推流。

> 手机页也会自动进入推流状态；底部「暂停推流 / 继续推流」可随时开关。

### 2.3 在会议软件里使用

控制台右上角「虚拟摄像头」开关默认开启。打开 Zoom / 腾讯会议 / 钉钉 / 视频号直播伴侣 / 抖音直播伴侣 / 浏览器网页会议，在摄像头列表中选择 **OBS Virtual Camera** 即可看到手机画面（默认 1280×720@30，手机竖屏画面会等比缩放、两侧补黑边）。

> **在 OBS 里用手机画面不要选「OBS Virtual Camera」来源**：OBS 既占着这个驱动又要读它，会互相冲突。OBS 请走 2.8 的「浏览器源 `http://localhost:8765/live`」（推荐）；`OBS Virtual Camera` 是留给会议/直播伴侣这类外部软件的。

**竖屏直播（视频号 / 抖音）**：在控制台「虚拟摄像头」卡片把「输出画面」切到 **竖屏 720×1280**（或竖屏超清 1080×1920）；手机端分辨率上限建议选「高清 1280」（手机竖屏 1080×1920 → 实际发送 720×1280，铺满不留黑边）。

### 2.4 不装虚拟摄像头驱动也能用

- 控制台预览与「录制 / 拍照」不依赖虚拟摄像头驱动；
- `GET /stream.mjpeg` 是标准 MJPEG 流，可填进 VLC 等任何支持 MJPEG 的软件；`GET /live` 是纯画面页（见 2.8）；
- `--no-vcam` 可完全关闭虚拟摄像头输出。

### 2.5 没有手机时演示 / 测试

```bat
python tools\fake_phone.py --url wss://127.0.0.1:8765 --fps 20 --width 1280 --height 720
```

会以与手机页完全相同的协议推一路带时间戳与移动色条的测试画面。

### 2.6 人像美颜（手机端实时）

- 手机页右上角点 **「美颜」** 打开面板（美肤 / 调色 / 滤镜 三个页签），改动**立刻**作用于手机预览、电脑预览、虚拟摄像头、录制与拍照（处理发生在手机采集端，推给电脑的就是美化后的画面）。
- 电脑控制台「人像美颜」卡片与手机面板是**同一份参数**（服务端为唯一真相源）：在电脑上调磨皮/预设，手机端立即跟随；在手机上调，控制台同步显示。
- **美肤**：磨皮（保边低通）、**匀肤**（大半径保边低频拉平，消除肤色斑驳）、**柔光**（高光扩散、降低反差，画面更柔）、美白、红润、**降噪**（帧间时域融合，静止区压噪点/防闪烁，运动区自动减弱不拖影）、清晰、锐化（均 0–100）
  **调色**：亮度 / 对比度 / 饱和度 / 色温（−50 ~ +50）
  **滤镜**：原生 / 冷白皮 / 粉瓷 / 柔和 / 暖阳 / 奶油 / 胶片 / 清透（强度 0–100）
  **预设**：自然 / 白皙 / 好气色 / 奶油肌 / 通透（服务端展开为具体参数，手动改任一滑块后变为「自定义」）
- **2.0 默认风格（对标 iVCam 柔和均匀）**：预设「自然」= 磨皮 30 / 匀肤 30 / 柔光 24 / 美白 16 / 红润 12 / 降噪 45 / 清晰 0 / 锐化 0。1.x 时代默认的清晰 15 + 锐化 10 会把噪点和皮肤纹理反差放大，是画面「发硬、花」的主因，2.0 已从所有默认预设中移除（「通透」预设保留少量清晰 20 / 锐化 10 供需要更锐利的人选用）。
- 微调建议：想更柔——柔光 30–40、降噪 50–60；想更干净——匀肤 35–45；想要清晰利落——清晰 15–25、锐化 8–12，但别同时把磨皮拉很高；美白不超过 45，否则易「假白」。降噪是帧间融合，暗光下收益最大，快速挥手时着色器会自动减弱融合权重避免残影。
- 旧版（1.x）保存在 `data/settings.json` 里的美颜参数读取时会被识别为旧格式并丢弃（其余设置保留），自动回到 2.0 默认。
- **旋转 180°**：手机倒置安装（例如夹在支架上倒挂）时，在手机底部面板开「旋转 180°」，或在控制台「画面设置 → 画面旋转」选 180°；旋转在手机端着色器里完成，预览、虚拟摄像头、录制、拍照、快照全部一致。只支持 0°/180°（90°/270° 会改变画面宽高比，本版未做）。
- 所有设置写入 `data/settings.json`，重启后自动恢复。

### 2.7 录制声音（手机麦克风）

- **开箱即用**：手机页首次打开时会在摄像头授权后再申请一次**麦克风权限**（HTTPS 页面的标准流程，点「允许」即可）；底部有「**麦克风录音**」开关（默认开，状态记在浏览器本地）。录屏/录制时会自动启用，平时不采集、不上传。
- **工作方式**：点击控制台「开始录制」后，服务端通过 WebSocket 下发 `{"type":"record","on":true}` → 手机端用 `MediaRecorder` 采麦克风（Opus/WebM，约 64 kbps，每 250ms 出一片）→ 以 `PCA1` 前缀的二进制帧经同一条 WS 发到电脑 → 电脑端先写入临时文件；点击「停止录制」后，ffmpeg 用第二遍 **`-c:v copy -c:a aac`** 把音轨无损合进原 MP4（视频流不二次编码），并清理临时文件。
- **视频不转码直存（2.7.0）**：手机走 H.264 时，录制从首个关键帧起把手机上传的 Annex-B 码流直接 `-c:v copy` 封装成 MP4（关键帧自带 SPS/PPS），不再解 JPEG 再编码——录制增量 CPU 约 0.1 ms/帧，成片体积约为转码版的 1/3.5；JPEG 链路仍走原 `libx264 -preset ultrafast -crf 20` 转码。控制台录制中显示「视频：H.264 直存（不转码）」或「JPEG 转码」。
- **状态提示**：录制中控制台「录制」卡片显示 `声音：手机麦克风已接入` 或 `声音：等待手机麦克风（需在手机端允许麦克风）`；结束后显示 `上次录制（含声音）` 或 `（无声）`，并弹出提示（例如「录制已保存（含声音）」）。手机端开关右侧显示 `已开启 / 录制中·送声音 / 未授权 / 已关闭`。
- **没有声音时怎么排查**：① 看手机页底部「麦克风录音」是否已开启、右侧是否显示「未授权」——未授权时点一下开关重新触发授权；② 手机与电脑的 Wi-Fi 是否正常（推流画面在动即可）；③ 录完看控制台「上次录制」是否标注 `（含声音）`；④ 用手机自带录音确认麦克风本身正常；⑤ 浏览器若禁止了麦克风（地址栏站点设置），恢复后刷新页面。
- **限制**：音频在录制开始时才起录，手机端首次出声会比画面晚约 0.2–0.5 秒；手机锁屏或把浏览器切到后台可能导致音频中断；声音只进录制文件，**虚拟摄像头本身不输出音轨**（会议/直播软件里声音请选电脑麦克风）。

### 2.8 在 OBS 里使用手机画面

**方式 A（推荐）：浏览器源加载 `/live` 纯画面页**

1. OBS → 来源 → `+` → **浏览器源**；
2. URL 填 `http://localhost:8765/live`（本机明文 HTTP，不需要证书）；
3. 宽高按手机画面设：竖屏 `1080×1920` 或 `720×1280`，横屏 `1280×720`（页面用 `object-fit: contain` 等比铺满、不足处黑边；URL 加 `?fit=cover` 改为裁切铺满）；帧率 30；
4. 可选参数：`?mirror=1` 水平镜像（自拍视角）；`?bg=green` 绿色底（#00B140，抠像用）；`?bg=transparent` 透明底；`?hint=1` 无画面时显示「等待手机画面…」。

优点：**不占用 OBS Virtual Camera 驱动**，OBS 自己的「虚拟摄像机」照常可以把合成后的画面输出给直播伴侣；PhoneCam 的「虚拟摄像头」开关可以关掉（控制台右上角），避免抢驱动。断开/服务重启时页面会自动重连（最多约 5 秒）。

**方式 B：视频采集设备选 OBS Virtual Camera（要求 OBS 不占用该驱动）**

1. 先在 OBS 底部「控件」里点 **停止虚拟摄像机**（如果正开着），释放 `OBS Virtual Camera` 驱动；
2. PhoneCam 保持运行：控制台虚拟摄像头卡片会从「正被占用」变成「已输出到系统摄像头 OBS Virtual Camera …」（自动重探，最多 3 秒，无需重启）；
3. OBS → 来源 → `+` → **视频采集设备** → 设备选 `OBS Virtual Camera`，分辨率选 `1920×1080`（或与 PhoneCam 输出一致），帧率 30、格式 `NV12` 或 `MJPEG`；
4. 此方式下 OBS 不能再开自己的「虚拟摄像机」（驱动被 PhoneCam 占用）；若 OBS 要对外输出虚拟摄像头给直播伴侣，请用方式 A。

**常见报错**：`OBS Virtual Camera 正被占用（通常是 OBS Studio 已开启「虚拟摄像机」）…` —— 就是 OBS 自己的虚拟摄像机还开着；按上面方式 B 第 1 步停止，或直接改用方式 A。

**⚠ OBS「启动虚拟摄像头」报「启动输出失败」**：这是 OBS 与 PhoneCam 在抢 `OBS Virtual Camera` 驱动。PhoneCam 2.5.1 起会每 3 秒自动重新打开空闲的驱动（即「停止再开后能自动恢复」），所以你在 OBS 里点「停止虚拟摄像机」后，设备约 3 秒内就被 PhoneCam 拿回去了；此时再点 OBS 的「启动虚拟摄像头」，OBS 打不开驱动，报 `启动输出失败 / starting virtual-output failed`（OBS 日志里可见，弹窗里提 NVENC/AMD 是无关的通用提示）。两者**不能同时**以输出端打开同一个虚拟摄像头驱动。处理：① 只想在 OBS 里用手机画面 → 用方式 A（`/live` 浏览器源），OBS 里不要再点「启动虚拟摄像机」；② 要用 OBS 自己的虚拟摄像机对外输出 → 先在 PhoneCam 控制台把「虚拟摄像头」开关**关掉**释放驱动，再启 OBS 虚拟摄像机；③ 或启动 PhoneCam 时加 `--no-vcam` 彻底让出驱动。

### 2.9 H.264 硬件编码推流（2.4.0，解决高码率 / 低帧率）

**为什么**：原链路每帧在手机端压成 JPEG（720×1280 约 100–120 KB/帧），30fps 就是 25–30 Mbps，Wi-Fi 传不动且手机 JPEG 编码占满主线程，实际只有 12 fps 左右却显示 11 Mbps。2.4.0 让手机改用系统自带的 **H.264 硬件编码器**（WebCodecs `VideoEncoder`），码率降到 **2–3 Mbps**，帧率随之抬到 25–30 fps。

- **自动切换，无需设置**：手机页加载时探测 `VideoEncoder.isConfigSupported()`；控制台握手时 `/api/status` 的 `h264_ready`（电脑端能找到 ffmpeg）为真，且编码器可用 → 自动走 H.264；否则仍走原 JPEG 链路。推流中状态胶囊会显示 `推流中 · 30 fps · H.264 硬编`。
- **手机端**：WebGL 美颜画布 → `new VideoFrame(canvas)` → 硬件 H.264 编码（候选 `avc1.640028 / 4D0028 / 42E028 / 42E01F`，约 2.5 Mbps、每 60 帧强制关键帧）；编码输出 AVCC 转 Annex-B，关键帧前附带 `avcC` 解出的 SPS/PPS；每片前加 `PCV1` 魔数 + 1 字节标志（bit0=关键帧）经原 WebSocket 发出（`bufferedAmount ≥ 1 MB` 时停发、编码队列 > 2 时跳帧）。首帧编码失败或运行中出错会置 `encBroken` 并**自动退回 JPEG**，断流不会发生。
- **电脑端**：`app/h264in.py` 起一个 ffmpeg 进程（`-flags low_delay -probesize 32 -analyzeduration 0 -f h264 -i pipe:0 -f image2pipe -vcodec mjpeg -q:v 4`）把 Annex-B 解码成 JPEG，按 `FFD8…FFD9` 切帧后照常 `hub.publish()`。**虚拟摄像头、录制、拍照、快照、MJPEG、`/live` 全部零改动**。ffmpeg stderr 由独立线程持续排空（否则写满管道会卡死解码）。
- **⚠ 不要去加 `-fflags nobuffer`**：Chrome 的 H.264 码流是多 slice 结构，实测加 `nobuffer` 后 120 帧只能解出 1–2 帧，解码器直接停摆；`-flags low_delay` 已足够低延迟。
- **码率显示更正**：`stream.kbps` 改为按**手机实际上传的字节**统计（JPEG 整帧长度或 `PCV1` 分片长度，1 秒滑动窗口），不再把电脑端解码中间产物的大小当码率。`stream.codec` / `phone.codec` 为 `jpeg` 或 `h264`。
- **要求**：手机浏览器支持 WebCodecs `VideoEncoder`（Android Chrome 94+ / Edge / 新版 Safari 16.4+，微信内置浏览器通常不支持则自动走 JPEG）；电脑端 PATH 或 exe 同目录有 ffmpeg（录制本来就需要，故一般已满足）。**HarmonyOS NEXT 自带浏览器对 WebCodecs 的支持因版本而异**：不支持时自动回退 JPEG，不影响使用。
- 调试：环境变量 `PHONECAM_H264_DEBUG=1` 时 `app/h264in.py` 每 30 片打一次解码器日志（收片数/字节/输出帧数）。

### 2.10 手机端「添加到桌面」与单实例

**手机端 PWA（2.4.0）**：`/phone` 带 `manifest.webmanifest`（`display: standalone`、`start_url: /phone`、竖屏）与图标（`icon-192.png` / `icon-512.png` / `icon-maskable-512.png` / `apple-touch-icon.png` / `favicon.ico`）。在手机浏览器里用 **「添加到桌面 / 添加到主屏幕」** 后，桌面会出现 PhoneCam 图标，点开即像 App 一样全屏运行（无地址栏）；首次仍需在同一页面点一次证书信任。手机页底部会显示「把本页『添加到桌面』… 电脑地址 `https://<IP>:8765`」，方便记住地址。鸿蒙 NEXT 5.x 不能装 APK，这是当前免安装的过渡形态；要做成原生 App 需用 DevEco Studio 做 HAP（见第 11 节）。
> 说明：PWA 的桌面图标与浏览器共享证书信任状态与站点数据；「自动发现电脑」依赖同一局域网、电脑 IP 不变（`start_url` 为当前访问地址）；电脑 IP 变化后需重新输入新地址。

**单实例防重复启动（2.4.0）**：Windows 的 `SO_REUSEADDR` 允许两个进程同时监听同一端口，过去重复双击 exe 会起第二个服务，抢虚拟摄像头和端口。现在 `run.py` 启动时先请求 `http://127.0.0.1:<port>/api/status`，若返回 `app == "phonecam"` 且 `stream`/`vcam` 字段齐全，判定已有实例在运行：打印「检测到 PhoneCam 已在运行（端口 …），直接复用」，并根据参数打开已有桌面窗口/浏览器后退出码 0，不再新起服务。`--no-browser` 时只提示并退出。

**品牌图标（2.5.0）**：`tools/make_icons.py` 用 Pillow + numpy 绘制（4× 超采样抗锯齿）——亮绿对角渐变圆角底（`#2ee886 → #10b981`）+ 白色圆角机身与取景器凸起 + 镂空环 / 白环 / 白芯镜头；maskable 版把主体缩到 0.70 以适配圆形裁切。输出 `web/icon-192.png`、`web/icon-512.png`、`web/icon-maskable-512.png`、`web/favicon.ico`（16–256 多尺寸）与 `tools/icon.ico`；`favicon.ico` 由 `httpd.py` 直接返回，`build_exe.py` / `build_setup.py` 在 `tools/icon.ico` 存在时加 `--icon`，因此 `PhoneCam.exe`、`PhoneCamSetup.exe`、快捷方式与安装向导都使用同一图标。改图后重跑：`python tools\make_icons.py`。

### 2.11 H.264 直通虚拟摄像头与性能数据（2.6.0）

`2.4.0` 接入 H.264 后，电脑端每帧要走四步：ffmpeg 解 H.264 → 编成 MJPEG → `vcam` 用 PIL 解 JPEG 并放大到输出尺寸（1080×1920）→ 写虚拟摄像头。`2.6.0` 起虚拟摄像头改走**直通**：

- `app/h264in.py` 新增 `RawFeed`：第二条 ffmpeg 管线 `-vf [hflip,]scale=…:force_original_aspect_ratio=decrease,pad=…` → `-f rawvideo -pix_fmt rgb24`，把「目标尺寸 + 补边 + 镜像」一步做完直接输出 RGB24；读帧用预分配缓冲 + `readinto`（Windows 管道 `read()` 每次只返回零碎字节，逐次 extend 大 bytearray 会反复扩容拷贝）。
- `app/hub.py`：`publish_raw()` / `_raw_target()` / `_sync_raw()`——直通目标随虚拟摄像头开关、尺寸、镜像自动同步（规格变化时重启直通解码器，并用最近关键帧预热，约 0.2–1 s 内恢复出帧）。
- `app/vcam.py`：优先消费直通帧（`_push_raw` 只做 `np.frombuffer` 零拷贝视图 → `cam.send`，`raw_frames` 计数），没有直通帧时自动回落原 JPEG 路径（JPEG 链路 / 直通启动失败都不受影响）。
- MJPEG 管线保持原样，继续服务录制、控制台预览、`/live` 浏览器源、快照。

**实测数据**（`python tools/bench_pipeline.py 1080x1920 90`，样本为 720×1280@30 的 H.264，测的是两套管线各自的端到端吞吐与 Python 侧 CPU，不含虚拟摄像头驱动与 pyvirtualcam 内部转换）：

| 输出尺寸 | 旧管线（MJPEG→PIL 解码+缩放） | 新管线（ffmpeg 直通 RGB） | 提升 |
|---|---|---|---|
| 1080×1920（竖屏超清） | 19.6 fps 吞吐 / 49.7 ms CPU/帧 | 75.2 fps / 9.7 ms | 吞吐 3.8×，CPU 每帧 −39.9 ms |
| 720×1280（竖屏） | 71.1 fps / 12.8 ms | 177.6 fps / 2.8 ms | 吞吐 2.5×，CPU 每帧 −10.1 ms |

含义：旧管线在 1080×1920 输出下单进程吞吐只有 ~20 fps（低于 30 fps 目标，还要和其它线程抢 GIL）；新管线余量 2.5 倍以上。分阶段微基准（同一台机器，720×1280）：ffmpeg 解 H.264→MJPEG 约 4 ms/帧、→带缩放补边的 RGB24 约 9 ms/帧；PIL 解 JPEG 720×1280 约 14.5 ms、PIL 放大到 1080×1920 约 28.8 ms——后者正是被直通消掉的部分。

**手机端同步修复**：切后台/锁屏后 ArkWeb 回收 `VideoEncoder`（`state` 变 `closed`），旧逻辑 `pump()` 只看 `state === "configured"`，会一直走 JPEG 分支不再重建硬编器。现在 `visibilitychange` 回前台与每轮 `pump()` 都会 `syncCodec()` 重建，H.264 可自动恢复。

> 回归：`tests/smoke_test.py` **93 通过 / 0 失败**（新增「H.264 直通帧接入虚拟摄像头：raw_frames 递增」）；`/api/status` 的 `vcam.raw_frames` 可看直通帧计数。真机对比数据（优化前后）见下方「性能对比记录」。

### 2.12 录制直存、直通防回落与断线重连同步（2.7.0）

**① 录制 H.264 直存（不转码）**

- `app/recorder.py`：`start()` 判断 `hub.h264_ingest.alive` 且手机会话在线 → 改用 `ffmpeg -f h264 -framerate <fps> -i pipe:0 -an -c:v copy -movflags +faststart`；`hub.feed_h264()` 把每个 `PCV1` 分片的 Annex-B 数据原样交给 `recorder.feed_h264(key, data)`，首个关键帧前先等待（残帧丢弃），关键帧自带 SPS/PPS 可直接封装。fps 优先取手机上报帧率（5–60），否则用设置值（避免启动瞬间 `measured_fps()` 偏低把成片时长带偏）。
- JPEG 链路（或直通不可用）仍走原 `image2pipe mjpeg → libx264 -preset ultrafast -crf 20`；`status()` 与 `stop()` 返回值增 `mode: "h264" | "mjpeg"`，控制台录制中显示当前视频模式；手机麦克风音频合成逻辑两种模式复用（第二遍 `-c:v copy -c:a aac 128k`）。
- 基准 `python tools/bench_record.py`（720×1280@30，240 帧）：录制增量成本（不含与预览共用的 MJPEG 解码）旧 12.44 ms/帧、单核 80 fps、成片 9.12 MB → 新 0.11 ms/帧、单核 9524 fps、成片 2.58 MB（每帧 CPU −12.3 ms，约 118×，成片 −72%）。

**② 直通在线时不回落 JPEG**

- 现象（2.6.0 真机 1080×1920 输出）：stream 的 JPEG 26 fps、直通帧只有 17.3 fps，PhoneCam 主进程约 106% 单核、两个 ffmpeg 约 49% + 30% 单核。原因：vcam 线程 `_run` 每来一帧 JPEG（`jpeg_seq` 变化）都要 PIL 解码 + 放大（1080×1920 单帧约 40 ms），把读直通帧的节奏饿住，占着 GIL 反过来压低直通帧率。
- 修复：`app/vcam.py` 中 `raw` 存在、尺寸匹配且 `time.time() - raw_ts < 1.0` 时，JPEG 帧只更新 `_last_seq` 后跳过，不做解码；直通停发超过 1 秒自动回落 JPEG 路径（直通启动失败/JPEG 模式不受影响）。新增 `vcam.jpeg_frames` 计数（`/api/status`）与 `raw_frames` 对照。
- 无驱动单测 `python tests/vcam_unit.py`（假摄像头 + 假 Hub）：四段断言——只有 JPEG（jpeg_frames 10）→ 直通在线且 JPEG 更快（raw +15、jpeg 0 增量）→ 停发 1.2 s 后回落 JPEG（jpeg +10）→ 直通恢复（raw +10），全过。

**③ 断线重连后 H.264 解码停摆**

- 现象（真机）：手机切后台/切微信再回来，重连后 `codec=h264` 但 `frames` 不再增长、stream fps 掉到 0（实测 330 分片 0 帧）。根因：重连后手机首发的是 P 帧残帧（编码器 GOP 中途），PC 端 `-probesize 32` 的 ffmpeg 一上来就拿 P 帧试探，解复用器卡在 `non-existing PPS 0 referenced` / `Error submitting packet to decoder: Invalid data found`，之后即使收到关键帧也不再出帧。
- 修复：`H264Ingest.feed()` 增加同步门控 `_synced`，未同步前丢弃非关键帧，等首个关键帧才写管道（真实码流落盘验证：从关键帧起 30 帧出 30 帧；从 P 帧起 40 帧只出 2 帧）；手机页 `ws.onopen` 置 `S.encKey = true`，重连后第一帧强制关键帧。修复后真机重连实测恢复 22–32 fps。

**真机采样（2.6.0 修复前，鸿蒙 nova，1080×1920 输出，11 秒窗口）**：`codec=h264`、手机 23 fps、手机上行 1850 kbps、stream 26 fps / 1883 kbps、`raw_frames +183`（17.3 fps）、`frames_sent +335`；CPU 增量：PhoneCam 主进程 +11.22 s（106% 单核）、ffmpeg 解码 +5.17 s（49%）、ffmpeg 直通 +3.16 s（30%）。② **2.7.1/2.7.2 修复后真机复测**（nova `CRS-AL00`，1080×1920 输出，10.3 s 窗口，`tools/measure_live.py`）：`codec=h264`、手机 28 fps / 2283 kbps、stream 28.9 fps / 2263 kbps、`raw_frames` **32.2 fps**（17.3→32.2 fps，1.86×）、`jpeg_frames` 2→2（0 增量）、`frames_sent` 32.2 fps；CPU 增量 PhoneCam 主进程 +7.06 s（106%→69% 单核）、ffmpeg 解码 +6.34 s（62%）、ffmpeg 直通 +3.02 s（29%），合计 160% 单核（修复前约 185%）。对比结论：跳过 JPEG 回落直通帧率翻倍、主进程 CPU 降低约 35%；当前瓶颈主要在 ffmpeg 解码（62% 单核）与直通缩放（29% 单核）。

---

## 3. 环境要求与依赖

| 项 | 要求 | 说明 |
|---|---|---|
| 操作系统 | Windows 10/11（macOS/Linux 理论可用，未验证） | 虚拟摄像头路径面向 Windows DirectShow |
| Python | 3.10+（本机验证于 3.12 / 3.13） | 核心推流/预览/控制 API 只用标准库。注意：依赖必须装进**你实际运行 `python run.py` 的那个解释器** |
| pyvirtualcam + numpy | `pip install pyvirtualcam` | 虚拟摄像头输出（缺失时自动降级为仅预览/录制） |
| Pillow | `pip install pillow` | 帧解码、letterbox、镜像、快照 |
| qrcode | `pip install qrcode` | 控制台二维码（缺失时仍显示地址） |
| cryptography | `pip install cryptography` | 生成/校验 HTTPS 自签证书（纯 Python，无需 openssl） |
| ffmpeg / ffprobe | 在 PATH 中 | 录制 MP4（缺失时仅录制不可用） |
| openssl | 可选，Git for Windows 自带或 OpenSSL | 仅在缺 cryptography 时回退使用；两者皆无且已有证书时仍直接加载 |
| 虚拟摄像头驱动 | **OBS Virtual Camera**（安装 OBS Studio 即自带）或 UnityCapture | 探测顺序 obs → unitycapture；同一时间只能有一个程序占用（OBS 自身开了虚拟摄像机时需先关闭） |
| 打包 exe / 安装包（可选） | `pip install pyinstaller`，安装包需带 tkinter 的 Python（官方 Windows 版自带） | `python tools\build_exe.py` → `dist\PhoneCam.exe`；`python tools\build_setup.py` → `dist\PhoneCamSetup.exe`；打包只针对电脑端 |

`start.bat` 会自动检测并安装 `requirements.txt` 中的 Python 依赖。

---

## 4. 界面说明

### 4.1 电脑控制台（`http://localhost:8765/`，exe 默认在桌面窗口中打开）

- **顶栏状态芯片**：手机连接/推流状态、虚拟摄像头状态、录制状态
- **预览舞台**：实时 MJPEG；左上角叠加 分辨率 / 帧率 / 码率 / 往返延迟；左下角为手机名与摄像头名；无手机或未推流时显示引导占位
- **手机接入**：二维码 + 手机地址 + 复制按钮 + 三步说明
- **虚拟摄像头**：开关；显示输出设备名、实际输出尺寸、已送帧数；**输出画面**分段（横屏 1280×720 / 竖屏 720×1280 / 竖屏超清 1080×1920）；驱动不可用时显示原因
- **录制**：开始/停止按钮 + 计时；停止后显示文件位置；**保存目录**可输入任意可写路径（默认系统「下载」文件夹，例如 `C://Users//你//Downloads`），「恢复默认」一键回到下载文件夹；录制文件命名 `rec_日期_时间.mp4`；**声音状态**：录制中显示「声音：手机麦克风已接入 / 等待手机麦克风」，结束后显示「上次录制（含声音 / 无声）」
- **拍照**：保存当前帧（含镜像处理）到 `data/captures/`
- **画面设置**：镜像、**画面旋转（0° / 180°）**、推流分辨率、帧率、JPEG 画质 —— 修改后立即下发到手机生效
- **人像美颜**：开启开关、5 个预设、**13 项滑块**（磨皮/匀肤/柔光/美白/红润/降噪/清晰/锐化 + 亮度/对比度/饱和度/色温 + 滤镜强度）、8 个滤镜 —— 与手机端双向同步。2.0 默认：磨皮 30 / 匀肤 30 / 柔光 24 / 降噪 45 / 清晰 0 / 锐化 0
- **手机信息**：设备名、摄像头、发送尺寸、手机端帧率、RTT、丢帧数、已接收帧数

### 4.2 手机端（`https://<IP>:8765/phone`）

- 全屏取景预览（**WebGL 美颜画布**，所见即所发；WebGL 不可用时回退为原始视频预览并提示无法美颜）
- 顶部：状态胶囊（`推流中 · N fps · H.264 硬编` / `推流中 · N fps` / `已连接 · 已暂停` / `正在连接电脑…` / `已被电脑端断开`）+ **「美颜 · 预设名」**入口 + 切换摄像头；底部提示「添加到桌面」与电脑地址
- 底部面板：帧率 / 码率 / 延迟 三项实时统计；暂停/继续推流；分辨率与帧率分段选择；画质滑块；镜头名称；镜像开关；**旋转 180°** 开关（手机倒置安装时开）；**麦克风录音** 开关 + 状态（`已开启 / 录制中·送声音 / 未授权（需在浏览器允许麦克风） / 已关闭`，默认开）
- **面板可收起**：底部面板顶部「收起设置 ▾」按钮，或直接点一下预览画面即可隐藏面板（只留底部「设置 ▴」小按钮）；再点画面或小按钮恢复展开；收起状态记在浏览器本地，刷新后保持。美颜面板打开时点画面中的空白处也会收起（等同「完成」）
- 美颜面板：开启美颜总开关；美肤 / 调色 / 滤镜 三个页签（美肤页 8 项：磨皮/匀肤/柔光/美白/红润/降噪/清晰/锐化）；拖动滑块本地立即生效，松手后下发服务端保存
- 分辨率语义：`max_width` 是**画面长边上限**——竖屏 1080×1920 选「高清 1280」实际发送 720×1280（避免全高清 1080×1920 时码率飙升、帧率掉到个位数）
- 推流期间申请 Wake Lock 保持屏幕常亮；断线自动重连（指数退避 ≤3s）；被电脑端替换或踢出后不再重连

---

## 5. 架构与数据流

```
┌──────────────────────────── 手机浏览器 /phone ────────────────────────────┐
│ getUserMedia → <video> → WebGL 美颜着色器(按长边 max_width 缩放)              │
│   ├─ 默认(H.264 硬编)：canvas → VideoFrame → WebCodecs VideoEncoder → Annex-B │
│   │        └ 分片 = PCV1 + 标志 + [SPS/PPS] + 码流（目标 2~3 Mbps，60 帧一个关键帧）│
│   └─ 回退(JPEG)：canvas.toBlob(JPEG)（bufferedAmount 超阈值丢帧）               │
│        ▼                                                                  │
│ WebSocket /ws?role=phone   ── 二进制帧 = 一张 JPEG / PCV1+H.264 分片 / PCA1+音频；文本=JSON │
└───────────────────────────────────────────────────────────────────────────┘
                    │ wss（局域网，自签 TLS，端口 8765）
                    ▼
┌──────────────────────────── 电脑端 run.py ────────────────────────────┐
│ ThreadingHTTPServer(同端口 TLS/明文嗅探) + 自实现 WebSocket(RFC6455)          │
│   /            控制台页面(桌面窗口/本机HTTP)  /phone  手机页面(HTTPS)          │
│   /api/status  状态 JSON          /api/control 控制 API（POST）              │
│   /api/qr.svg  二维码             /snapshot.jpg 当前帧                      │
│   /stream.mjpeg  MJPEG 流（控制台预览 / OBS 浏览器源）                         │
│   /live          纯画面页（OBS「浏览器源」用；?mirror/?bg/?fit 参数）            │
│   /manifest.webmanifest + /icon-*.png + /favicon.ico（手机添加到桌面）        │
│                                                                          │
│  Hub 帧中枢：最新帧 + 条件变量 + 统计（1s 窗口 fps；kbps 按手机上传字节）          │
│    ├─ H264Ingest(PCV1 分片 → ffmpeg 解码 → MJPEG → 切帧) → 回灌 hub.publish    │
│    ├─▶ VirtualCamManager 线程：JPEG→RGB→letterbox(横/竖屏)→镜像→pyvirtualcam    │
│    │        └─▶ OBS Virtual Camera（DirectShow 设备）→ 会议/直播软件           │
│    ├─▶ Recorder 线程：JPEG 帧 → ffmpeg(image2pipe)→H.264 MP4；声音分片→临时文件 │
│    │        停止时第二遍 ffmpeg：-c:v copy + AAC 合入同一 MP4                  │
│    ├─▶ MJPEG 订阅队列（每订阅者容量 3，满则丢旧帧）                                │
│    └─▶ 快照：取最新帧（按需镜像）写入 data/captures/                             │
└──────────────────────────────────────────────────────────────────────────┘
```

关键设计：

- **线程模型**：每连接一线程（`ThreadingHTTPServer`，daemon）；虚拟摄像头与录制各一个独立工作线程，通过 `hub.cond` 条件变量等待新帧，只处理最新帧，天然丢弃积压。
- **背压**：手机端 `bufferedAmount > 512KB` 直接丢帧并计数；MJPEG 订阅队列满则丢旧帧；虚拟摄像头只取最新帧。
- **同端口双协议**（`app/httpd.py`）：监听套接字不整体包 TLS；每个连接在工作线程里 `recv(1, MSG_PEEK)` 嗅探首字节，`0x16` 为 TLS ClientHello → `ssl_context.wrap_socket(server_side=True)` 走 HTTPS（手机 `/phone` 必须安全上下文）；其余按明文 HTTP 处理（本机桌面窗口 `http://localhost:8765/`，无自签证书警告）。嗅探与握手都在子线程，不阻塞 accept。
- **证书**：`app/certs.py` 优先用 `cryptography` 生成 10 年期自签证书（RSA2048，SAN = localhost / 127.0.0.1 / 当前所有局域网 IP）；无 `cryptography` 时回退 openssl，两者皆无但已有证书时仍直接加载。IP 变化或 7 天内过期自动重签。
- **手机接入地址**：`/api/status` 的 `phone_urls` 由服务端按当前协议/端口/局域网 IP 生成，控制台优先用它填地址与二维码；只有用局域网 IP 打开控制台时才用 `location.origin`，避免在电脑上用 localhost 打开时二维码变成手机无法访问的 `localhost`。
- **虚拟摄像头状态机**（`app/vcam.py`）：关闭→释放设备；开启→立即尝试打开（不依赖是否有新帧，保证设备马上能被会议软件枚举）；失败 3 秒后重试并暴露错误；连续推帧失败则关闭重开。
- **录制状态语义**（`app/recorder.py`）：`active=False` 只在 ffmpeg 退出、文件写完后出现；`_writing` 单独控制是否继续向管道写帧。
- **录制声音**（`app/recorder.py` + `web/phone.html`）：二进制帧以 `PCA1` 前缀与 JPEG 区分；音频先写入 `<录制名>.audio.webm` 临时文件，停止时用第二遍 ffmpeg（`-c:v copy`、`-c:a aac -b:a 128k -ac 2 -shortest`）合成到原文件；无音频时跳过合成（静音 MP4），合成失败只告警不丢视频。
- **配置单一真相源**：设置（含 `beauty` 美颜对象、`vcam_mode`）保存在服务端并落盘 `data/settings.json`；手机端修改设置是 `POST /api/control`，服务端更新后通过 `config` 消息广播回手机与控制台。
- **美颜 2.0**（`app/beauty.py` + `web/phone.html`）：服务端只做参数校验、预设展开与持久化（`smooth/whiten/rosy/even/glow/denoise/clarity/sharpen 0–100`、调色 `−50–50`、`preset` 自动标 `custom`、旧版 v1 配置读出即作废）；像素处理在手机端 WebGL：视频帧上传纹理 → **离屏 FBO 双缓冲（乒乓）** 运行主着色器：
  1. 肤色掩膜（YCbCr）
  2. 磨皮：13 抽样双边保边低通（皮肤权重高、背景权重低）
  3. 匀肤：9 抽样大半径双边低频拉平（半径 ≈ 2.4×磨皮半径 + 4px）
  4. 清晰/锐化：4 邻域高通（默认 0）
  5. 美白 / 红润
  6. 调色（亮度/对比度/饱和度/色温）
  7. 柔光：8 方向大半径（≈14px）均值做 screen 叠加 + 暗部轻抬（降低局部反差，更柔和）
  8. 滤镜混合（8 种）
  9. **时域降噪**：采样上一帧 FBO 结果，按亮度/色差做运动检测 `smoothstep(0.018, 0.080)`，静止区按 `denoise×0.82` 融合上一帧（压噪点、防闪烁），运动区权重趋 0（无拖影）；权重 ≤0.82 且每帧都写入历史，自适应延迟仅 1 帧
  然后由呈现着色器把离屏结果拷到画布（`preserveDrawingBuffer` 保证 `toBlob` 可读），历史缓冲交换；画布尺寸变化（分辨率切换）时重建 FBO 并清空历史。
- **桌面窗口**（`run.py`）：默认用 Edge/Chrome 的 `--app=<url> --user-data-dir=<data>/app-window` 拉起独立应用窗口（无标签页/地址栏，独立配置目录，不串个人浏览器数据）。**关闭窗口 → PhoneCam 自动停服退出**：启动器进程（`Popen.poll()`）退出不等于窗口关闭（Edge 可能把窗口交给新进程，例如版本更新后的 compat-layer relaunch），因此以「是否仍有 msedge/chrome 进程占用 `<data>/app-window`（`browser_profile_alive`）」为准，连续确认无存活进程才停服（实测结束窗口进程后约 3s 退出、端口释放）；找不到浏览器时回退 `webbrowser.open`；`--no-window` 强制浏览器、`--no-browser` 只跑后台服务。
- **虚拟摄像头尺寸状态机**：`update_settings` 改 `vcam_mode` 后 `notify_all`，工作线程发现模式变化即释放设备并按新尺寸重开，无需重启服务或手动重开开关。
- **H.264 接入**（`app/h264in.py` + `hub.feed_h264`）：二进制帧按 4 字节魔数分流——`PCA1` → 手机音频、`PCV1` → H.264、其余 → 整帧 JPEG。`PCV1` 的第 5 字节 bit0 表示关键帧，紧随其后为 Annex-B（关键帧自带 SPS/PPS）。每条手机会话懒启动一个 `H264Ingest`：ffmpeg `-flags low_delay -probesize 32 -analyzeduration 0 -f h264 -i pipe:0 -an -f image2pipe -vcodec mjpeg -q:v 4 -threads 2 pipe:1`，读帧线程按 `FFD8/FFD9` 切出 JPEG 后 `hub.publish(jpeg, sess, source="h264")`；会话结束时 `_close_h264()` 关闭子进程。`hub.publish` 把 `session.codec` 置为来源，仅在有实际上传时写 `_wire_log` 用于 `kbps`。
- **上行码率**：`hub._wire_log` 只记手机上传的字节（JPEG 整帧长度 / `PCV1` 分片长度），`status()["stream"]["kbps"]` 用它按 1 秒窗口算；2.4.0 之前用解码后的帧体积算，在 H.264 下会虚高数倍。
- **单实例**（`run.find_running_instance`）：启动时 `GET http://127.0.0.1:<port>/api/status`，返回 `app=="phonecam"` 且有 `stream`/`vcam` 即判定已有实例：`--no-browser` 直接退出 0，否则打开已有窗口/浏览器后退出 0；`status()` 的 `app`/`version`/`h264_ready` 字段是这个检测的契约。
- **PWA 资源**（`app/httpd.py`）：`/manifest.webmanifest`、`/icon-192.png`、`/icon-512.png`、`/icon-maskable-512.png`、`/apple-touch-icon.png`（复用 192 图）、`/favicon.ico`（真实多尺寸 ICO，不再是 204 空响应）；`.webmanifest` 的 MIME 为 `application/manifest+json`。

---

## 6. 目录结构

```
PhoneCam/
├── run.py                  # 启动入口（参数、证书、双协议服务、桌面应用窗口/浏览器回退、横幅）
├── start.bat               # Windows 一键启动（自动装依赖）
├── allow_firewall.bat      # 右键以管理员运行：放行 TCP 8765 入站（手机连不上时用）
├── requirements.txt
├── README.md
├── app/
│   ├── wsproto.py          # WebSocket 服务端实现（握手、掩码还原、分片、ping/pong、close）
│   ├── hub.py              # 帧中枢：手机 WS 会话、帧分发、统计、控制 API、快照
│   ├── httpd.py            # HTTP 路由：页面、API、MJPEG、WS 升级
│   ├── vcam.py             # 虚拟摄像头适配（横屏/竖屏模式、自动重开与重试）
│   ├── beauty.py           # 美颜参数模型：范围钳制、预设展开、局部合并
│   ├── recorder.py         # ffmpeg 管道录制 MP4 + 手机音频分片接收与 AAC 合成
│   ├── h264in.py           # 手机 H.264 硬编分片接入：ffmpeg 解码 → JPEG → Hub
│   ├── certs.py            # 自签证书生成/复用/自动重签
│   ├── net.py              # 局域网 IP 探测、二维码 SVG
│   └── log.py              # 带时间戳日志
├── web/
│   ├── console.html        # PC 控制台（单文件，内联 CSS/JS）
│   ├── phone.html          # 手机采集页（单文件，内联 CSS/JS；WebGL 美颜 + WebCodecs H.264）
│   ├── live.html           # OBS 浏览器源纯画面页
│   ├── manifest.webmanifest # PWA 清单（手机「添加到桌面」）
│   ├── icon-192.png / icon-512.png / icon-maskable-512.png / favicon.ico
├── tools/
│   ├── fake_phone.py       # 模拟手机推流客户端（演示/测试）
│   ├── make_icons.py       # 生成全部图标（Pillow + numpy，运行一次生成 web/ 与 tools/icon.ico）
│   ├── icon.ico            # exe / 安装包 / 快捷方式图标（make_icons.py 输出）
│   ├── build_exe.py        # PyInstaller 单文件打包脚本 → dist\PhoneCam.exe
│   ├── setup_app.py        # 安装程序源码（tkinter 向导 + --silent / --uninstall）
│   └── build_setup.py      # 把 PhoneCam.exe 与安装向导打包 → dist\PhoneCamSetup.exe
├── dist/                   # 构建产物（已 gitignore，不随仓库提交；用 build_exe.py / build_setup.py 生成，或到 Releases 下载）
│   ├── PhoneCam.exe        # 已打包的电脑端单文件程序（约 30 MB）
│   └── PhoneCamSetup.exe   # 安装包（约 40 MB，内嵌 PhoneCam.exe）
├── tests/
│   ├── smoke_test.py       # 服务端端到端冒烟测试（Python）
│   └── browser_e2e.mjs     # 真实浏览器端到端测试（Node 22 + CDP，无需 npm 依赖）
└── data/                   # 运行时数据（首次启动自动创建）
    ├── app-window/         # 桌面窗口的独立浏览器配置目录（Edge/Chrome --app 用）
    ├── certs/              # 自签证书 cert.pem / key.pem
    ├── settings.json       # 持久化的设置（镜像/分辨率/帧率/画质/美颜/虚拟摄像头模式）
    ├── recordings/         # 录制输出的兜底目录（默认改存系统「下载」文件夹，可在控制台设置）
    └── captures/           # 快照 snap_YYYYMMDD_HHMMSS_mmm.jpg
```

---

## 7. 协议说明

### 7.1 WebSocket `/ws?role=phone&name=<设备名>`

手机 → 电脑：

| 类型 | 内容 |
|---|---|
| 二进制帧 | 三种：① 一张完整的 JPEG 图像；② `PCV1` + 1 字节标志（bit0=关键帧）+ Annex-B H.264 分片（关键帧前带 SPS/PPS，AVCC 已转 Annex-B；H.264 硬编链路）；③ `PCA1` + 音频容器字节（WebM/Opus，MediaRecorder 每 250ms 一片；仅录制期间发送） |
| `{"type":"hello","name","device","w","h","fps"}` | 连接/参数变化后上报身份与当前画布尺寸 |
| `{"type":"stats","fps","kbps","drop","w","h","device"}` | 每秒统计 |
| `{"type":"pong","t":<服务端毫秒时间戳>}` | 回应服务端 ping |
| `{"type":"hb"}` | 心跳（暂停推流时每 1.5s 一次） |

电脑 → 手机：

| 类型 | 内容 |
|---|---|
| `{"type":"config","mirror","rotate","record_dir","max_width","fps","quality","vcam_mode","video_h264","beauty":{...}}` | 连接建立时及每次设置变更时下发（`rotate` 0/180；`video_h264`=电脑端有 ffmpeg 可解码 H.264，手机据此启用 WebCodecs 硬编；`beauty` 见 2.6 节字段） |
| `{"type":"record","on":true/false}` | 录制开始/停止时下发；手机据此启动/停止麦克风采集（连接建立时也会同步当前状态） |
| `{"type":"ping","t":<毫秒>}` | 每 2s 一次，用于测 RTT |
| `{"type":"rtt","ms":<往返毫秒>}` | 把服务端测得的 RTT 回传，供手机页显示 |
| `{"type":"replaced"}` + close(4000) | 被新接入手机替换或被电脑端断开 |
| `{"type":"bye"}` + close(1001) | 电脑端服务退出 |

### 7.2 HTTP 路由

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 控制台页面 |
| GET | `/phone` | 手机采集页面 |
| GET | `/live` | 纯画面页（只有 `/stream.mjpeg` 的 img，供 OBS 浏览器源 / 任意浏览器取用） |
| GET | `/favicon.ico` | 站点图标（16–256 多尺寸 ICO） |
| GET | `/manifest.webmanifest` | PWA 清单（`start_url:/phone`、`display:standalone`、192/512/maskable 图标） |
| GET | `/icon-192.png`、`/icon-512.png`、`/icon-maskable-512.png`、`/apple-touch-icon.png` | 手机「添加到桌面」用图标 |
| GET | `/api/status` | 全量状态 JSON（手机、流统计、设置、虚拟摄像头、录制、最近快照；顶层含 `app:"phonecam"`、`version`、`h264_ready`；`stream.codec` / `phone.codec` 为 `jpeg` 或 `h264`） |
| GET | `/api/qr.svg?data=...` | 二维码 SVG |
| GET | `/stream.mjpeg` | `multipart/x-mixed-replace` 实时流 |
| GET | `/snapshot.jpg` | 最新一帧 JPEG（404 表示尚无画面） |
| GET | `/ws?role=phone` | WebSocket 升级 |
| POST | `/api/control` | `{"action":"vcam","on":bool}` / `{"action":"record","on":bool}` / `{"action":"snapshot"}` / `{"action":"kick"}` / `{"action":"settings", ...}`：支持 `mirror`、`max_width`、`fps`、`quality`、`vcam_mode`（`landscape`/`portrait`/`portrait_hd`）、`beauty`（局部合并，如 `{"smooth":60}`）、`beauty_preset`（`natural`/`fair`/`rosy`/`creamy`/`clear`/`off`）、`beauty_on` |

---

## 8. 测试

```bat
cd PhoneCam
python tests\smoke_test.py      :: 服务端端到端（80+ 项断言，含虚拟摄像头项与 H.264 同步门控/直存录制）
python tests\vcam_unit.py       :: 虚拟摄像头线程无驱动单测（假摄像头，四段：JPEG→直通→回落→恢复）
node tests\browser_e2e.mjs      :: 真实 Chrome 端到端（61 项断言，需 Node 22+、本机 Chrome/Edge 与 ffmpeg）
```
> `smoke_test.py` 需用带 `pyvirtualcam` / `Pillow` / `cryptography` 的 Python 3.12 运行；`browser_e2e.mjs` 需把同一 Python 目录放在 `PATH` 最前（它会启动服务端），运行时请关掉 OBS 虚拟摄像机与正在运行的 PhoneCam。

- `smoke_test.py` 覆盖：HTTPS 服务与页面、二维码、模拟手机 WS 推流、状态统计、`/snapshot.jpg`、MJPEG 流解析、设置下发与手机端分辨率联动、**美颜参数局部修改/预设展开/越界钳制/非法值忽略/开关与下发**、拍照落盘、录制 MP4（ffprobe 校验 H.264/尺寸/时长）、**录制声音（模拟手机发送 PCA1 音频分片 → 录制中 audio=True → ffprobe 校验 AAC 音轨 → 无音频时静音且不含音轨 → 临时文件清理）**、虚拟摄像头激活送帧、**ffmpeg 从系统 OBS Virtual Camera 实采一帧做像素校验（横屏 1280×720 与竖屏 720×1280 各一次）**、虚拟摄像头开关、竖屏模式自动重开与切回、第二部手机替换旧连接、异常输入、**设置落盘与重启后自动恢复（含竖屏模式）**、进程存活。
- `browser_e2e.mjs` 覆盖：无头 Chrome（假摄像头）打开 `/phone` 真实推流、点击 15fps / 标清 / 镜像并校验服务端配置联动、手机页统计面板；**WebGL 美颜画布接管预览 → 打开美颜面板（13 项参数）→ 点预设「白皙」（whiten=42 / 匀肤32 / 柔光26 / 降噪45 / 清晰锐化0）→ 拖「美白」到 100 → 断言服务端参数变化且预览画面平均亮度确实上升 → 拖「匀肤」到 80 → 断言服务端同步 → 检查 `gl.getError()===0`（离屏 FBO 双缓冲正常）**；打开控制台校验状态芯片、MJPEG 预览、二维码、**接入地址为局域网 HTTPS 地址（非 localhost）且二维码编码一致**、**人像美颜卡片（5 预设 / 13 滑块 / 8 滤镜）→ 控制台改磨皮与预设「通透」→ 手机端标签同步**、拍照 / 录制（**手机页自动授权麦克风 → 录制期间收到音频 → ffprobe 校验 MP4 含 AAC 音轨 → 控制台显示含声音、无临时文件残留**）/ 虚拟摄像头开关、**切换竖屏 720×1280** 并校验产物；**第二阶段用 720×1280 的 Y4M 文件作 Chrome 假摄像头**，断言竖屏手机按长边 854 缩放为 480×854 并进入竖屏虚拟摄像头；断言各页面全程无未捕获 JS 异常；截图保存到 `data/_e2e/shots/`。
- 本轮结果（2.7.2）：`smoke_test.py` **98 通过 / 0 失败**；`browser_e2e.mjs` **65 通过 / 0 失败**。首轮曾出现 1 项 WebGL 亮度断言临界未过（luma 104.23→106.19，阈值 >+2，差 0.04；重跑 96.84→108.32 通过），属 Chrome 假摄像头画面抖动，非代码回归；另有一次 vcam 首帧色条抓取时序抖动（见下条）。真机复测数据见 2.12 与「性能对比记录」。
- 上轮结果（2.7.1）：`browser_e2e.mjs` **65 通过 / 0 失败**（修复前 60/5：Chrome 假摄像头 WebCodecs 编码器停摆退回 JPEG，`sess.codec=jpeg` 且 `ing.last_feed` 落后 5.62 s，而 2.7.0 仅凭 `ing.alive` 选了 H.264 直存导致 0 字节空文件 + AAC 合成失败；修复后正确以 JPEG 转码录制，得到 84.7 KB / 5.1 s 含手机声音成片）；`smoke_test.py` **98 通过 / 0 失败**（直存模式 8.5b 仍为 `mode=h264`，成片 1.83 s）。另有一次 vcam 像素采集断言偶发未命中（首次抓取色条 `teal_px=1`，重跑 `teal_px=93` 通过），属虚拟摄像头首帧时序抖动。
- 上轮结果（2.7.0，OBS 虚拟摄像机可用环境）：`smoke_test.py` **98 通过 / 0 失败**。此前 3 项 vcam 失败（`虚拟摄像头驱动可用`、`虚拟摄像头仍可正常开关`、`重启后虚拟摄像头按保存的竖屏模式就绪`）系驱动被占用（先为 WorkBuddy 残留进程加载 `obs-virtualcam-module64.dll`，后为 **视频号直播伴侣 `finderliveobs.exe`** 开着输出——判断依据：OBS Studio 已退出、无进程加载该模块，但共享内存对象 `OBSVirtualCamVideo` 仍存在；停掉直播伴侣后 `pyvirtualcam` 立即能打开 `OBS Virtual Camera`），属环境而非代码。新增断言全部通过：**8.5 同步门控**（预生成 12 s Annex-B 样本按访问单元切 `PCV1` 分片、从第二个 GOP 中途开始实时节奏发送：中途残帧接入仍能同步解码，实测 H.264 段 `fps=19.0 kbps=2532.6 codec=h264`；流 fps 是 1 秒滑窗，ffmpeg 解码输出按读取块成簇，首越线约 19 后稳定约 30）、**8.5b 录制直存**（`record_dir` 指向临时目录、`mode == "h264"`、成片 >10000 字节、无 warning、ffprobe 校验 h264 / 720×1280 / 时长 1.80 s / 无音轨；JPEG 段录制仍走转码并合成 AAC 音轨，时长 2.00 s）、**8.5c 直通**（`raw_frames` 递增；直通在线 1.2 s 内 `jpeg_frames` 133→133 不增长、`raw_frames` 95→132）。`tests/vcam_unit.py` 假摄像头四段全过（直通在线时 `jpeg_frames` 0 增量、`raw_frames` 15 帧）。测试桩 `tools/fake_phone.py` `_ClientWS` 两轮修复：① 读线程把 socket 超时设成毫秒级，与发送大 JPEG/音频分片的 `sendall()` 相撞随机 `socket.timeout` 打死手机线程；② 加锁后读线程持锁轮询 50 ms 又让发送线程每帧等锁，测试端发送被压到 14–16 fps（连带 8.5 的 fps 断言失败、8.5b 录制 2 s 窗口错过关键帧只剩 0.07 s）→ 改为 `select.select` 等可读、不持锁也不改 socket 超时（TLS 用 `pending()` 判断），实测发送恢复 **30.0 fps（350 帧 / 11.7 s）**。`tools/bench_record.py` 实测见「性能对比记录」。
- 本轮结果（2.6.0）：`smoke_test.py` **93 通过 / 0 失败**（含新增「H.264 直通帧接入虚拟摄像头：`raw_frames` 递增」，实测 H.264 段 `fps=26.0 kbps=2427.8 codec=h264`、`/snapshot.jpg` 正常）。
- 本轮结果（2.5.1）：`smoke_test.py` **92 通过 / 0 失败**（测试时 OBS 虚拟摄像机已停、`OBS Virtual Camera` 可用；vcam 被占用时其中 2–3 项 vcam 断言会失败，属环境而非代码）。2.5.1 新增断言全部通过：控制台虚拟摄像头卡片含「重新检测」按钮（`btnVcamRetry`）、`POST /api/control {"action":"vcam_reprobe"}` 返回 `ok` 与 `available`；另用临时脚本复现并验证「占用 → 启动时报被占用 → 释放后 2.82–2.94 s 自动恢复可用、自动开启并 active」（模拟 OBS 占用与停止）。`browser_e2e.mjs` **59 通过 / 2 失败**（共 61 项；2 项失败同为 vcam 占用；Chrome 假摄像头下手机页自动切到 `H.264 硬编`，硬编码率约 300 KB/s、上游约 2.5 Mbps）。
- 2.4.0/2.5.0 断言（仍通过）：`/manifest.webmanifest` 与四个图标、`/favicon.ico` 为合法 ICO（23598 字节）、手机页含 manifest/「添加到桌面」提示/电脑地址、状态含 `app/version/h264_ready`、重复启动被单实例逻辑拦截（退出码 0、原服务不受影响）、H.264 `PCV1` 分片经 ffmpeg 解码后 `codec=h264` 且 fps≥18（实测 20–25 fps、码率按上传字节约 2.2–4.7 Mbps）、720×1280、`/snapshot.jpg` 为合法 JPEG。
- 曾出现 `smoke_test.py` 录制类断言（录制收到音频分片、MP4 大小/ffprobe 时长）集中在同一次运行失败：原因是同时在做 PyInstaller 打包抢占了 CPU，ffmpeg/录制线程拿不到时间片，录制内容为空且模拟手机断线；**打包与测试不要并行跑**，单独重跑即恢复（2.5.1 实测 92/0）。
- 注意：两套测试都要占用 `OBS Virtual Camera`，运行前请关闭正在运行的 PhoneCam **以及 OBS 里的「虚拟摄像机」**（若 OBS 已启动虚拟摄像机，虚拟摄像头检查项会失败）。
- 打包产物单独验证（2.5.0）：`dist\PhoneCam.exe --version` → `PhoneCam 2.5.0`；`--no-browser --port 8766 --data-dir data\_exe` → `/api/status` 显示 `version 2.5.0`、`h264_ready true`，`/manifest.webmanifest` 200 `application/manifest+json`、`/favicon.ico` 200 `image/x-icon` 23598 B、`/icon-512.png` 200 37733 B；再次执行同一 exe 输出「检测到 PhoneCam 已在运行（端口 8766，版本 2.5.0），直接复用」并退出码 0。exe 与安装包的图标均为 `tools/icon.ico`（`--icon`）。
- 安装包单独验证：`PhoneCamSetup.exe --silent --no-launch --dir <目录>` → 复制 PhoneCam.exe 与 uninstall.exe、生成开始菜单快捷方式（PhoneCam / 卸载 PhoneCam）、写入 `HKCU\...\Uninstall\PhoneCam` 且未碰桌面；已安装的 exe 可正常启动并输出到虚拟摄像头；`uninstall.exe --uninstall --silent` → 移除快捷方式、注册表项，约 3 秒后自删安装目录（含自定义安装目录）。安装器界面/注册表版本号由 `build_setup.py` 从 `app/__init__.py` 自动同步（2.5.0 已验证 `tools/setup_app.py` 的 `APP_VERSION = "2.5.0"`）。

### 性能对比记录

每次优化后记一笔，格式统一为「指标 / 旧 / 新 / 测法」。合成基准用 `tools/bench_pipeline.py`（不依赖手机与虚拟摄像头设备，可复现）：

| 迭代 | 改动 | 指标（输出 1080×1920，720×1280@30 H.264 样本） | 旧 | 新 | 提升 |
|---|---|---|---|---|---|
| 2.6.0 | 虚拟摄像头改吃 H.264 直通 RGB（ffmpeg 缩放补边镜像），去掉每帧 PIL 解 JPEG + 放大 | 端到端吞吐 / Python CPU 每帧 | 19.6 fps / 49.7 ms | 75.2 fps / 9.7 ms | 3.8× / −39.9 ms |
| 2.6.0 | 同上，输出 720×1280 | 端到端吞吐 / Python CPU 每帧 | 71.1 fps / 12.8 ms | 177.6 fps / 2.8 ms | 2.5× / −10.1 ms |
| 2.7.0 | 录制直存 `-c:v copy`（手机 H.264 码流直接封装，去掉解 JPEG + libx264 转码） | 录制增量 CPU/帧、单核可承载、成片体积（720×1280@30，`tools/bench_record.py`） | 12.44 ms/帧 / 80 fps / 9.12 MB | 0.11 ms/帧 / 9524 fps / 2.58 MB | 118× / −72% 成片 |
| 2.7.1/2.7.2 | 真机（nova / 1080×1920 输出，10.3 s，`tools/measure_live.py`）：直通在线跳过 JPEG 回落 | 虚拟摄像头直通帧率 / PhoneCam 主进程 CPU | 17.3 fps / 106% 单核（2.6.0） | 32.2 fps / 69% 单核 | 1.86× / −35% CPU |
| 2.7.0 | 重连首片 P 帧残帧致解码停摆 → 同步门控 + 手机强制关键帧 | 真机断线重连后 stream fps | 0（330 分片 0 帧） | 22–32 fps | 恢复出帧 |
| 2.7.0 | 直通在线时 vcam 跳过 JPEG（去掉每帧 PIL 解码+放大） | `vcam.jpeg_frames` / `raw_frames`（假摄像头单测 `tests/vcam_unit.py`） | 直通在线仍推 JPEG（真机 17.3 fps 直通） | 直通在线 JPEG 0 增量；真机重测待驱动释放 | 代码已合入 |

分阶段微基准（同机、720×1280）：ffmpeg 解 H.264→MJPEG ≈ 4 ms/帧；解 H.264→带缩放补边的 RGB24（1080×1920）≈ 9 ms/帧；PIL 解 720×1280 JPEG ≈ 14.5 ms/帧；PIL 放大 720×1280→1080×1920 ≈ 28.8 ms/帧；pyvirtualcam `send` 的 RGB→设备格式转换在原生模块内，以上均未计入。

真机参照（2.5.1 运行中实测，JPEG 链路 12 fps/13.5 Mbps 时）：PhoneCam 进程 6 秒消耗 CPU 4.14 s（≈ 69% 单核）；2.6.0 直通修复前随手机 23 fps H.264 的 11 秒采样见 2.12 末（主进程 106% 单核 + 两个 ffmpeg 49% / 30%）；2.7.1/2.7.2 修复后真机复测见 2.12 末（直通 32.2 fps、主进程 69% 单核、ffmpeg 解码 62% + 直通 29%）。复现命令：`python tools/bench_pipeline.py 1080x1920 90`、`python tools/bench_record.py`、`python tests/vcam_unit.py`、`python tools/measure_live.py`（真机在线时）。

---

## 9. 常见问题

**Q1：手机浏览器提示「连接不是私密连接 / 此连接非私人连接」**
电脑端用的是自签证书。点「高级」→「继续前往」即可；之后页面即为安全上下文，可正常调用摄像头。iOS Safari 若不允许继续，可在「设置 → 通用 → 关于本机 → 证书信任设置」中开启对自签证书的信任，或改用电脑端 `mkcert` 生成受信任证书后替换 `data/certs/cert.pem|key.pem`。

**Q2：手机页提示「需要 HTTPS 安全连接」**
浏览器只在 HTTPS 或 localhost 下允许网页调用摄像头。请确认地址以 `https://` 开头、端口正确（默认 8765）；`--http` 只是调试模式。

**Q3：手机页提示「摄像头权限被拒绝 / 被其他应用占用」**
在被拒绝的提示上点「重试」，或在浏览器站点设置里把摄像头改为允许；被其他 App 占用时先关闭占用摄像头的 App。

**Q4：电脑打不开控制台 / 防火墙弹窗**
Windows 首次监听端口时防火墙会询问，请允许「专用网络」；若当时点了取消，右键 `allow_firewall.bat` →「以管理员身份运行」放行 TCP 8765。手机仍连不上时，检查：① 手机与电脑在同一 Wi-Fi 且未自动切到移动数据（鸿蒙/Android 在 Wi-Fi 无外网时会切）；② 控制台「手机接入」卡片显示的是 `https://<电脑局域网IP>:8765/phone` 而不是 `localhost`；③ 路由器是否开启了「AP 隔离 / 访客网络隔离」；④ 电脑多网卡/VPN 时以 `ipconfig` 中 WLAN 网卡的 IPv4 为准，手输地址。

**Q5：控制台显示「虚拟摄像头不可用」/「OBS Virtual Camera 正被占用」**
先看报错文案分两种：
- **「OBS Virtual Camera 正被占用（通常是 OBS Studio 已开启「虚拟摄像机」）」**：驱动其实装好了，只是 OBS 自己正在用。到 OBS 底部「控件」点「停止虚拟摄像机」，PhoneCam 每 3 秒自动重探、会自动恢复（不用重启 PhoneCam）；或者干脆在 OBS 里用「浏览器源」加载 `http://localhost:8765/live`（见 2.8），完全不需要虚拟摄像头驱动。**注意反向也会冲突**：PhoneCam 接管驱动后，再在 OBS 点「启动虚拟摄像头」会报「启动输出失败」；两者只能一方占用（详见 2.8 末段）。
- **「未找到可用虚拟摄像头驱动：未安装 OBS Virtual Camera 驱动…」**：本机确实没驱动。安装 [OBS Studio](https://obsproject.com/)（自带 OBS Virtual Camera 驱动）或 UnityCapture，然后重启 PhoneCam；没有驱动时预览、拍照、录制、MJPEG、`/live` 仍可用。
> 注意：第三方的 **iVCam / e2eSoft iVCam** 是另一个独立的摄像头设备，与 `OBS Virtual Camera` 驱动无关，开不开都不影响 PhoneCam。

**Q6-1：想在 OBS 里用手机画面，应该怎么加？**
优先用 **浏览器源** `http://localhost:8765/live`（见 2.8），它不占虚拟摄像头驱动，OBS 自己的虚拟摄像机照常可用给直播伴侣。不要用 OBS 的「视频采集设备 → OBS Virtual Camera」当作唯一手段——那要求先停掉 OBS 的虚拟摄像机，两者只能二选一。iVCam / e2eSoft iVCam 是另一套软件、另一个设备，与本程序无关。

**Q6：会议软件里找不到 OBS Virtual Camera / 画面黑屏**
确认控制台虚拟摄像头开关已打开且显示「已输出到系统摄像头」；确认手机正在推流（未暂停）；某些软件会缓存设备列表，切换一次摄像头或重启该软件。同一时间只能有一个程序占用 OBS Virtual Camera，如 OBS 自身已启动虚拟摄像头请先关闭。

**Q7：手机竖屏时虚拟摄像头画面两侧有黑边 / 竖屏直播怎么设**
控制台「虚拟摄像头 → 输出画面」切到 **竖屏 720×1280**（或 1080×1920）；手机端分辨率上限选「高清 1280」，手机竖屏 1080×1920 会按长边缩放到 720×1280，正好铺满 9:16。竖屏模式下如果手机是横屏拍摄，则画面会上下补黑。

**Q8：延迟高 / 卡顿**
优先用 5GHz Wi-Fi 且电脑用网线；降低分辨率（标清 854）或帧率（15/24）；画质调到 0.65–0.75；关闭占用网络的下载/上传。手机端在推流时会保持屏幕常亮，切到其他 App 后浏览器会暂停页面定时器导致推流暂停（切回自动恢复）。

**Q9：录制文件没有声音 / 怎么用手机麦克风**
2.2.0 起录制会自动合入手机麦克风（见 2.7）：手机页首次打开需允许麦克风权限，底部「麦克风录音」开关保持开启；录制时控制台「录制」卡片应显示「声音：手机麦克风已接入」，结束后显示「上次录制（含声音）」。若显示「等待手机麦克风」：在手机浏览器站点设置里允许麦克风后刷新页面，或关闭再打开「麦克风录音」开关重新授权。注意：**虚拟摄像头只传画面**，会议/直播软件里的声音仍用电脑麦克风；需要手机声音进成片时请用 PhoneCam 的录制功能。

**Q10：端口被占用**
`python run.py --port 9000` 换端口，二维码与地址会自动跟随。

**Q11：多网卡时手机该用哪个地址**
终端会列出全部局域网地址（首选默认出口网卡，其余标注「备用」）；控制台以打开页面时的主机名生成地址。用手机实际能 ping 通电脑的那个 IP。

**Q12：美颜开了但画面没变化 / 手机预览退回原始画面**
① 手机页右上角「美颜」标签是否显示「关闭」；② 浏览器是否支持 WebGL（华为浏览器、Chrome、Edge、Safari 均支持；若 WebGL 初始化失败页面会回退为原始视频预览且滑块不可用，此时查看 `console` 里的 `PhoneCam shader error`）；③ 选「全高清 1920」在竖屏时会被长边限制为 1440×2560，数据量与着色器负载都很大，建议改「高清 1280」；④ 旧版保存的 `data/settings.json` 在 2.0 首次启动时会自动丢弃旧美颜值回到新默认，属预期。

**Q13：开了美颜后帧率下降**
2.0 着色器在默认档（磨皮+匀肤+柔光）每帧约 34 次纹理采样，比 1.x 的 17 次重；主流手机 GPU 在 720p 仍可满帧，中低端机若明显掉帧：把手机端分辨率降到「高清 1280」或「标清 854」、降噪/柔光各降 15–20、画质 0.80；关闭省电模式并插电。

**Q13-1：画面有轻微拖影 / 动作边缘发糊**
降噪是帧间融合，越暗越依赖它；如果快速动作时仍有拖影，把「降噪」降到 25–30 即可，其他参数不受影响。

**Q13-2：新版本画面是不是有点「灰 / 雾」**
柔光会抬高暗部并扩散高光，这是柔和感的来源；嫌雾就把「柔光」降到 10–15、或把「对比度」加到 +5~+10。

**Q14：控制台改了美颜，手机端没反应**
手机与控制台通过服务端同步：确认手机仍显示「推流中」且连接未断；手机端正在拖动某个滑块时，该滑块不会被回包打断，松手后即同步。

**Q15：exe、安装包和浏览器方式怎么选**
- **手机端没有 exe 这一说**（手机不是 Windows）：继续用浏览器打开 `/phone` 是这套方案的核心优势——鸿蒙/Android/iOS 通吃、免安装、免签名、免应用商店审核；2.4.0 起可「添加到桌面」变成 PWA 图标应用（全屏、无地址栏）。若要做成原生 App：**鸿蒙 NEXT 5.x 不能装 APK**，需用 DevEco Studio 做 HAP；Android 的 APK 壳可用 WebView 包同一页面。原生化只在需要后台推流、USB 直连、通话级硬编时才值得，画面链路 2.4.0 已用 WebCodecs 做到硬件 H.264。
- **电脑端建议用安装包 `PhoneCamSetup.exe`**：向导安装、开始菜单/桌面快捷方式、可从系统「应用」卸载；不想安装就用绿色版 `PhoneCam.exe`；源码方式留作开发调试。
- **不再用浏览器打开**：exe 默认以独立桌面应用窗口显示控制台（Edge/Chrome 的 `--app` 模式：无标签页、无地址栏、独立窗口与独立配置目录）。它本质仍是系统 Chromium 内核在渲染界面——这样省掉了一个 100MB+ 的 Electron 打包，也不需要额外依赖；没有装 Edge/Chrome 的机器会自动回退到默认浏览器。若想强制用浏览器：`PhoneCam.exe --no-window`。
- exe / 安装包的硬依赖仍是系统的 **OBS Virtual Camera 驱动**（属于系统软件，不能打进安装包）；录制依赖 `ffmpeg.exe`（exe 同目录或 PATH，或在 PATH 里已有）。

**Q16：控制台窗口提示「无法访问此网站」或白屏**
① 确认 PhoneCam 进程仍在（窗口关闭即退出服务）；② 换端口测试 `PhoneCam.exe --port 9000`；③ 若系统 Edge 被策略禁用，用 `PhoneCam.exe --no-window` 走默认浏览器；④ 防火墙拦截仅影响手机访问，不影响本机 `localhost` 窗口。

**Q18：画面上下颠倒（手机倒置安装）**
在手机底部面板打开「旋转 180°」，或在电脑控制台「画面设置 → 画面旋转」选「旋转 180°」。旋转在手机端渲染时完成，所以手机预览、电脑预览、虚拟摄像头、录制与拍照都是正的；设置会保存，重启后保持。

**Q19：手机上的设置面板挡住画面，不方便看构图**
点面板顶部「收起设置 ▾」，或直接点一下预览画面即可收起（只留底部「设置 ▴」小按钮）；再点画面或小按钮恢复。收起状态会记住，下次打开页面仍保持收起。

**Q20：录制视频保存在哪里？怎么改？**
默认保存在系统「下载」文件夹（`C://Users//<用户名>//Downloads`），文件名 `rec_YYYYMMDD_HHMMSS.mp4`。在电脑控制台「录制」卡片 →「保存目录」里输入新路径（如 `D://直播录像`）点「保存」即可，目录不存在会自动创建；「恢复默认（下载文件夹）」一键还原。设置的路径保存在 `data\settings.json`，重启后保持；手机端无需设置。

**Q17：安装包安装/卸载细节**
- 默认装到 `%LOCALAPPDATA%\Programs\PhoneCam`，不需要管理员权限；安装目录下的 `data\` 保存设置、证书与快照（**录制默认保存在系统「下载」文件夹**，不在安装目录里）。
- 卸载会同时删除安装目录内的 `data\`（含录制与快照），需要保留请先拷走。
- 开机自启（安装时勾选）= 注册表 `HKCU\...\Run\PhoneCam` 运行 `PhoneCam.exe --no-browser`（只跑后台服务，不弹窗口）。

---

## 10. 已知限制（如实说明）

- **不是原生 App**：依赖手机浏览器能力；部分老旧浏览器或微信内置浏览器对 `canvas.toBlob` / Wake Lock / WebGL 支持不完整（已做能力判断，WebGL 不可用时回退为无美颜推流）。
- **真机验证范围**：手机端整条链路（含 WebGL 美颜、竖屏缩放、配置同步）已在真实浏览器 + 假摄像头下端到端验证，且华为鸿蒙已实测可连；但带美颜的 30fps 实机帧率受手机 GPU 影响，本报告未做真机长时压测（正式开播前建议试播 10 分钟）。
- **声音只进录制文件**：虚拟摄像头输出不带音轨（会议/直播软件拾音仍用电脑麦克风）；音频在录制开始时才起录，首次出声约晚 0.2–0.5s；浏览器不支持 MediaRecorder（极老旧机型）或未授权麦克风时成片为无声视频。**无 USB 直连、无多手机同时合成画面**（2.8.0 起支持主/副机双会话与一键切换：最多 2 台同时在线，新接入成为主画面，主会话断开副机自动升主；同一时刻虚拟摄像头/录制只取主会话画面）。
- **虚拟摄像头输出**：固定帧率 30fps，尺寸三选一（1280×720 / 720×1280 / 1080×1920），手机画面等比缩放居中、不足处补黑边；依赖系统已安装 OBS Virtual Camera（或 UnityCapture）驱动，本软件不包含驱动安装包；同一时间只能被一个程序占用（OBS 开着虚拟摄像机时 PhoneCam 无法占用，此时请用 `/live` 浏览器源）。
- **美颜不含几何整形**：瘦脸、窄脸、大眼、鼻翼、下巴、法令纹/黑眼圈局部修正、美妆（口红眼影）与美体（小头长腿）均依赖人脸关键点/人体关键点模型（如 MediaPipe Face Landmarker），本版未引入模型；磨皮/美白/红润基于肤色掩膜，在光线不足或背景与肤色接近时效果会减弱，深色皮肤可能受掩膜误判影响。
- **美颜在手机端计算**：耗手机 GPU/电量，电脑端不承担美颜算力；滤镜为全局色调，不是 LUT 文件。
- **录制帧率**：MP4 按开始录制时测得的实际帧率作为 `-framerate` 写入，若录制期间手机帧率大幅波动，成片时长可能与实际秒数略有偏差。
- **H.264 硬编的适用条件**：手机浏览器需支持 WebCodecs `VideoEncoder`（Android Chrome / Edge / Safari 16.4+；微信内置浏览器与部分国产定制浏览器不支持，自动回退 JPEG）；电脑端需有 ffmpeg；H.264 模式下画面经「手机硬编 → PC 软解 → MJPEG 再编码」两跳，CPU 占用主要在电脑端 ffmpeg（`-threads 2`）；解码失败或编码器报错时该次会话退回 JPEG 且不会自动重试（刷新手机页恢复）；H.264 仅覆盖视频，音频仍走 `PCA1` 独立分片。**真机已确认**：HarmonyOS 7.0（nova，API 26）上通过 ArkWeb 实测 WebCodecs `VideoEncoder` 可用、`codec=h264` 推流成功并进虚拟摄像头；长时压测尚未做。**单手机限制**：电脑端同一时刻只接受一路手机连接，新手机会顶掉旧手机（发 `replaced` 并关闭 4000）；手机微信扫码打开 `/phone` 也会顶掉 App 的会话，且微信内核不支持 WebCodecs，会被动退回 JPEG 链路。
- **PWA 而非原生 App**：鸿蒙 NEXT 5.x 不能安装 APK；「添加到桌面」依赖浏览器的 PWA 支持，桌面图标与浏览器共享证书信任与站点数据，**不会自动发现电脑**（电脑 IP 变化后要重新输入新地址）。
- **品牌图标**：`tools/make_icons.py` 生成，属静态资源；若改了图形需重新生成并重新打包 exe/安装包，旧安装的快捷方式图标要重新安装或手动刷新图标缓存才更新。
- **证书为自签**：每个新手机/浏览器首次都要点一次信任提示（仅手机端 `/phone` 需要 HTTPS；本机桌面窗口走明文 HTTP，无提示）。
- **桌面窗口依赖系统 Chromium 内核**：用 Edge/Chrome 的 `--app` 模式承载控制台界面，不是独立打包的渲染引擎；Windows 11 自带 Edge，Windows 10 若卸载了 Edge 会回退为默认浏览器打开。
- **画面风格**：时域降噪在剧烈运动/频闪光源下可能有极轻微拖影（已用运动自适应权重抑制）；不同手机镜头的白平衡、锐化策略由厂商相机驱动决定，柔光/匀肤可改善但不能保证与 iVCam 逐像素一致（iVCam 走原生相机采集 + 自家管线）。

---

## 11. 扩展点

| 想加的能力 | 改动位置 |
|---|---|
| OBS 接入（已实现 2.3.0） | 后续可扩展：`/live` 页加码率/质量切换、NDI 输出、SRT/RTMP 直推 |
| 音频（已实现 2.2.0） | 后续可扩展：录制同时把手机声音送进虚拟摄像头（需虚拟音频设备如 VB-Cable）、多音轨/增益限制、Opus 直通不转 AAC |
| USB 直连 | 目前是局域网 WS；Windows 可用 `adb reverse tcp:8765 tcp:8765` 把手机 USB 端口映射到电脑，手机访问 `https://localhost:8765/phone` 即可走 USB |
| 瘦脸 / 大眼 / 美妆 | 手机页加载人脸关键点模型（如 MediaPipe Face Landmarker，约 3 MB，可放 `web/vendor/` 由电脑端托管离线加载）→ 关键点驱动 WebGL 网格变形/局部着色（口红、腮红贴图）；参数已预留位置，见 `beauty.py` 预设表 |
| 多手机分屏 | 2.8.0 已实现主/副机双会话与切换（单画面）；`vcam.py` 多路画面拼接合成尚未做 |
| 原生 App 外壳 | 手机页已全部是标准 Web API，可直接包进 WebView/原生壳并复用同一 WS 协议；若要 exe 体验一致，可用 Capacitor/Tauri 打包同一套 HTML + WebGL 美颜 |
| 更低延迟（已实现 2.4.0 硬编 + 2.6.0 直通） | 2.6.0 已实现 H.264 直接解成目标尺寸 RGB24 送虚拟摄像头（省去 JPEG 中间再编码与 PIL 缩放）；后续可扩展：手机端码率/帧间隔自适应、WebCodecs 解码预览；当前 JPEG 链路 720p 局域网 RTT 实测约 8–75 ms，端到端预览延迟通常在 100–250 ms 量级 |
| 手机端原生 App（阶段一已完成并真机验证） | 工程见 `harmony/`（bundle `com.ghz98315.phonecam`，HarmonyOS NEXT / API 26，ArkWeb 壳 + 自签证书放行 + WebCodecs H.264），已在华为 nova `CRS-AL00`（HarmonyOS 7.0.0 / API 26）真机安装验证通过，详见 `harmony/README.md`。阶段二：原生 Camera Kit + WebSocket；阶段三：AVCodec H.264 + AudioCapturer + 美颜（复用本协议 hello/config/stats、JPEG / `PCV1` / `PCA1`）。Android 侧若要 APK 壳可用 WebView 包 `phone.html` 或 Capacitor |

---

## 12. 许可证与参与贡献

- 许可证：**MIT**（见 [LICENSE](LICENSE)）。
- 问题反馈与功能建议：在 GitHub 仓库提 Issue。
- Roadmap（欢迎 PR）：
  - 已完成：H.264 直通虚拟摄像头（2.6.0，PC 端直接解成 RGB24 送 `pyvirtualcam`）、录制 H.264 直存不转码（2.7.0）、手机端原生 **HAP 阶段一** ArkWeb 壳与**阶段二** Camera Kit 原生采集推流（`harmony/`，HarmonyOS 7.0 真机已验证）
  - 手机端原生 **HAP 阶段三**：AudioCapturer 麦克风音频、AVCodec H.264 硬编推流（对齐 PWA 的 H.264 链路）、美颜
  - 手机端自动发现电脑（UDP 广播 / mDNS），免手输 IP
  - 瘦脸 / 大眼等几何美颜（人脸关键点）、多手机分屏
