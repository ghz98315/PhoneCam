import { router, window } from '@kit.ArkUI';
import { abilityAccessCtrl, common } from '@kit.AbilityKit';
import { camera } from '@kit.CameraKit';
import { image } from '@kit.ImageKit';
import { webSocket } from '@kit.NetworkKit';
import { audio } from '@kit.AudioKit';
import { BusinessError } from '@kit.BasicServicesKit';
import { hilog } from '@kit.PerformanceAnalysisKit';

const TAG = 'PhoneCamNative';
const DOMAIN = 0x0000;

interface RouterParam {
  server?: string;
}

/** 原生采集模式（阶段二实验版）：
 *  Camera Kit 预览 → ImageReceiver 收 JPEG → 统一转竖屏 → 明文 ws:// 推给电脑。
 *  协议与 web/phone.html 一致：整帧 JPEG 二进制 + hello/stats/pong/hb 文本。 */
@Entry
@Component
struct NativePage {
  @State server: string = '192.168.3.2:8765';
  @State phase: string = 'idle';       // idle | starting | running | error | stopped
  @State statusText: string = '未启动';
  @State statFrames: number = 0;
  @State statFps: number = 0;
  @State statKbps: number = 0;
  @State errText: string = '';
  @State recordingAudio: boolean = false;
  @State facingBack: boolean = true;   // true=后置 / false=前置
  @State switching: boolean = false;   // 相机切换中
  @State previewPm: image.PixelMap | null = null; // 本机缩略预览（复用推流 JPEG）

  private ws: webSocket.WebSocket | null = null;
  private hbTimer: number = -1;
  private wsOpen: boolean = false;
  private receiver: image.ImageReceiver | null = null;
  private camInput: camera.CameraInput | null = null;
  private previewOut: camera.PreviewOutput | null = null;
  private session: camera.CaptureSession | null = null;

  // 运行参数（config 下发可变）
  private fps: number = 30;
  private quality: number = 86;
  private rotate180: boolean = false;
  private maxWidth: number = 1280;
  private mirror: boolean = false;      // 电脑端 vcam 统一处理，仅记录
  // 统计
  private framesTotal: number = 0;
  private framesDropped: number = 0;
  private encoding: boolean = false;   // 单飞门：同一 packer 并发 packToData 会破坏 jpeg 状态（SIGSEGV）
  private bytesSent: number = 0;
  private lastSendMs: number = 0;
  private lastStatMs: number = 0;
  private statFpsAcc: number = 0;
  private statKbpsAcc: number = 0;
  private lastHbMs: number = 0;
  private wsRetries: number = 0;
  private reconnectTimer: number = -1;
  private audioCap: audio.AudioCapturer | null = null;
  private recording: boolean = false;
  private framesSent: number = 0;
  private loopReads: number = 0;
  private loopRejects: number = 0;
  private lastDiagMs: number = 0;
  private frameW: number = 0;
  private frameH: number = 0;
  private frameNV21: boolean = false;
  private sensorW: number = 0;
  private sensorH: number = 0;
  private stopped: boolean = true;
  private packer: image.ImagePacker | null = null;
  private loopGen: number = 0;         // 收帧循环代数：切相机时作废旧循环，防止双循环并发
  private previewBusy: boolean = false;
  private lastPreviewMs: number = 0;
  // 实验分支：原生端美颜参数（由电脑端 config.beauty 下发）
  private beautyOn: boolean = true;
  private beautySmooth: number = 30;
  private beautyWhiten: number = 16;
  private beautyBright: number = 0;

  aboutToAppear(): void {
    const ov = AppStorage.get<string>('overrideServer');
    if (ov && ov.length > 0) {
      this.server = ov;
    } else {
      const p = router.getParams() as RouterParam;
      if (p && p.server && p.server.length > 0) {
        this.server = p.server;
      }
    }
    this.keepScreenOn();
  }

  aboutToDisappear(): void {
    this.stopAll();
  }

  private keepScreenOn(): void {
    const ctx = this.hostCtx();
    if (!ctx) {
      return;
    }
    window.getLastWindow(ctx).then((w: window.Window) => {
      w.setWindowKeepScreenOn(true);
    }).catch(() => {
    });
  }

  // ---------- 启动 / 停止 ----------

  private start(): void {
    if (this.phase === 'starting' || this.phase === 'running') {
      return;
    }
    this.phase = 'starting';
    this.statusText = '启动中…';
    this.errText = '';
    this.stopped = false;
    if (this.hbTimer < 0) {
      this.hbTimer = setInterval(() => {
        this.hbTick();
      }, 1500);
    }
    this.requestPerms().then(() => {
      this.openCamera().then(() => {
        this.connectWs();
      }).catch((e: BusinessError | Error) => {
        this.fail('相机启动失败：' + this.errMsg(e));
      });
    });
  }

  private hostCtx(): common.UIAbilityContext {
    return this.getUIContext().getHostContext() as common.UIAbilityContext;
  }

  private requestPerms(): Promise<void> {
    return new Promise((resolve) => {
      const ctx = this.hostCtx();
      if (!ctx) {
        resolve();
        return;
      }
      try {
        const at = abilityAccessCtrl.createAtManager();
        at.requestPermissionsFromUser(ctx, ['ohos.permission.CAMERA', 'ohos.permission.MICROPHONE']).then(() => {
          resolve(); // 未授权时 openCamera 会报错并呈现
        }).catch(() => {
          resolve();
        });
      } catch (e) {
        resolve();
      }
    });
  }

  private openCamera(): Promise<void> {
    return new Promise<void>((resolve, reject) => {
      const ctx = this.hostCtx();
      if (!ctx) {
        reject(new Error('no context'));
        return;
      }
      const cm = camera.getCameraManager(ctx);
      const devices = cm.getSupportedCameras();
      if (devices.length === 0) {
        reject(new Error('没有可用相机'));
        return;
      }
      // 按当前朝向选择：后置/前置优先；没有该朝向时退回任意内置设备，再退回第一个设备
      const want = this.facingBack ? camera.CameraPosition.CAMERA_POSITION_BACK
        : camera.CameraPosition.CAMERA_POSITION_FRONT;
      let dev: camera.CameraDevice | null = null;
      for (let i = 0; i < devices.length; i++) {
        if (devices[i].connectionType === camera.ConnectionType.CAMERA_CONNECTION_BUILT_IN
          && devices[i].cameraPosition === want) {
          dev = devices[i];
          break;
        }
      }
      if (dev === null) {
        for (let i = 0; i < devices.length; i++) {
          if (devices[i].connectionType === camera.ConnectionType.CAMERA_CONNECTION_BUILT_IN) {
            dev = devices[i];
            break;
          }
        }
      }
      if (dev === null) {
        dev = devices[0];
      }
      const cap = cm.getSupportedOutputCapability(dev, camera.SceneMode.NORMAL_PHOTO);
      const profiles = cap.previewProfiles;
      if (profiles.length === 0) {
        reject(new Error('相机没有可用预览格式'));
        return;
      }
      // 优先 JPEG 输出格式；该机型不支持时退回 NV21，再由 ArkTS 转 JPEG
      let best: camera.Profile | null = null;
      let bestDiff = Number.MAX_SAFE_INTEGER;
      let useNV21 = true;
      for (let i = 0; i < profiles.length; i++) {
        if (profiles[i].format === camera.CameraFormat.CAMERA_FORMAT_JPEG) {
          const diff = Math.abs(profiles[i].size.width - this.maxWidth);
          if (diff < bestDiff) {
            bestDiff = diff;
            best = profiles[i];
            useNV21 = false;
          }
        }
      }
      if (best === null) {
        useNV21 = true;
        for (let i = 0; i < profiles.length; i++) {
          if (profiles[i].format !== camera.CameraFormat.CAMERA_FORMAT_YUV_420_SP) {
            continue;
          }
          const diff = Math.abs(profiles[i].size.width - this.maxWidth);
          if (diff < bestDiff) {
            bestDiff = diff;
            best = profiles[i];
          }
        }
        if (best === null) {
          reject(new Error('相机预览不支持 JPEG/NV21 输出'));
          return;
        }
      }
      this.frameNV21 = useNV21;
      // ImageReceiver 尺寸：预览输出为横帧，收帧后旋转成竖屏
      // 格式参数按官方新重载只支持 ImageFormat 枚举（JPEG=2000），且不影响实际接收内容
      const rw = best.size.width;
      const rh = best.size.height;
      const recv = image.createImageReceiver({ 'width': rw, 'height': rh }, image.ImageFormat.JPEG, 4);
      this.receiver = recv;
      recv.getReceivingSurfaceId().then((sid: string) => {
        this.statusText = '步骤2：创建相机输入';
        const input = cm.createCameraInput(dev);
        this.camInput = input;
        input.open().then(() => {
          this.statusText = '步骤3：创建预览输出';
          const out = cm.createPreviewOutput(best, sid);
          this.previewOut = out;
          this.statusText = '步骤4：创建会话';
          const ses = cm.createCaptureSession();
          this.session = ses;
          ses.beginConfig();
          ses.addInput(input);
          ses.addOutput(out);
          this.statusText = '步骤5：提交配置';
          ses.commitConfig().then(() => {
            this.statusText = '步骤6：启动会话';
            ses.start().then(() => {
              // 画面尺寸：竖屏 = 旋转 90°
              this.sensorW = rw;
              this.sensorH = rh;
              this.frameW = rh;
              this.frameH = rw;
              this.packer = image.createImagePacker();
              this.hello();
              // 独立串行收帧循环（见 startCaptureLoop），不使用 imageArrival 回调
              this.startCaptureLoop();
              this.phase = 'running';
              this.statusText = '已连接 · ' + (this.facingBack ? '后置' : '前置') +
                ' · 竖屏 ' + this.frameW + '×' + this.frameH;
              resolve();
            }).catch((e: BusinessError) => {
              reject(e);
            });
          }).catch((e: BusinessError) => {
            reject(e);
          });
        }).catch((e: BusinessError) => {
          reject(e);
        });
      }).catch((e: BusinessError) => {
        reject(e);
      });
    });
  }

  private stopAll(): void {
    if (this.stopped) {
      return;
    }
    this.stopped = true;
    this.wsOpen = false;
    this.clearPreview();
    this.stopAudio();
    if (this.hbTimer >= 0) {
      clearInterval(this.hbTimer);
      this.hbTimer = -1;
    }
    if (this.reconnectTimer >= 0) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = -1;
    }
    try {
      if (this.session) {
        this.session.stop();
        this.session.release();
      }
    } catch (e) {
    }
    try {
      if (this.previewOut) {
        this.previewOut.release();
      }
    } catch (e) {
    }
    try {
      if (this.camInput) {
        this.camInput.close();
      }
    } catch (e) {
    }
    try {
      if (this.receiver) {
        this.receiver.release();
      }
    } catch (e) {
    }
    try {
      if (this.ws) {
        this.ws.close();
      }
    } catch (e) {
    }
    this.session = null;
    this.previewOut = null;
    this.camInput = null;
    this.receiver = null;
    this.ws = null;
    this.packer = null;
    if (this.phase !== 'error') {
      this.phase = 'stopped';
      this.statusText = '已停止';
    }
  }

  /** 仅停相机管线（会话/输出/输入/收帧器），WebSocket 与心跳保持不动 */
  private stopCameraOnly(): void {
    this.loopGen += 1;               // 作废旧收帧循环
    this.clearPreview();
    const recv = this.receiver;
    this.receiver = null;
    this.packer = null;
    this.encoding = false;
    this.lastSendMs = 0;
    try {
      if (this.session) {
        this.session.stop();
        this.session.release();
      }
    } catch (e) {
    }
    try {
      if (this.previewOut) {
        this.previewOut.release();
      }
    } catch (e) {
    }
    try {
      if (this.camInput) {
        this.camInput.close();
      }
    } catch (e) {
    }
    try {
      if (recv) {
        recv.release();
      }
    } catch (e) {
    }
    this.session = null;
    this.previewOut = null;
    this.camInput = null;
  }

  /** 翻转前后摄像头：重建相机管线，WebSocket 连接保持不断 */
  private switchCamera(): void {
    if (this.phase !== 'running' || this.switching) {
      return;
    }
    this.switching = true;
    this.statusText = '正在切换摄像头…';
    this.stopCameraOnly();
    this.facingBack = !this.facingBack;
    this.openCamera().then(() => {
      this.switching = false;
      this.statusText = '已连接 · ' + (this.facingBack ? '后置' : '前置') +
        ' · 竖屏 ' + this.frameW + '×' + this.frameH;
    }).catch((e: BusinessError | Error) => {
      this.switching = false;
      this.fail('切换摄像头失败：' + this.errMsg(e));
    });
  }

  // ---------- WebSocket ----------

  private connectWs(): void {
    const url = 'ws://' + this.server + '/ws?role=phone&name=' + encodeURIComponent('鸿蒙原生');
    const w = webSocket.createWebSocket();
    this.ws = w;
    w.on('open', () => {
      this.wsOpen = true;
      this.wsRetries = 0;
      hilog.info(DOMAIN, TAG, 'ws open');
      this.hello();
      if (this.framesSent > 0) {
        this.sendText(JSON.stringify({ 'type': 'stats', 'fps': this.statFps, 'kbps': this.statKbps,
          'drop': 0, 'w': this.frameW, 'h': this.frameH, 'device': 'harmony' }));
      }
    });
    w.on('message', (_err: BusinessError, value: string | ArrayBuffer) => {
      if (typeof value === 'string') {
        this.onText(value);
      }
    });
    w.on('close', () => {
      this.wsOpen = false;
      this.scheduleReconnect('连接已断开（电脑端关闭或被替换）');
    });
    w.on('error', () => {
      this.wsOpen = false;
      this.scheduleReconnect('WebSocket 错误：无法连接 ' + this.server);
    });
    w.connect(url).then(() => {
      hilog.info(DOMAIN, TAG, 'connect ok');
    }).catch((e: BusinessError) => {
      this.wsOpen = false;
      this.scheduleReconnect('连接失败：' + this.errMsg(e));
    });
  }

  /** 断线自动重连：每 2s 重试，连续 5 次失败才进入错误态（采集管线保持运行） */
  private scheduleReconnect(lastErr: string): void {
    if (this.stopped || this.reconnectTimer >= 0) {
      return;
    }
    this.wsRetries += 1;
    if (this.wsRetries > 5) {
      this.fail(lastErr);
      return;
    }
    hilog.warn(DOMAIN, TAG, 'ws lost, retry %{public}d/5', this.wsRetries);
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = -1;
      if (!this.stopped && !this.wsOpen) {
        this.connectWs();
      }
    }, 2000);
  }

  private onText(text: string): void {
    let msg: Record<string, string> | null = null;
    try {
      msg = JSON.parse(text) as Record<string, string>;
    } catch (e) {
      return;
    }
    if (!msg) {
      return;
    }
    const t = msg['type'];
    if (t === 'ping') {
      this.sendText(JSON.stringify({ 'type': 'pong', 't': msg['t'] }));
    } else if (t === 'config') {
      const fpsN = Number(msg['fps']);
      if (Number.isFinite(fpsN)) {
        this.fps = Math.min(60, Math.max(5, Math.round(fpsN)));
      }
      const qN = Number(msg['quality']);
      if (Number.isFinite(qN)) {
        this.quality = Math.min(95, Math.max(55, Math.round(qN * 100)));
      }
      if (msg['rotate'] !== undefined) {
        this.rotate180 = Number(msg['rotate']) === 180;
      }
      const mwN = Number(msg['max_width']);
      if (Number.isFinite(mwN) && mwN >= 320) {
        this.maxWidth = Math.round(mwN);
      }
      if (msg['mirror'] !== undefined) {
        this.mirror = msg['mirror'] === 'true';
      }
      // 实验分支：解析电脑端美颜配置
      try {
        const raw = JSON.parse(text) as Record<string, Object>;
        const b = raw['beauty'] as Record<string, Object>;
        if (b) {
          if (b['on'] !== undefined) {
            this.beautyOn = String(b['on']) === 'true';
          }
          if (b['smooth'] !== undefined) {
            this.beautySmooth = Number(b['smooth']);
          }
          if (b['whiten'] !== undefined) {
            this.beautyWhiten = Number(b['whiten']);
          }
          if (b['brightness'] !== undefined) {
            this.beautyBright = Number(b['brightness']);
          }
        }
      } catch (e) {
      }
    } else if (t === 'record') {
      // 录制开关：true → 启动麦克风 PCM 上传（PCA1+0x01）；false → 停止
      const on = String(msg['on']) === 'true';
      if (on && !this.recording) {
        this.startAudio();
      } else if (!on && this.recording) {
        this.stopAudio();
      }
    } else if (t === 'switch_camera') {
      this.switchCamera();
    } else if (t === 'replaced') {
      this.fail('已被另一部手机替换');
    } else if (t === 'bye') {
      this.fail('电脑端服务已退出');
    }
  }

  // ---------- 帧处理 ----------

  /**
   * 独立串行收帧循环：读帧 → 拷贝 → 立即 release → 转码发送（异步）→ 读下一帧。
   * 任何时刻只有一张 Image 在手；不依赖固件对未读帧的自动丢弃（该路径不归还 buffer，
   * 会导致约 2 秒后预览 Surface 缓冲池耗尽、相机停摆）。
   */
  private startCaptureLoop(): void {
    const gen = ++this.loopGen;
    const tick = (): void => {
      // 循环存活只依赖相机会话（stopped/receiver/代数），与 wsOpen 解耦：
      // openCamera 先于 connectWs 完成，若在 wsOpen 时退出，循环会在首帧前死亡
      if (this.stopped || !this.receiver || gen !== this.loopGen) {
        return;
      }
      this.receiver.readLatestImage().then((img: image.Image) => {
        if (this.stopped || !this.receiver || gen !== this.loopGen) {
          img.release().catch(() => {
          });
          return;
        }
        this.loopReads += 1;
        this.snapshotAndRelease(img).then(() => {
          tick();
        });
      }).catch(() => {
        // 队列暂时为空或瞬时错误：稍后重试（readLatestImage 不会阻塞等待）
        this.loopRejects += 1;
        if (!this.stopped && this.receiver && gen === this.loopGen) {
          setTimeout(tick, 20);
        }
      });
    };
    tick();
  }

  /**
   * 转换相机帧为 PixelMap 并归还 buffer；旋转/编码/发送在 release 后异步进行。
   * buffer 生命周期覆盖整个异步转换（不用私有拷贝、不提前 release——
   * 两者均触发系统图像库 SIGSEGV）。
   */
  private snapshotAndRelease(img: image.Image): Promise<void> {
    return img.getComponent(image.ComponentType.JPEG).then((comp: image.Component) => {
      const buf = comp.byteBuffer;
      const w = this.sensorW;
      const h = this.sensorH;
      if (!buf || buf.byteLength === 0 || w === 0 || h === 0) {
        this.framesDropped += 1;
        return img.release().catch(() => {
        });
      }
      const stride = comp.rowStride;
      const head = new Uint8Array(buf, 0, 2);
      const opts: image.InitializationOptions = {
        'size': { 'width': w, 'height': h },
        'srcPixelFormat': image.PixelMapFormat.NV21,
        'editable': true
      };
      let pmPromise: Promise<image.PixelMap>;
      let jpegSrc: image.ImageSource | null = null;
      if (head[0] === 0xFF && head[1] === 0xD8) {
        // 实际是 JPEG：由 ImageSource 解码
        jpegSrc = image.createImageSource(buf);
        pmPromise = jpegSrc.createPixelMap();
      } else if (stride === w) {
        pmPromise = image.createPixelMap(buf, opts);
      } else {
        // stride 不一致：按官方指南逐行拷出有效数据
        const copy = new Uint8Array(w * h * 3 / 2);
        const src = new Uint8Array(buf);
        for (let j = 0; j < h * 3 / 2; j++) {
          copy.set(src.subarray(j * stride, j * stride + w), j * w);
        }
        pmPromise = image.createPixelMap(copy.buffer as Object as ArrayBuffer, opts);
      }
      return pmPromise.then((pm: image.PixelMap) => {
        // 转换完成后再归还相机 buffer
        return img.release().catch(() => {
        }).then(() => {
          if (jpegSrc) {
            jpegSrc.release();
          }
          this.rotatePackSend(pm);
        });
      }).catch(() => {
        this.framesDropped += 1;
        if (jpegSrc) {
          jpegSrc.release();
        }
        return img.release().catch(() => {
        });
      });
    }).catch(() => {
      this.framesDropped += 1;
      return img.release().catch(() => {
      });
    });
  }

  /** 实验分支：1/4 降采样盒式模糊磨皮 + 提亮/美白，在旋转后、JPEG 编码前执行 */
  private applyBeauty(pm: image.PixelMap): void {
    if (!this.beautyOn) {
      return;
    }
    const a = Math.min(100, Math.max(0, this.beautySmooth)) / 100;
    const wAmt = Math.min(100, Math.max(0, this.beautyWhiten)) / 100;
    const bAmt = Math.min(50, Math.max(-50, this.beautyBright)) * 0.6;
    if (a < 0.02 && wAmt < 0.02 && Math.abs(bAmt) < 1) {
      return;
    }
    try {
      const info = pm.getImageInfoSync();
      const w = info.size.width;
      const h = info.size.height;
      if (info.pixelFormat !== image.PixelMapFormat.RGBA_8888 &&
        info.pixelFormat !== image.PixelMapFormat.BGRA_8888) {
        return;
      }
      const n = w * h;
      const buf = new ArrayBuffer(n * 4);
      pm.readPixelsToBufferSync(buf);
      const src = new Uint8Array(buf);
      const dst = new Uint8Array(n * 4);

      const dw = Math.max(2, Math.floor(w / 4));
      const dh = Math.max(2, Math.floor(h / 4));
      const sz = dw * dh;
      const blur = new Float32Array(sz * 3);
      const tmp = new Float32Array(sz * 3);
      for (let y = 0; y < dh; y++) {
        const sy = Math.min(h - 1, y * 4 + 2);
        for (let x = 0; x < dw; x++) {
          const sx = Math.min(w - 1, x * 4 + 2);
          const si = (sy * w + sx) * 4;
          const di = (y * dw + x) * 3;
          blur[di] = src[si];
          blur[di + 1] = src[si + 1];
          blur[di + 2] = src[si + 2];
        }
      }
      // 两轮 1D 分离盒式模糊（水平 + 垂直），近似高斯
      for (let pass = 0; pass < 2; pass++) {
        for (let y = 0; y < dh; y++) {
          for (let x = 0; x < dw; x++) {
            let r = 0;
            let g = 0;
            let b = 0;
            let c = 0;
            for (let k = -1; k <= 1; k++) {
              const xx = x + k;
              if (xx < 0 || xx >= dw) {
                continue;
              }
              const i = (y * dw + xx) * 3;
              r += blur[i];
              g += blur[i + 1];
              b += blur[i + 2];
              c++;
            }
            const o = (y * dw + x) * 3;
            tmp[o] = r / c;
            tmp[o + 1] = g / c;
            tmp[o + 2] = b / c;
          }
        }
        for (let y = 0; y < dh; y++) {
          for (let x = 0; x < dw; x++) {
            let r = 0;
            let g = 0;
            let b = 0;
            let c = 0;
            for (let k = -1; k <= 1; k++) {
              const yy = y + k;
              if (yy < 0 || yy >= dh) {
                continue;
              }
              const i = (yy * dw + x) * 3;
              r += tmp[i];
              g += tmp[i + 1];
              b += tmp[i + 2];
              c++;
            }
            const o = (y * dw + x) * 3;
            blur[o] = r / c;
            blur[o + 1] = g / c;
            blur[o + 2] = b / c;
          }
        }
      }
      // 双线性上采样混合 + 美白/提亮
      const mix = a * 0.65;
      for (let y = 0; y < h; y++) {
        const fy = (y + 0.5) / 4 - 0.5;
        let y0 = Math.floor(fy);
        if (y0 < 0) {
          y0 = 0;
        }
        if (y0 >= dh - 1) {
          y0 = dh - 2;
        }
        const ty = Math.max(0, Math.min(1, fy - y0));
        for (let x = 0; x < w; x++) {
          const fx = (x + 0.5) / 4 - 0.5;
          let x0 = Math.floor(fx);
          if (x0 < 0) {
            x0 = 0;
          }
          if (x0 >= dw - 1) {
            x0 = dw - 2;
          }
          const tx = Math.max(0, Math.min(1, fx - x0));
          const i00 = (y0 * dw + x0) * 3;
          const i10 = i00 + 3;
          const i01 = i00 + dw * 3;
          const i11 = i01 + 3;
          const w00 = (1 - tx) * (1 - ty);
          const w10 = tx * (1 - ty);
          const w01 = (1 - tx) * ty;
          const w11 = tx * ty;
          const si = (y * w + x) * 4;
          for (let ch = 0; ch < 3; ch++) {
            const sm = blur[i00 + ch] * w00 + blur[i10 + ch] * w10 +
              blur[i01 + ch] * w01 + blur[i11 + ch] * w11;
            let v = src[si + ch] * (1 - mix) + sm * mix;
            v = v + (255 - v) * wAmt * 0.25 + bAmt;
            dst[si + ch] = v < 0 ? 0 : (v > 255 ? 255 : v);
          }
          dst[si + 3] = src[si + 3];
        }
      }
      pm.writeAllPixelsFromBufferSync(dst.buffer as ArrayBuffer);
    } catch (e) {
      hilog.warn(DOMAIN, TAG, 'beauty fail');
    }
  }

  /** 旋转（90°+可选180°）并编码发送；节流 + 编码单飞（并发 packToData 会导致系统库崩溃） */
  private rotatePackSend(pm: image.PixelMap): void {
    const now = Date.now();
    const interval = Math.round(1000 / this.fps);
    if (this.lastSendMs > 0 && now - this.lastSendMs < interval - 3) {
      pm.release();
      this.framesDropped += 1;
      return;
    }
    if (this.encoding) {
      pm.release();
      this.framesDropped += 1;
      return;
    }
    if (!this.packer) {
      pm.release();
      return;
    }
    this.encoding = true;
    const rot = 90 + (this.rotate180 ? 180 : 0);
    pm.rotate(rot).then(() => {
      if (!this.packer) {
        pm.release();
        this.encoding = false;
        return;
      }
      this.applyBeauty(pm);
      this.packer.packToData(pm, { 'format': 'image/jpeg', 'quality': this.quality }).then((out: ArrayBuffer) => {
        pm.release();
        this.encoding = false;
        if (this.stopped || !this.wsOpen) {
          return;
        }
        this.lastSendMs = Date.now();
        this.framesSent += 1;
        this.framesTotal += 1;
        this.bytesSent += out.byteLength;
        this.ws!.send(out).catch(() => {
          this.wsOpen = false;
        });
        this.updatePreview(out);
        this.maybeStats();
      }).catch((e: BusinessError) => {
        pm.release();
        this.encoding = false;
        this.framesDropped += 1;
        hilog.warn(DOMAIN, TAG, 'pack fail %{public}s', this.errMsg(e));
      });
    }).catch((e: BusinessError) => {
      pm.release();
      this.encoding = false;
      this.framesDropped += 1;
      hilog.warn(DOMAIN, TAG, 'rotate fail %{public}s', this.errMsg(e));
    });
  }

  /** 复用已编码的 JPEG 帧生成手机端缩略预览，不新增相机输出、不影响推流稳定性 */
  private updatePreview(jpeg: ArrayBuffer): void {
    const now = Date.now();
    if (this.stopped || this.previewBusy || now - this.lastPreviewMs < 350) {
      return;
    }
    this.previewBusy = true;
    this.lastPreviewMs = now;
    try {
      const copy = new Uint8Array(jpeg.byteLength);
      copy.set(new Uint8Array(jpeg));
      const src = image.createImageSource(copy.buffer as ArrayBuffer);
      const opts: image.DecodingOptions = { 'desiredSize': { 'width': 180, 'height': 320 } };
      src.createPixelMap(opts).then((pm: image.PixelMap) => {
        src.release();
        const old = this.previewPm;
        this.previewPm = pm;
        this.previewBusy = false;
        if (old) {
          old.release().catch(() => {
          });
        }
      }).catch(() => {
        src.release();
        this.previewBusy = false;
      });
    } catch (e) {
      this.previewBusy = false;
    }
  }

  private clearPreview(): void {
    const old = this.previewPm;
    this.previewPm = null;
    if (old) {
      old.release().catch(() => {
      });
    }
    this.previewBusy = false;
  }

  /** 启动麦克风采集：48kHz/16bit/单声道 PCM → PCA1+0x01 分片上传（电脑端合成 WAV） */
  private startAudio(): void {
    if (this.audioCap !== null || !this.wsOpen) {
      return;
    }
    const streamInfo: audio.AudioStreamInfo = {
      samplingRate: audio.AudioSamplingRate.SAMPLE_RATE_48000,
      channels: audio.AudioChannel.CHANNEL_1,
      sampleFormat: audio.AudioSampleFormat.SAMPLE_FORMAT_S16LE,
      encodingType: audio.AudioEncodingType.ENCODING_TYPE_RAW
    };
    const capInfo: audio.AudioCapturerInfo = {
      source: audio.SourceType.SOURCE_TYPE_MIC,
      capturerFlags: 0
    };
    const opts: audio.AudioCapturerOptions = {
      streamInfo: streamInfo,
      capturerInfo: capInfo
    };
    audio.createAudioCapturer(opts).then((cap: audio.AudioCapturer) => {
      this.audioCap = cap;
      cap.on('readData', (buffer: ArrayBuffer) => {
        if (!this.recording || !this.wsOpen || !this.ws) {
          return;
        }
        // PCA1 + 0x01（PCM 标志）+ 裸 PCM 数据
        const merged = new Uint8Array(5 + buffer.byteLength);
        merged[0] = 0x50; // P
        merged[1] = 0x43; // C
        merged[2] = 0x41; // A
        merged[3] = 0x31; // 1
        merged[4] = 0x01;
        merged.set(new Uint8Array(buffer), 5);
        this.ws.send(merged.buffer as Object as ArrayBuffer).catch(() => {
          this.wsOpen = false;
        });
        this.bytesSent += buffer.byteLength;
      });
      cap.start().then(() => {
        this.recording = true;
        this.recordingAudio = true;
        hilog.info(DOMAIN, TAG, 'audio cap start');
        this.statusText = '运行中 · 麦克风录音中';
      }).catch((e: BusinessError) => {
        hilog.warn(DOMAIN, TAG, 'audio start fail %{public}s', this.errMsg(e));
        this.releaseAudio(cap);
      });
    }).catch((e: BusinessError) => {
      hilog.warn(DOMAIN, TAG, 'createAudioCapturer fail %{public}s', this.errMsg(e));
    });
  }

  private stopAudio(): void {
    const cap = this.audioCap;
    this.audioCap = null;
    this.recording = false;
    this.recordingAudio = false;
    if (cap === null) {
      return;
    }
    cap.stop().then(() => {
      this.releaseAudio(cap);
    }).catch(() => {
      this.releaseAudio(cap);
    });
    if (this.wsOpen) {
      this.statusText = '运行中';
    }
  }

  private releaseAudio(cap: audio.AudioCapturer): void {
    cap.release().catch(() => {
    });
  }

  private maybeStats(): void {    const now = Date.now();
    if (this.lastStatMs === 0) {
      this.lastStatMs = now;
      this.statFpsAcc = 0;
      this.statKbpsAcc = 0;
      return;
    }
    const dt = now - this.lastStatMs;
    if (dt < 1000) {
      return;
    }
    const fps = Math.round(this.framesTotal * 1000 / dt * 100) / 100;
    const kbps = Math.round(this.bytesSent * 8 / dt / 1000 * 10) / 10;
    this.lastStatMs = now;
    this.framesTotal = 0;
    this.bytesSent = 0;
    this.statFps = fps;
    this.statKbps = kbps;
    this.statFrames += Math.round(fps);
    this.statusText = '已连接 · ' + (this.facingBack ? '后置' : '前置') +
      ' · 竖屏 ' + this.frameW + '×' + this.frameH +
      (this.rotate180 ? ' · 旋转180°' : '') +
      (this.beautyOn ? ' · 美颜' + Math.round(this.beautySmooth) + '/' + Math.round(this.beautyWhiten) : ' · 美颜关');
    this.sendText(JSON.stringify({
      'type': 'stats', 'fps': fps, 'kbps': kbps, 'drop': this.framesDropped,
      'w': this.frameW, 'h': this.frameH, 'device': 'harmony'
    }));
    this.framesDropped = 0;
  }

  private hbTick(): void {
    // 每 3 秒输出一次收帧诊断（替代逐帧日志）
    const now = Date.now();
    if (now - this.lastDiagMs > 3000 && (this.loopReads > 0 || this.loopRejects > 0)) {
      this.lastDiagMs = now;
      hilog.info(DOMAIN, TAG, 'diag reads=%{public}d rejects=%{public}d sent=%{public}d drop=%{public}d',
        this.loopReads, this.loopRejects, this.framesSent, this.framesDropped);
    }
    // 推流停止超过 2.5s 时发心跳，让电脑端知道手机还在线
    if (this.wsOpen && !this.stopped && this.lastSendMs > 0 && Date.now() - this.lastSendMs > 2500) {
      const now = Date.now();
      if (now - this.lastHbMs > 1500) {
        this.lastHbMs = now;
        this.sendText(JSON.stringify({ 'type': 'hb' }));
      }
    }
  }

  // ---------- 发送与界面 ----------

  private sendText(text: string): void {
    if (!this.ws || !this.wsOpen) {
      return;
    }
    this.ws.send(text).catch(() => {
      this.wsOpen = false;
    });
  }

  private hello(): void {
    this.sendText(JSON.stringify({
      'type': 'hello', 'name': '鸿蒙原生', 'device': 'harmony',
      'w': this.frameW, 'h': this.frameH, 'fps': this.fps
    }));
  }

  private fail(msg: string): void {
    this.phase = 'error';
    this.errText = msg;
    this.statusText = '已断开';
    this.stopAll();
    this.phase = 'error';
    this.errText = msg;
  }

  private errMsg(e: BusinessError | Error): string {
    const be = e as BusinessError;
    let s = be.message;
    if (be.code !== undefined && be.code !== 0) {
      s = s + ' (code ' + be.code + ')';
    }
    if (be.stack && be.stack.length > 0) {
      const lines = be.stack.split('\n');
      if (lines.length > 1) {
        s = s + ' @' + lines[1].trim().substring(0, 120);
      }
    }
    return s;
  }

  private back(): void {
    this.stopAll();
    router.back();
  }

  build() {
    Column() {
      Text('原生模式')
        .fontSize(22)
        .fontWeight(FontWeight.Bold)
        .fontColor('#F8FAFC')
        .margin({ top: 40 })
      Text(this.server + ' · 明文 ws · JPEG 帧推流')
        .fontSize(13)
        .fontColor('#94A3B8')
        .margin({ top: 6 })

      Column() {
        Text(this.statusText)
          .fontSize(17)
          .fontColor(this.phase === 'running' ? '#34D399' : '#E2E8F0')
          .width('100%')
        if (this.phase === 'running') {
          Text('发送 ' + this.statFps.toFixed(1) + ' fps · ' + this.statKbps.toFixed(1) + ' kbps')
            .fontSize(14)
            .fontColor('#CBD5E1')
            .margin({ top: 8 })
          Text('说明：本机为缩略预览，完整画面请看电脑端；画质/帧率/旋转/镜像在电脑端调整')
            .fontSize(12)
            .fontColor('#64748B')
            .margin({ top: 10 })
        }
        if (this.phase === 'error') {
          Text(this.errText)
            .fontSize(14)
            .fontColor('#FCA5A5')
            .margin({ top: 10 })
            .width('100%')
        }
      }
      .width('100%')
      .padding(16)
      .margin({ top: 28 })
      .backgroundColor('#111C2E')
      .borderRadius(18)
      .alignItems(HorizontalAlign.Start)

      if (this.phase === 'running') {
        Stack() {
          if (this.previewPm) {
            Image(this.previewPm)
              .width('100%')
              .height('100%')
              .objectFit(ImageFit.Contain)
          } else {
            Text('预览加载中…')
              .fontSize(13)
              .fontColor('#64748B')
          }
          Text('本机缩略预览')
            .fontSize(11)
            .fontColor('#E2E8F0')
            .backgroundColor('#990B1220')
            .padding({ left: 8, right: 8, top: 3, bottom: 3 })
            .borderRadius(6)
            .margin({ left: 10, bottom: 10 })
        }
        .width('100%')
        .height(220)
        .backgroundColor('#000000')
        .borderRadius(14)
        .margin({ top: 16 })
        .align(Alignment.BottomStart)
      }

      Button(this.phase === 'running' ? '运行中…' : (this.phase === 'starting' ? '启动中…' : '启动采集'))
        .width('100%')
        .height(50)
        .fontSize(17)
        .backgroundColor(this.phase === 'running' || this.phase === 'starting' ? '#334155' : '#10B981')
        .fontColor('#FFFFFF')
        .borderRadius(12)
        .margin({ top: 20 })
        .onClick(() => {
          if (this.phase !== 'running' && this.phase !== 'starting') {
            this.start();
          }
        })
      if (this.phase === 'running') {
        Button(this.switching ? '切换中…' : (this.facingBack ? '翻转到前置摄像头' : '翻转到后置摄像头'))
          .width('100%')
          .height(46)
          .fontSize(16)
          .backgroundColor('#1E293B')
          .fontColor('#93C5FD')
          .borderRadius(12)
          .margin({ top: 12 })
          .enabled(!this.switching)
          .onClick(() => {
            this.switchCamera();
          })
      }
      Button('返回')
        .width('100%')
        .height(46)
        .fontSize(16)
        .backgroundColor('#1E293B')
        .fontColor('#F8FAFC')
        .borderRadius(12)
        .margin({ top: 12 })
        .onClick(() => {
          this.back();
        })

      Blank()
    }
    .width('100%')
    .height('100%')
    .padding({ left: 24, right: 24 })
    .backgroundColor('#0B1220')
  }
}
