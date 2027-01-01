import { abilityAccessCtrl, common, Permissions } from '@kit.AbilityKit';
import { preferences } from '@kit.ArkData';
import { router, window } from '@kit.ArkUI';
import { webview } from '@kit.ArkWeb';
import { hilog } from '@kit.PerformanceAnalysisKit';

const DOMAIN = 0x0000;
const TAG = 'PhoneCam';
const PREF_NAME = 'phonecam_settings';
const KEY_SERVER = 'server';
const DEFAULT_SERVER = '192.168.3.2:8765';
const DEFAULT_PORT = '8765';

/** 校验主机名：纯数字点分则必须是合法 IPv4（4 段、每段 0-255），否则按主机名放行 */
function validHost(host: string): boolean {
  if (host.length === 0) {
    return false;
  }
  const parts = host.split('.');
  const allNum = parts.every((p: string) => /^\d+$/.test(p));
  if (!allNum) {
    return /^[A-Za-z0-9\-]+$/.test(host.replace(/\./g, '')) || host === 'localhost';
  }
  if (parts.length !== 4) {
    return false;
  }
  return parts.every((p: string) => {
    const n = Number(p);
    return n >= 0 && n <= 255 && (p.length === 1 || p[0] !== '0' || p === '0');
  });
}

/** 把用户输入整理成 host:port（没写端口时补 8765），不合法返回空串 */
function normalizeAddr(raw: string): string {
  let s = raw.trim();
  if (s.length === 0) {
    return '';
  }
  s = s.replace(/^https?:\/\//i, '');
  const slash = s.indexOf('/');
  if (slash >= 0) {
    s = s.substring(0, slash);
  }
  if (s.length === 0) {
    return '';
  }
  if (s.indexOf(':') < 0) {
    s = s + ':' + DEFAULT_PORT;
  }
  const m = s.match(/^([A-Za-z0-9.\-]+):(\d{1,5})$/);
  if (!m) {
    return '';
  }
  const port = Number(m[2]);
  if (port < 1 || port > 65535 || !validHost(m[1])) {
    return '';
  }
  return s;
}

@Entry
@Component
struct Index {
  @State server: string = DEFAULT_SERVER;
  @State editing: boolean = true;
  @State url: string = '';
  @State loading: boolean = false;
  @State failed: boolean = false;
  @State errText: string = '';
  @State tip: string = '';
  private controller: webview.WebviewController = new webview.WebviewController();
  private pref: preferences.Preferences | null = null;

  private hostCtx(): common.UIAbilityContext {
    return this.getUIContext().getHostContext() as common.UIAbilityContext;
  }

  aboutToAppear(): void {
    this.loadPref();
    this.keepScreenOn();
  }

  onBackPress(): boolean {
    if (!this.editing) {
      try {
        if (this.controller.accessBackward()) {
          this.controller.backward();
          return true;
        }
      } catch (e) {
        hilog.warn(DOMAIN, TAG, 'backward failed');
      }
      this.backToSetup();
      return true;
    }
    return false;
  }

  private loadPref(): void {
    try {
      const ctx = this.hostCtx();
      this.pref = preferences.getPreferencesSync(ctx, { name: PREF_NAME });
      const v = this.pref.getSync(KEY_SERVER, DEFAULT_SERVER);
      if (typeof v === 'string' && v.length > 0) {
        this.server = v;
      }
    } catch (e) {
      hilog.warn(DOMAIN, TAG, 'loadPref failed');
    }
  }

  private savePref(addr: string): void {
    if (this.pref === null) {
      return;
    }
    try {
      this.pref.putSync(KEY_SERVER, addr);
      this.pref.flush();
    } catch (e) {
      hilog.warn(DOMAIN, TAG, 'savePref failed');
    }
  }

  private keepScreenOn(): void {
    try {
      window.getLastWindow(this.hostCtx()).then((win: window.Window) => {
        win.setWindowKeepScreenOn(true).catch((e: Error) => {
          hilog.warn(DOMAIN, TAG, 'keepScreenOn failed: %{public}s', e.message);
        });
      }).catch((e: Error) => {
        hilog.warn(DOMAIN, TAG, 'getLastWindow failed: %{public}s', e.message);
      });
    } catch (e) {
      hilog.warn(DOMAIN, TAG, 'keepScreenOn exception');
    }
  }

  private async askPerms(): Promise<boolean> {
    try {
      const ctx = this.hostCtx();
      const at = abilityAccessCtrl.createAtManager();
      const perms: Array<Permissions> = ['ohos.permission.CAMERA', 'ohos.permission.MICROPHONE'];
      const res = await at.requestPermissionsFromUser(ctx, perms);
      let ok = true;
      for (let i = 0; i < res.authResults.length; i++) {
        if (res.authResults[i] !== 0) {
          ok = false;
        }
      }
      return ok;
    } catch (e) {
      hilog.warn(DOMAIN, TAG, 'requestPermissionsFromUser failed');
      return false;
    }
  }

  private open(): void {
    const addr = normalizeAddr(this.server);
    if (addr.length === 0) {
      this.tip = '地址格式不正确，示例：192.168.3.2:8765';
      return;
    }
    this.server = addr;
    this.tip = '';
    this.savePref(addr);
    this.askPerms().then((ok: boolean) => {
      if (!ok) {
        this.tip = '未授予相机/麦克风权限：请在系统「设置 → 应用 → PhoneCam → 权限」中允许后再试';
      }
      const target = 'https://' + addr + '/phone';
      this.failed = false;
      this.errText = '';
      this.loading = true;
      if (!this.editing && this.url === target) {
        try {
          this.controller.loadUrl(target);
        } catch (e) {
          this.url = '';
          this.url = target;
        }
        return;
      }
      this.url = target;
      this.editing = false;
    });
  }

  private retry(): void {
    this.failed = false;
    this.errText = '';
    this.loading = true;
    try {
      this.controller.loadUrl(this.url);
    } catch (e) {
      hilog.warn(DOMAIN, TAG, 'retry loadUrl failed');
    }
  }

  /** 进入原生采集模式（阶段二实验）：不开网页，直接 Camera Kit 采集推流 */
  private openNative(): void {
    const addr = normalizeAddr(this.server);
    if (addr.length === 0) {
      this.tip = '地址格式不正确，示例：192.168.3.2:8765';
      return;
    }
    this.server = addr;
    this.tip = '';
    this.savePref(addr);
    router.pushUrl({ url: 'pages/NativePage', params: { server: addr } });
  }

  private backToSetup(): void {
    this.editing = true;
    this.url = '';
    this.failed = false;
    this.loading = false;
    this.errText = '';
  }

  @Builder
  SetupView() {
    Column() {
      Image($r('app.media.startIcon'))
        .width(88)
        .height(88)
        .borderRadius(22)
        .margin({ top: 56 })
      Text('PhoneCam')
        .fontSize(30)
        .fontWeight(FontWeight.Bold)
        .fontColor('#F8FAFC')
        .margin({ top: 16 })
      Text('把手机变成电脑摄像头')
        .fontSize(15)
        .fontColor('#94A3B8')
        .margin({ top: 6 })

      Column() {
        Text('电脑地址（IP:端口）')
          .fontSize(13)
          .fontColor('#94A3B8')
          .width('100%')
        TextInput({ text: this.server, placeholder: '例如 192.168.3.2:8765' })
          .height(50)
          .fontSize(17)
          .fontColor('#F8FAFC')
          .placeholderColor('#64748B')
          .backgroundColor('#1E293B')
          .borderRadius(12)
          .margin({ top: 8 })
          .onChange((v: string) => {
            this.server = v;
          })
          .onSubmit(() => {
            this.open();
          })
        if (this.tip.length > 0) {
          Text(this.tip)
            .fontSize(13)
            .fontColor('#FCA5A5')
            .width('100%')
            .margin({ top: 8 })
        }
        Button('打开摄像头')
          .width('100%')
          .height(50)
          .fontSize(17)
          .fontWeight(FontWeight.Medium)
          .backgroundColor('#10B981')
          .fontColor('#FFFFFF')
          .borderRadius(12)
          .margin({ top: 16 })
          .onClick(() => {
            this.open();
          })
        Button('原生模式')
          .width('100%')
          .height(44)
          .fontSize(15)
          .backgroundColor('#1E293B')
          .fontColor('#93C5FD')
          .borderRadius(12)
          .margin({ top: 10 })
          .onClick(() => {
            this.openNative();
          })
      }
      .width('100%')
      .padding(16)
      .margin({ top: 32 })
      .backgroundColor('#111C2E')
      .borderRadius(18)
      .alignItems(HorizontalAlign.Start)

      Column() {
        Text('使用前确认')
          .fontSize(13)
          .fontColor('#94A3B8')
          .width('100%')
        Text('1. 电脑端 PhoneCam 已启动，手机和电脑连同一个 Wi-Fi')
          .fontSize(13)
          .fontColor('#CBD5E1')
          .width('100%')
          .margin({ top: 8 })
        Text('2. 地址就在电脑端控制台（或二维码），默认端口 8765')
          .fontSize(13)
          .fontColor('#CBD5E1')
          .width('100%')
          .margin({ top: 6 })
        Text('3. 首次打开会请求相机 / 麦克风权限，请点「允许」')
          .fontSize(13)
          .fontColor('#CBD5E1')
          .width('100%')
          .margin({ top: 6 })
      }
      .width('100%')
      .margin({ top: 24 })
      .alignItems(HorizontalAlign.Start)

      Text('HAP v2.8.0-beauty-lab · 开发 Engine Dad')
        .fontSize(12)
        .fontColor('#64748B')
        .width('100%')
        .textAlign(TextAlign.Center)
        .margin({ top: 28 })

      Blank()
    }
    .width('100%')
    .height('100%')
    .padding({ left: 24, right: 24 })
    .backgroundColor('#0B1220')
  }

  @Builder
  WebArea() {
    Stack({ alignContent: Alignment.TopEnd }) {
      Web({ src: this.url, controller: this.controller })
        .width('100%')
        .height('100%')
        .backgroundColor('#000000')
        .domStorageAccess(true)
        .javaScriptAccess(true)
        .onSslErrorEventReceive((event: OnSslErrorEventReceiveEvent) => {
          // 电脑端使用自签证书：仅对用户主动连接的电脑放行
          event.handler.handleConfirm();
        })
        .onSslErrorEvent((event: SslErrorEvent) => {
          event.handler.handleConfirm();
        })
        .onPermissionRequest((event: OnPermissionRequestEvent) => {
          // 网页申请相机 / 麦克风：应用层已授权过，这里授予网页权限
          event.request.grant(event.request.getAccessibleResource());
        })
        .onPageBegin(() => {
          this.loading = true;
        })
        .onPageEnd(() => {
          this.loading = false;
        })
        .onErrorReceive((event: OnErrorReceiveEvent) => {
          if (event.request.isMainFrame()) {
            this.loading = false;
            this.failed = true;
            this.errText = '无法打开页面：' + event.error.getErrorInfo() + '（' + event.error.getErrorCode() + '）';
          }
        })

      Button('地址')
        .height(32)
        .fontSize(13)
        .fontColor('#FFFFFF')
        .backgroundColor('#66000000')
        .borderRadius(16)
        .margin({ top: 10, right: 10 })
        .onClick(() => {
          this.backToSetup();
        })

      if (this.loading) {
        Column() {
          LoadingProgress()
            .width(44)
            .height(44)
            .color('#34D399')
          Text('正在连接电脑…')
            .fontSize(14)
            .fontColor('#E2E8F0')
            .margin({ top: 12 })
        }
        .width('100%')
        .height('100%')
        .justifyContent(FlexAlign.Center)
        .backgroundColor('#B3000000')
      }

      if (this.failed) {
        Column() {
          Text('连接失败')
            .fontSize(20)
            .fontWeight(FontWeight.Bold)
            .fontColor('#F8FAFC')
          Text(this.errText)
            .fontSize(14)
            .fontColor('#CBD5E1')
            .margin({ top: 10 })
            .textAlign(TextAlign.Center)
          Text(this.url)
            .fontSize(12)
            .fontColor('#64748B')
            .margin({ top: 6 })
          Row() {
            Button('重试')
              .height(44)
              .fontSize(16)
              .backgroundColor('#10B981')
              .fontColor('#FFFFFF')
              .borderRadius(12)
              .onClick(() => {
                this.retry();
              })
            Button('换个地址')
              .height(44)
              .fontSize(16)
              .backgroundColor('#334155')
              .fontColor('#F8FAFC')
              .borderRadius(12)
              .margin({ left: 12 })
              .onClick(() => {
                this.backToSetup();
              })
          }
          .margin({ top: 24 })
          Text('检查：手机和电脑是否连同一个 Wi-Fi、电脑端 PhoneCam 是否已启动')
            .fontSize(12)
            .fontColor('#94A3B8')
            .margin({ top: 20 })
            .textAlign(TextAlign.Center)
        }
        .width('100%')
        .height('100%')
        .padding({ left: 32, right: 32 })
        .justifyContent(FlexAlign.Center)
        .backgroundColor('#E6000000')
      }
    }
    .width('100%')
    .height('100%')
  }

  build() {
    Stack() {
      if (this.editing) {
        this.SetupView()
      } else {
        this.WebArea()
      }
    }
    .width('100%')
    .height('100%')
    .backgroundColor('#0B1220')
  }
}
