# PhoneCam 手机端（HarmonyOS NEXT 原生 HAP 工程）

这是 PhoneCam 的鸿蒙手机端工程，与电脑端（仓库根目录）配套使用。电脑端 **不需要任何改动**。

- 包名：`com.ghz98315.phonecam`，应用名：PhoneCam
- 版本：1.0.0（`AppScope/app.json5`）
- SDK：`compatibleSdkVersion` / `targetSdkVersion` 均为 `5.0.0(12)`（HarmonyOS NEXT 5.x 可装）
- 权限：INTERNET、CAMERA、MICROPHONE（后两个为 user_grant，运行时弹窗申请）
- 图标：沿用 2.5.0 品牌图标（`AppScope/resources/base/media/background.png` 等）

## 当前阶段：阶段一「ArkWeb 壳」

`entry/src/main/ets/pages/Index.ets` 目前是一个壳：

1. 首屏输入电脑地址（默认 `192.168.3.2:8765`，只填 IP 会自动补 `:8765`），记忆上次地址
2. 申请相机 / 麦克风权限 → 用 `Web` 组件打开 `https://<电脑地址>/phone`（即现有手机网页）
3. 处理联调必需的三件事：
   - 自签证书：`onSslErrorEventReceive` + `onSslErrorEvent` → `handleConfirm()`
   - 网页申请相机 / 麦克风：`onPermissionRequest` → `grant()`
   - 屏幕常亮：`setWindowKeepScreenOn(true)`；返回键回退网页或回地址页
4. 加载失败时显示错误码，可「重试 / 换个地址」

> 说明：网页里的 H.264 硬编依赖 WebCodecs，ArkWeb 是否支持需真机确认；不支持时手机页会自动退回 JPEG 链路（功能不受影响）。

## 真机验证结果（2026-12-31）

- 设备：华为 nova `CRS-AL00`（序列号 `7ED9K26611049180`），系统 HarmonyOS 7.0.0（`OpenHarmony-7.0.0.130`，API 26），与 DevEco Studio 26.0.1 自带 SDK 匹配
- 签名：DevEco 自动签名成功（凭据在 `~/.ohos/config/`，工程内 `.sign/sign-config.json5`）；安装包 `com.ghz98315.phonecam` 安装并启动成功
- **自签证书 wss 放行**：`onSslErrorEventReceive` → `handleConfirm()` 生效，App 内 Web 页能连上电脑端 `wss://192.168.3.2:8765`
- **WebCodecs 可用**：真机实测 `codec: "h264"`、`h264_ready: true`，H.264 硬编推流成功进入 `OBS Virtual Camera`（1080×1920@30）
- 停止/恢复：PhoneCam 虚拟摄像头与 OBS 虚拟摄像机互相停掉再开启，均能自动恢复
- 待做：长时压测（≥10 分钟开播）、切前后台后 WebCodecs 是否会自动重建（掉回 JPEG 的现象待查）

## 使用注意

- **OBS 与 PhoneCam 不能同时启动虚拟摄像头**：PhoneCam 2.5.1 会在 OBS 停止虚拟摄像机后约 3 秒自动接管 `OBS Virtual Camera`，此时再在 OBS 点「启动虚拟摄像头」会报「启动输出失败」（OBS 日志 `starting virtual-output failed`）。只想在 OBS 里用画面 → 用 OBS「浏览器源」加载 `http://127.0.0.1:8765/live`；要用 OBS 自己的虚拟摄像头 → 先在 PhoneCam 控制台关闭「虚拟摄像头」开关（`--no-vcam` 亦可）再启 OBS。
- **同一时刻只允许一台手机**：电脑端后连的会话会顶掉前一个（发 `replaced`）；用手机微信扫码打开 `/phone` 会顶掉 App 的会话，且微信内核不支持 WebCodecs，会退化成 JPEG 低帧率。验证 App 时不要同时用微信打开网页。
- 手机 App 切到后台/锁屏会暂停推流，回到前台后自动恢复。

## 命令行编译（未签名 HAP）

```bat
cd harmony
build.bat
```

需要安装 DevEco Studio（默认路径 `C:\Program Files\Huawei\DevEco Studio` 或 `D:\Program Files\Huawei\DevEco Studio`，路径不同请改 `build.bat` 第一行）。
产物：`entry/build/default/outputs/default/entry-default-unsigned.hap`。

## 装机运行（需签名，在 DevEco Studio 里操作）

1. 手机开启「开发者选项 → USB 调试」，数据线连电脑，手机弹窗点「允许调试」
2. DevEco Studio → `File → Open` 打开本目录（`D:\github\PhoneCam\harmony`），等待 Sync 完成
3. `File → Project Structure → Signing Configs` → 勾选 **Automatically generate signature**（需登录华为账号），确定
4. 顶部设备选你的手机 → 点 **Run** ▶，首次会装应用并启动
5. 打开后输入电脑地址（或保留默认）→「打开摄像头」→ 系统弹窗允许相机/麦克风

## 目录结构

```
harmony/
├── AppScope/                       # 应用级配置与图标
├── entry/                          # 入口模块（HAP）
│   ├── build-profile.json5
│   ├── hvigorfile.ts
│   ├── oh-package.json5
│   └── src/main/
│       ├── module.json5            # 权限、Ability、页面入口
│       ├── ets/entryability/EntryAbility.ets
│       ├── ets/entrybackupability/EntryBackupAbility.ets
│       ├── ets/pages/Index.ets     # 主页面（当前为 ArkWeb 壳）
│       └── resources/base/...      # 文案、颜色、图标、main_pages
├── build-profile.json5             # 工程级 SDK / 产品配置
├── hvigorfile.ts / oh-package.json5
├── hvigor/hvigor-config.json5
└── build.bat                       # 命令行编译脚本
```

## 后续阶段（Roadmap）

- **阶段二 原生采集**：Camera Kit 预览 + 拍照（ImagePacker 压 JPEG）→ `ws://<电脑IP>:8765/ws?role=phone` 发整帧二进制（电脑端同端口支持明文 WebSocket，原生端不用处理自签证书）；协议见根目录 `README.md` 第 7 节
- **阶段三 原生硬编**：AVCodec VideoEncoder（surface 模式）输出 H.264 → AVCC 转 Annex-B → `PCV1` 分片；AudioCapturer + AAC → `PCA1` 分片；美颜着色器移植到 OpenGL ES
- 其他：扫码获取电脑地址（Scan Kit）、自动发现（UDP 广播）
