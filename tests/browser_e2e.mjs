#!/usr/bin/env node
/**
 * PhoneCam 真实浏览器端到端测试（Chrome DevTools Protocol，零 npm 依赖，需 Node 22+）。
 *
 * 流程：
 *   1. 启动 phonecam 服务（HTTPS 8802，独立数据目录 data/_e2e）
 *   2. 启动无头 Chrome（假摄像头设备 + 自动授权）
 *   3. 打开 /phone：等待推流开始 → 校验服务端收到帧 → 点击 15fps / 镜像 → 校验配置落到服务端 → 截图
 *   4. 打开 /：校验预览出现、状态芯片 → 点击拍照 / 录制（录 1.6s 再停）/ 虚拟摄像头开关 → 校验产物 → 截图
 *   5. 断言两个页面全程无 JS 异常
 *
 * 运行：node tests/browser_e2e.mjs
 */
import { spawn, spawnSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

process.env.NODE_TLS_REJECT_UNAUTHORIZED = "0";

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = dirname(HERE);
const PORT = 8802;
// 服务进程解释器：默认 "python"，可用 PHONECAM_PYTHON 指定（如系统 Python 3.12，
// 需装 pyvirtualcam，否则 vcam 相关断言会因模块缺失失败）
const PYTHON = process.env.PHONECAM_PYTHON || "python";
const BASE = `https://127.0.0.1:${PORT}`;
const DATA = join(ROOT, "data", "_e2e");
const SHOTS = join(DATA, "shots");

const results = [];
const extras = { procs: [], dirs: [], cdps: [] };   // 竖屏阶段额外拉起的 Chrome/页面，统一收尾
function runCmd(cmd, args) {
  return new Promise((resolve) => {
    const p = spawn(cmd, args, { stdio: "ignore" });
    p.on("error", () => resolve(-1));
    p.on("close", (code) => resolve(code));
  });
}
function check(name, cond, detail = "") {
  const ok = !!cond;
  results.push({ name, ok, detail });
  console.log(`  [${ok ? "PASS" : "FAIL"}] ${name}${detail ? " -- " + detail : ""}`);
  return ok;
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function waitFor(pred, timeout = 10000, interval = 80) {
  const end = Date.now() + timeout;
  let last;
  while (Date.now() < end) {
    try {
      last = await pred();
      if (last) return last;
    } catch { /* retry */ }
    await sleep(interval);
  }
  return null;
}
async function status() {
  const r = await fetch(BASE + "/api/status");
  return r.json();
}
function findBrowser() {
  const cands = [
    process.env.CHROME_PATH,
    "C:/Program Files/Google/Chrome/Application/chrome.exe",
    "C:/Program Files (x86)/Google/Chrome/Application/chrome.exe",
    "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
    "C:/Program Files/Microsoft/Edge/Application/msedge.exe",
    "/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser",
  ].filter(Boolean);
  for (const c of cands) if (existsSync(c)) return c;
  throw new Error("未找到 Chrome / Edge，可用环境变量 CHROME_PATH 指定");
}

/* ------------------------------------------------------------------ CDP 连接 */
class CDP {
  constructor(wsUrl) { this.wsUrl = wsUrl; this.id = 0; this.pending = new Map(); this.events = []; }
  async open() {
    this.ws = new WebSocket(this.wsUrl);
    await new Promise((res, rej) => { this.ws.onopen = res; this.ws.onerror = () => rej(new Error("CDP 连接失败")); });
    this.ws.onmessage = (ev) => {
      const m = JSON.parse(typeof ev.data === "string" ? ev.data : Buffer.from(ev.data).toString("utf8"));
      if (m.id && this.pending.has(m.id)) { this.pending.get(m.id)(m); this.pending.delete(m.id); }
      else if (m.method) this.events.push(m);
    };
  }
  send(method, params = {}) {
    return new Promise((res, rej) => {
      const id = ++this.id;
      const timer = setTimeout(() => { this.pending.delete(id); rej(new Error("CDP 超时: " + method)); }, 15000);
      this.pending.set(id, (m) => { clearTimeout(timer); m.error ? rej(new Error(method + ": " + m.error.message)) : res(m.result); });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }
  async eval(expr) {
    const r = await this.send("Runtime.evaluate", { expression: expr, returnByValue: true, awaitPromise: true });
    if (r.exceptionDetails) throw new Error("JS 异常: " + JSON.stringify(r.exceptionDetails.exception?.description || r.exceptionDetails.text));
    return r.result.value;
  }
  async screenshot(file) {
    const r = await this.send("Page.captureScreenshot", { format: "png" });
    writeFileSync(file, Buffer.from(r.data, "base64"));
  }
  exceptions() {
    return this.events.filter((e) => e.method === "Runtime.exceptionThrown")
      .map((e) => e.params.exceptionDetails?.exception?.description || e.params.exceptionDetails?.text || "unknown");
  }
  close() { try { this.ws.close(); } catch { /* ignore */ } }
}

async function main() {
  if (existsSync(DATA)) rmSync(DATA, { recursive: true, force: true });
  mkdirSync(SHOTS, { recursive: true });

  console.log("== 启动服务（端口 %d） ==", PORT);
  const srv = spawn(PYTHON, ["-u", "run.py", "--port", String(PORT), "--data-dir", DATA, "--no-browser"], {
    cwd: ROOT, env: { ...process.env, PYTHONIOENCODING: "utf-8", PYTHONUNBUFFERED: "1" }, stdio: ["ignore", "pipe", "pipe"],
  });
  srv.stdout.on("data", (d) => { for (const l of String(d).split(/\r?\n/)) if (l.trim()) console.log("    [srv] " + l.trim()); });
  srv.stderr.on("data", (d) => { for (const l of String(d).split(/\r?\n/)) if (l.trim()) console.log("    [srv:err] " + l.trim()); });

  let chrome = null;
  let userDir = null;
  let phoneCDP = null;
  let consoleCDP = null;
  try {
    if (!(await waitFor(() => fetch(BASE + "/api/status").then((r) => r.ok), 25000))) {
      check("服务启动", false);
      return finish(srv, chrome, userDir, phoneCDP, consoleCDP);
    }
    const st0 = await status();
    check("服务启动，虚拟摄像头可用", st0.ok === true && st0.vcam.available === true, `device=${st0.vcam.device}`);

    /* ---------------- 启动 Chrome ---------------- */
    console.log("== 启动无头 Chrome（假摄像头） ==");
    const exe = findBrowser();
    userDir = mkdtempSync(join(tmpdir(), "phonecam-e2e-"));
    chrome = spawn(exe, [
      "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
      "--ignore-certificate-errors", "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
      "--autoplay-policy=no-user-gesture-required", "--window-size=1440,940",
      `--user-data-dir=${userDir}`, "--remote-debugging-port=0", "about:blank",
    ], { stdio: ["ignore", "ignore", "pipe"] });
    let devtoolsUrl = null;
    const portReady = new Promise((resolve) => {
      let buf = "";
      chrome.stderr.on("data", (d) => {
        buf += String(d);
        const m = buf.match(/DevTools listening on (ws:\/\/[^\s]+)/);
        if (m && !devtoolsUrl) { devtoolsUrl = m[1]; resolve(true); }
      });
      setTimeout(() => resolve(false), 15000);
    });
    if (!(await portReady)) { check("Chrome 启动并开启调试端口", false, "未捕获 DevTools 地址"); return finish(srv, chrome, userDir, phoneCDP, consoleCDP); }
    const devPort = new URL(devtoolsUrl).port;
    check("Chrome 启动并开启调试端口", !!devPort, `port=${devPort}`);

    async function newPage(url) {
      const r = await fetch(`http://127.0.0.1:${devPort}/json/new?${encodeURIComponent(url)}`, { method: "PUT" });
      const info = await r.json();
      const cdp = new CDP(info.webSocketDebuggerUrl);
      await cdp.open();
      await cdp.send("Runtime.enable");
      await cdp.send("Page.enable");
      return cdp;
    }

    /* ---------------- 手机页面 ---------------- */
    console.log("== 手机页 /phone ==");
    phoneCDP = await newPage("about:blank");
    await phoneCDP.send("Emulation.setDeviceMetricsOverride", { width: 390, height: 844, deviceScaleFactor: 2, mobile: true });
    await phoneCDP.send("Page.navigate", { url: `${BASE}/phone` });
    const streaming = await waitFor(async () => (await status()).phone?.streaming === true, 15000);
    check("手机页调用摄像头并开始推流（服务端 streaming=true）", !!streaming, JSON.stringify((await status()).phone));
    const pill = await waitFor(async () => {
      const t = await phoneCDP.eval(`document.getElementById('pillText').textContent`);
      return t.includes("推流中") ? t : null;
    }, 5000);
    check("手机页状态胶囊显示推流中", !!pill, pill || "");
    const statOk = await waitFor(async () => {
      const s = await status();
      return s.phone?.streaming && s.stream.fps >= 8 && s.stream.width > 0 ? s : null;
    }, 8000);
    const st1 = await status();
    check("服务端持续收到浏览器推来的帧", !!statOk, `fps=${st1.stream.fps} kbps=${st1.stream.kbps} ${st1.stream.width}x${st1.stream.height} total=${st1.stream.total_frames}`);
    const domStats = await waitFor(async () => {
      const j = await phoneCDP.eval(`JSON.stringify({fps:document.getElementById('stFps').textContent, kbps:document.getElementById('stKbps').textContent, rtt:document.getElementById('stRtt').textContent})`);
      const d = JSON.parse(j);
      return Number(d.fps) > 0 && Number(d.kbps) > 0 && d.rtt !== "–" ? j : null;
    }, 6000);
    check("手机页统计面板有数据（帧率/码率/延迟）", !!domStats, domStats || "");
    const micReady = await waitFor(async () => {
      const t = await phoneCDP.eval(`document.getElementById('micLabel').textContent`);
      return t && t.indexOf("已开启") >= 0 ? t : null;
    }, 5000);
    const micSw = await phoneCDP.eval(`document.getElementById('swMic').checked === true`);
    check("手机页自动获取麦克风权限并显示「已开启」", !!micReady && !!micSw, micReady || "");

    // 点击 15 fps
    await phoneCDP.eval(`document.querySelector('#segFps button[data-v="15"]').click()`);
    const fpsChanged = await waitFor(async () => (await status()).settings.fps === 15, 4000);
    check("手机页点击 15 fps → 服务端配置更新为 15", !!fpsChanged);
    // 点击 标清 854
    await phoneCDP.eval(`document.querySelector('#segRes button[data-v="854"]').click()`);
    const resChanged = await waitFor(async () => (await status()).settings.max_width === 854, 4000);
    check("手机页点击「标清」→ 服务端配置 max_width=854", !!resChanged);
    // 镜像开关
    await phoneCDP.eval(`document.getElementById('swMirror').click()`);
    const mirrorChanged = await waitFor(async () => (await status()).settings.mirror === true, 4000);
    check("手机页打开镜像 → 服务端 mirror=true 且继续推流", !!mirrorChanged && (await status()).phone?.streaming === true);

    // ---- 旋转 180° 与设置面板回收 ----
    await phoneCDP.eval(`document.getElementById('swRotate').click()`);
    const rotChanged = await waitFor(async () => (await status()).settings.rotate === 180, 4000);
    check("手机页打开「旋转 180°」→ 服务端 rotate=180 且推流不中断", !!rotChanged && (await status()).phone?.streaming === true, JSON.stringify((await status()).settings.rotate));
    const rotErr = await phoneCDP.eval(`(function(){var g=document.getElementById('view').getContext('webgl');return g?g.getError():-1;})()`);
    check("旋转 180° 后 WebGL 仍无错误", rotErr === 0, String(rotErr));
    await phoneCDP.eval(`document.getElementById('btnSheetMin').click()`);
    const minOk = await waitFor(() => phoneCDP.eval(`document.body.classList.contains('sheet-min') && getComputedStyle(document.getElementById('sheet-open-probe')||document.getElementById('btnSheetOpen')).display !== 'none' && getComputedStyle(document.querySelector('.sheet')).display === 'none'`), 2000);
    check("点「收起设置」→ 主面板隐藏、底部保留「设置」小按钮", !!minOk);
    await phoneCDP.eval(`document.getElementById('btnSheetOpen').click()`);
    const restoreOk = await waitFor(() => phoneCDP.eval(`!document.body.classList.contains('sheet-min') && getComputedStyle(document.querySelector('.sheet')).display !== 'none'`), 2000);
    check("点底部「设置」→ 主面板恢复展开", !!restoreOk);
    await phoneCDP.eval(`document.getElementById('view').click()`);
    const tapHide = await waitFor(() => phoneCDP.eval(`document.body.classList.contains('sheet-min')`), 1500);
    check("点击预览画面可切换收回设置面板（便于观察画面）", !!tapHide);
    await phoneCDP.eval(`document.getElementById('view').click()`);
    const tapShow = await waitFor(() => phoneCDP.eval(`!document.body.classList.contains('sheet-min')`), 1500);
    check("再次点击画面恢复设置面板", !!tapShow);

    // ---- 人像美颜（WebGL 着色器 + 面板交互）----
    const glOn = await phoneCDP.eval(`document.getElementById('view').classList.contains('show') && document.getElementById('view').width > 0 && document.getElementById('video').classList.contains('ghidden')`);
    check("手机端 WebGL 美颜渲染已接管预览画布", !!glOn);
    const lumaExpr = `(function(){var c=document.getElementById('view');var t=document.createElement('canvas');t.width=48;t.height=48;var x=t.getContext('2d');x.drawImage(c,0,0,48,48);var d=x.getImageData(0,0,48,48).data;var s=0;for(var i=0;i<d.length;i+=4){s+=0.299*d[i]+0.587*d[i+1]+0.114*d[i+2];}return +(s/(d.length/4)).toFixed(2);})()`;
    await phoneCDP.eval(`document.getElementById('btnBeauty').click()`);
    const panelOpen = await waitFor(() => phoneCDP.eval(`document.getElementById('bpanel').classList.contains('show') && document.body.classList.contains('beauty-open')`), 3000);
    check("点击「美颜」打开美颜面板（美肤/调色/滤镜三个页签）", !!panelOpen && await phoneCDP.eval(`document.querySelectorAll('#bpTabs button').length === 3`));
    await phoneCDP.eval(`document.querySelector('#presetChips button[data-preset="fair"]').click()`);
    const panelSliders = await phoneCDP.eval(`document.querySelectorAll('#bpBody input[type=range]').length`);
    check("手机端美颜面板含 13 项参数（新增匀肤/柔光/降噪）", panelSliders === 13, String(panelSliders));
    const fairOk = await waitFor(async () => { const b = (await status()).settings.beauty; return b.preset === "fair" && b.whiten === 42 && b.filter === "cold" && b.on === true && b.smooth === 28 && b.even === 32 && b.glow === 26 && b.denoise === 45 && b.clarity === 0 && b.sharpen === 0; }, 4000);
    check("手机端点选预设「白皙」→ 服务端 beauty 更新（whiten=42 / 冷白皮 / 匀肤32 / 柔光26 / 降噪45 / 清晰锐化0）", !!fairOk, JSON.stringify((await status()).settings.beauty));
    const phoneSel = await waitFor(async () => {
      const v = await phoneCDP.eval(`document.querySelector('#presetChips button[data-preset="fair"]').classList.contains('on') ? document.getElementById('beautyLabel').textContent : ""`);
      return v === "白皙" ? v : null;
    }, 3000);
    check("手机端预设芯片与顶栏标签同步为「白皙」", phoneSel === "白皙", String(phoneSel));
    const luma0 = Number(await phoneCDP.eval(lumaExpr));
    await phoneCDP.eval(`(function(){var r=document.querySelector('#bpBody input[data-k="whiten"]'); r.value=100; r.dispatchEvent(new Event('input',{bubbles:true})); r.dispatchEvent(new Event('change',{bubbles:true}));})()`);
    const whiteOk = await waitFor(async () => { const b = (await status()).settings.beauty; return b.whiten === 100 && b.preset === "custom"; }, 4000);
    check("手机端拖「美白」到 100 → 服务端 whiten=100 且预设变自定义", !!whiteOk, JSON.stringify((await status()).settings.beauty));
    await sleep(800);
    const luma1 = Number(await phoneCDP.eval(lumaExpr));
    check("美白 100 后预览画面平均亮度上升（着色器真实生效）", luma1 > luma0 + 2, `luma ${luma0} -> ${luma1}`);
    await phoneCDP.eval(`(function(){var r=document.querySelector('#bpBody input[data-k="even"]'); r.value=80; r.dispatchEvent(new Event('input',{bubbles:true})); r.dispatchEvent(new Event('change',{bubbles:true}));})()`);
    const evenOk = await waitFor(async () => { const b = (await status()).settings.beauty; return b.even === 80 && b.denoise === 45 && b.glow === 26 && b.preset === "custom"; }, 4000);
    check("手机端拖「匀肤」到 80 → 服务端 even=80（柔光/降噪保持不变）", !!evenOk, JSON.stringify((await status()).settings.beauty));
    const glErr = await phoneCDP.eval(`(function(){var g=document.getElementById('view').getContext('webgl');return g?g.getError():-1;})()`);
    check("WebGL 离屏渲染后无 GL 错误（GL_NO_ERROR=0）", glErr === 0, String(glErr));
    await phoneCDP.screenshot(join(SHOTS, "phone_beauty.png"));
    await phoneCDP.eval(`document.getElementById('btnBeautyDone').click()`);
    const panelClosed = await waitFor(() => phoneCDP.eval(`!document.getElementById('bpanel').classList.contains('show') && !document.body.classList.contains('beauty-open')`), 2000);
    check("点击「完成」收起面板并回到主控制面板", !!panelClosed);
    // 无头浏览器新开标签页会把第一个标签页置为 hidden；真实使用时手机端始终停留在页面上。
    // 这里让手机页保持“前台可见”，以便随后验证控制台功能时推流不中断。
    await phoneCDP.eval(`(function(){ Object.defineProperty(document, 'visibilityState', { configurable:true, get:function(){ return 'visible'; } }); document.dispatchEvent(new Event('visibilitychange')); return document.visibilityState; })()`);
    check("手机页保持前台时持续推流", !!(await waitFor(async () => (await status()).phone?.streaming === true, 3000)));
    await sleep(1500);
    await phoneCDP.screenshot(join(SHOTS, "phone.png"));
    const st2 = await status();
    console.log(`    [info] 手机页推流：${st2.stream.width}x${st2.stream.height} @ ${st2.stream.fps} fps, ${st2.stream.kbps} kbps, rtt=${st2.phone?.rtt_ms}ms`);
    const phoneErrors = phoneCDP.exceptions();
    check("手机页无未捕获 JS 异常", phoneErrors.length === 0, phoneErrors.join(" | "));

    /* ---------------- 控制台页面 ---------------- */
    console.log("== 控制台 / ==");
    consoleCDP = await newPage("about:blank");
    await consoleCDP.send("Emulation.setDeviceMetricsOverride", { width: 1440, height: 1000, deviceScaleFactor: 1, mobile: false });
    await consoleCDP.send("Page.navigate", { url: `${BASE}/` });
    const chipOk = await waitFor(async () => {
      const t = await consoleCDP.eval(`document.getElementById('chipPhone').textContent`);
      return t.includes("手机推流中") ? t : null;
    }, 8000);
    check("控制台状态芯片显示「手机推流中」", !!chipOk, chipOk || "");
    const previewOk = await waitFor(() => consoleCDP.eval(`(function(){var i=document.getElementById('preview');return i.classList.contains('show') && i.naturalWidth>0;})()`), 8000);
    check("控制台预览 <img> 已显示 MJPEG 画面", !!previewOk);
    const qrOk = await waitFor(() => consoleCDP.eval(`(function(){var q=document.getElementById('qrImg');return q.complete && q.naturalWidth>0 && document.getElementById('phoneUrl').textContent.indexOf('/phone')>0;})()`), 6000);
    check("控制台已显示接入地址与二维码", !!qrOk);
    const joinInfo = await consoleCDP.eval(`JSON.stringify({url:document.getElementById('phoneUrl').textContent, qr:document.getElementById('qrImg').src})`);
    const ji = JSON.parse(joinInfo);
    check("控制台接入地址为局域网 HTTPS 地址（非 localhost）且二维码编码同一地址",
      /^https:\/\/\d{1,3}(\.\d{1,3}){3}:8802\/phone$/.test(ji.url) && ji.qr.indexOf(encodeURIComponent(ji.url)) > 0, joinInfo);
    const vcamChip = await consoleCDP.eval(`document.getElementById('chipVcam').textContent`);
    check("控制台显示虚拟摄像头运行状态", /OBS|虚拟摄像头/.test(vcamChip), vcamChip);
    const obsHint = await consoleCDP.eval(`(function(){var el=document.getElementById('obsHint');return el?el.textContent:'';})()`);
    check("控制台虚拟摄像头卡片给出 OBS 接入提示（浏览器源 /live 与 视频采集设备 两种方式）", /\/live/.test(obsHint) && /浏览器源/.test(obsHint) && /视频采集设备/.test(obsHint), obsHint.slice(0, 60));

    // ---- 控制台「人像美颜」卡片：与手机端双向同步 ----
    const beautyCard = await consoleCDP.eval(`(function(){var s=document.getElementById('swBeauty');return !!s && s.checked===true && document.querySelectorAll('#presetChips button').length===5 && document.querySelectorAll('#beautyBody input[type=range]').length===13 && document.querySelectorAll('#filterChips button').length===8;})()`);
    check("控制台显示人像美颜卡片（5 预设 / 13 项参数 / 8 滤镜，开启态与手机一致）", !!beautyCard);
    await consoleCDP.eval(`(function(){var r=document.querySelector('#beautyBody input[data-k="smooth"]'); r.value=58; r.dispatchEvent(new Event('input',{bubbles:true})); r.dispatchEvent(new Event('change',{bubbles:true}));})()`);
    const smoothOk = await waitFor(async () => (await status()).settings.beauty.smooth === 58, 4000);
    check("控制台调整「磨皮」=58 → 服务端 beauty.smooth=58", !!smoothOk, JSON.stringify((await status()).settings.beauty));
    await consoleCDP.eval(`document.querySelector('#presetChips button[data-preset="clear"]').click()`);
    const clearOk = await waitFor(async () => { const b = (await status()).settings.beauty; return b.preset === "clear" && b.clarity === 20 && b.sharpen === 10 && b.filter === "soft" && b.on === true; }, 4000);
    check("控制台点选预设「通透」→ 服务端套用预设（clarity=20 / sharpen=10 / 柔和）", !!clearOk, JSON.stringify((await status()).settings.beauty));
    const phoneLabel = await waitFor(() => phoneCDP.eval(`document.getElementById('beautyLabel').textContent === "通透"`), 4000);
    check("控制台修改美颜 → 手机端顶栏标签同步为「通透」", !!phoneLabel);
    const rotUi = await consoleCDP.eval(`document.querySelectorAll('#segRotate button').length === 2 && document.querySelector('#segRotate button[data-v="180"]').classList.contains('on')`);
    check("控制台「画面旋转」卡片同步显示 180° 选中", !!rotUi);
    await consoleCDP.eval(`document.querySelector('#segRotate button[data-v="0"]').click()`);
    const rotBack = await waitFor(async () => (await status()).settings.rotate === 0, 4000);
    const phoneSw = await waitFor(() => phoneCDP.eval(`document.getElementById('swRotate').checked === false`), 3000);
    check("控制台切回「正常 0°」→ 服务端 rotate=0 且手机端开关同步关闭", !!rotBack && !!phoneSw);

    // 拍照
    await consoleCDP.eval(`document.getElementById('btnSnap').click()`);
    const snapOk = await waitFor(async () => {
      const s = await status();
      return s.last_snapshot && existsSync(s.last_snapshot) ? s.last_snapshot : null;
    }, 5000);
    check("点击「拍一张」→ captures/ 生成 JPEG", !!snapOk && statSync(snapOk).size > 5000, snapOk || "");

    // 录制保存目录：默认下载文件夹 → 改成测试目录 → 录制落在该目录 → 恢复默认
    const recDefault = (await status()).settings.record_dir;
    check("默认录制保存目录为系统「下载」文件夹", /[\\/]Downloads$/i.test(recDefault || "") && existsSync(recDefault), recDefault || "");
    const recCustom = join(DATA, "my_rec");
    await consoleCDP.eval(`(function(){var i=document.getElementById('inpRecDir'); i.value=${JSON.stringify(recCustom)}; document.getElementById('btnRecDir').click();})()`);
    const recDirOk = await waitFor(async () => (await status()).settings.record_dir === recCustom, 4000);
    check("控制台修改录制保存目录 → 服务端 record_dir 生效", !!recDirOk, (await status()).settings.record_dir);

    // 录制 1.6s
    await consoleCDP.eval(`document.getElementById('btnRec').click()`);
    const recOn = await waitFor(async () => (await status()).recording.active === true, 4000);
    check("点击「开始录制」→ 录制状态 active", !!recOn);
    const recAudio = await waitFor(async () => (await status()).recording.audio === true, 5000);
    check("录制期间收到手机麦克风音频（recording.audio=true）", !!recAudio,
      "audio_bytes=" + ((await status()).recording.audio_bytes || 0));
    await sleep(1600);
    const recText = await consoleCDP.eval(`document.getElementById('recLabel').textContent`);
    check("录制按钮切换为「停止录制」", recText === "停止录制", recText);
    const recMetaOn = await consoleCDP.eval(`document.getElementById('recMeta').textContent`);
    check("录制中控制台提示「声音：手机麦克风已接入」", recMetaOn.indexOf("已接入") >= 0, recMetaOn);
    await consoleCDP.eval(`document.getElementById('btnRec').click()`);
    const recOff = await waitFor(async () => (await status()).recording.active === false, 6000);
    const sRec = await status();
    const recPath = sRec.recording.path;
    check("录制文件保存到设定的目录（rec_*.mp4）", !!recPath && dirname(recPath) === recCustom, recPath || "");
    check("点击「停止录制」→ 生成 MP4 文件", !!recOff && recPath && existsSync(recPath) && statSync(recPath).size > 10000,
      `${recPath} ${recPath && existsSync(recPath) ? statSync(recPath).size + " bytes" : ""}`);
    check("停止录制后状态标记含声音（recording.audio=true）", sRec.recording.audio === true, String(sRec.recording.audio));
    const recMetaOff = await consoleCDP.eval(`document.getElementById('recMeta').textContent`);
    check("录制结束后控制台显示「上次录制（含声音）」", recMetaOff.indexOf("含声音") >= 0, recMetaOff);
    const leftAudio = existsSync(recPath) && readdirSync(recCustom).filter((f) => /\.(audio\.webm|mux\.mp4)$/.test(f));
    check("录制目录无残留临时音频/合成文件", Array.isArray(leftAudio) && leftAudio.length === 0, JSON.stringify(leftAudio || []));
    if (recPath && existsSync(recPath)) {
      const pr = spawnSync("ffprobe", ["-v", "error", "-show_entries", "stream=codec_type,codec_name:format=duration", "-of", "json", recPath], { encoding: "utf8" });
      let streams = [];
      try { streams = JSON.parse(pr.stdout || "{}").streams || []; } catch { /* ignore */ }
      const a = streams.find((x) => x.codec_type === "audio");
      const v = streams.find((x) => x.codec_type === "video");
      check("ffprobe 校验录制文件含 AAC 音轨（真实 Chrome 假麦克风 → 手机页 → WS → MP4）",
        !!a && a.codec_name === "aac" && !!v && v.codec_name === "h264", JSON.stringify(streams));
    } else {
      check("ffprobe 校验录制文件含 AAC 音轨", false, "文件缺失");
    }

    await consoleCDP.eval(`document.getElementById('btnRecDefault').click()`);
    const recRestored = await waitFor(async () => (await status()).settings.record_dir === recDefault, 4000);
    check("点「恢复默认（下载文件夹）」→ 录制目录回到下载文件夹", !!recRestored, (await status()).settings.record_dir);

    // 虚拟摄像头开关（若可用）
    if (sRec.vcam.available) {
      await consoleCDP.eval(`document.getElementById('swVcam').click()`);
      const offOk = await waitFor(async () => { const v = (await status()).vcam; return v.enabled === false && v.active === false; }, 5000);
      check("控制台关闭虚拟摄像头开关 → 设备释放", !!offOk);
      await consoleCDP.eval(`document.getElementById('swVcam').click()`);
      const onOk = await waitFor(async () => { const v = (await status()).vcam; return v.enabled === true && v.active === true && v.frames_sent > 0; }, 8000);
      check("控制台重新打开虚拟摄像头 → 恢复送帧", !!onOk, "frames_sent=" + (await status()).vcam.frames_sent);

      // 切到竖屏 720×1280（视频号/抖音竖屏直播）
      await consoleCDP.eval(`document.querySelector('#segVmode button[data-v="portrait"]').click()`);
      const pOk = await waitFor(async () => { const v = (await status()).vcam; return v.mode === "portrait" && v.enabled && v.active && v.active_size && v.active_size[0] === 720 && v.active_size[1] === 1280 && v.frames_sent > 0; }, 12000);
      check("控制台切「竖屏 720×1280」→ 虚拟摄像头按竖屏重开并送帧", !!pOk, JSON.stringify((await status()).vcam));
      const vmodeUi = await waitFor(() => consoleCDP.eval(`document.querySelector('#segVmode button[data-v="portrait"]').classList.contains('on') && document.getElementById('vcamMeta').textContent.indexOf('720×1280') >= 0`), 4000);
      check("虚拟摄像头卡片显示竖屏输出尺寸 720×1280", !!vmodeUi);
    }

    await sleep(900);
    await consoleCDP.screenshot(join(SHOTS, "console.png"));
    const consoleErrors = consoleCDP.exceptions();
    check("控制台页无未捕获 JS 异常", consoleErrors.length === 0, consoleErrors.join(" | "));
    check("截图已保存", existsSync(join(SHOTS, "phone.png")) && existsSync(join(SHOTS, "console.png")) && existsSync(join(SHOTS, "phone_beauty.png")), SHOTS);

    /* ---------------- 竖屏手机阶段（720×1280 Y4M 假摄像头） ---------------- */
    console.log("== 竖屏阶段：720×1280 假摄像头手机 ==");
    const y4m = join(DATA, "portrait.y4m");
    const gen = await runCmd("ffmpeg", ["-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
      "-i", "color=c=0x33404f:s=720x1280:r=10:d=3",
      "-vf", "drawbox=x=180:y=230:w=360:h=480:color=0xd9a98a:t=fill,drawbox=x=160:y=140:w=400:h=90:color=0x2b2118:t=fill,drawbox=x=230:y=560:w=260:h=520:color=0x3b6ea5:t=fill,noise=alls=12:allf=t",
      "-pix_fmt", "yuv420p", "-f", "yuv4mpegpipe", y4m]);
    const stageOk = gen === 0 && existsSync(y4m);
    check("竖屏阶段：生成 720×1280 Y4M 测试视频", stageOk, y4m);
    if (stageOk) {
      await fetch(BASE + "/api/control", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "settings", max_width: 854, fps: 24 }) });
      // 先让横屏手机页下线，再由竖屏手机接管
      await phoneCDP.send("Page.navigate", { url: "about:blank" });
      await waitFor(async () => (await status()).phone === null, 6000);
      const userDir2 = mkdtempSync(join(tmpdir(), "phonecam-e2e-portrait-"));
      const ch2 = spawn(exe, [
        "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
        "--ignore-certificate-errors", "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
        `--use-file-for-fake-video-capture=${y4m}`,
        "--autoplay-policy=no-user-gesture-required", "--window-size=390,844",
        `--user-data-dir=${userDir2}`, "--remote-debugging-port=0", "about:blank",
      ], { stdio: ["ignore", "ignore", "pipe"] });
      extras.procs.push(ch2);
      extras.dirs.push(userDir2);
      let dev2 = null, buf2 = "";
      ch2.stderr.on("data", (d) => { buf2 += String(d); const mm = buf2.match(/DevTools listening on (ws:\/\/[^\s]+)/); if (mm && !dev2) dev2 = mm[1]; });
      for (let i = 0; i < 120 && !dev2; i++) await sleep(100);
      const port2 = dev2 ? new URL(dev2).port : null;
      check("竖屏阶段：启动第二个无头 Chrome（720×1280 竖屏假摄像头）", !!port2);
      if (port2) {
        const info2 = await (await fetch(`http://127.0.0.1:${port2}/json/new?${encodeURIComponent("about:blank")}`, { method: "PUT" })).json();
        const p2 = new CDP(info2.webSocketDebuggerUrl);
        extras.cdps.push(p2);
        await p2.open(); await p2.send("Runtime.enable"); await p2.send("Page.enable");
        await p2.send("Emulation.setDeviceMetricsOverride", { width: 390, height: 844, deviceScaleFactor: 2, mobile: true });
        await p2.send("Page.navigate", { url: `${BASE}/phone` });
        const sz = await waitFor(async () => { const s = await status(); return s.phone?.streaming && s.stream.width === 480 && s.stream.height === 854 ? s : null; }, 15000);
        check("竖屏手机推流：长边 854 上限生效 → 480×854（旧算法会得到 854×1518）", !!sz, JSON.stringify((await status()).stream));
        const s2 = await status();
        const v2 = s2.vcam;
        check("竖屏手机画面进入竖屏虚拟摄像头（720×1280 持续送帧）",
          s2.phone?.streaming === true && v2.active === true && v2.active_size && v2.active_size[0] === 720 && v2.active_size[1] === 1280,
          `stream=${s2.stream.width}x${s2.stream.height} vcam=${JSON.stringify(v2.active_size)} fps=${s2.stream.fps}`);
        await sleep(600);
        await p2.screenshot(join(SHOTS, "phone_portrait.png"));
        check("竖屏手机页无未捕获 JS 异常", p2.exceptions().length === 0, p2.exceptions().join(" | "));
      }
    }
  } catch (e) {
    check("测试执行未中断", false, e && e.stack ? e.stack : String(e));
  }
  return finish(srv, chrome, userDir, phoneCDP, consoleCDP);
}

async function finish(srv, chrome, userDir, phoneCDP, consoleCDP) {
  try { phoneCDP?.close(); } catch { /* ignore */ }
  try { consoleCDP?.close(); } catch { /* ignore */ }
  for (const c of extras.cdps) { try { c.close(); } catch { /* ignore */ } }
  await sleep(200);
  try { chrome?.kill(); } catch { /* ignore */ }
  for (const p of extras.procs) { try { p.kill(); } catch { /* ignore */ } }
  await sleep(600);
  try { srv?.kill(); } catch { /* ignore */ }
  if (userDir) { try { rmSync(userDir, { recursive: true, force: true }); } catch { /* ignore */ } }
  for (const d of extras.dirs) { try { rmSync(d, { recursive: true, force: true }); } catch { /* ignore */ } }
  const passed = results.filter((r) => r.ok).length;
  const failed = results.filter((r) => !r.ok);
  console.log(`\n================ 浏览器端到端：${passed} 通过 / ${failed.length} 失败 ================`);
  for (const f of failed) console.log(`  FAIL: ${f.name}  ${f.detail}`);
  process.exitCode = failed.length ? 1 : 0;
}

main();
