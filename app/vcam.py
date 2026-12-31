"""虚拟摄像头输出层。

通过 pyvirtualcam 把帧送进系统的虚拟摄像头设备（Windows 下优先 OBS Virtual Camera 的 DirectShow
设备，其次 UnityCapture）。会议/直播软件（Zoom、腾讯会议、钉钉、视频号直播伴侣、OBS、浏览器等）
会把该设备当作普通摄像头枚举。

设计要点：
- 输出尺寸可选：横屏 1280x720 / 竖屏 720x1280 / 竖屏超清 1080x1920（30fps），
  手机画面按比例缩放后居中、不足处补黑边（letterbox）；竖屏直播（视频号/抖音）选竖屏即可避免两侧大黑边；
- 驱动不可用时不阻塞主流程：available=False + error 文案，由控制台提示，其余功能照常；
- 打开失败（被占用等）自动 3 秒后重试；切换尺寸时自动按新尺寸重开设备；
- 与 Hub 通过条件变量协作，只处理最新一帧，天然丢弃积压帧。
"""
import io
import threading
import time

from .log import log

MODES = {
    "landscape": (1280, 720),     # 横屏 16:9
    "portrait": (720, 1280),      # 竖屏 9:16
    "portrait_hd": (1080, 1920),  # 竖屏超清 9:16
}
DEFAULT_MODE = "landscape"
CAM_FPS = 30
CAM_W, CAM_H = MODES[DEFAULT_MODE]


def mode_size(mode):
    return MODES.get(mode) or MODES[DEFAULT_MODE]


OBS_OCCUPIED_HINT = (
    "OBS Virtual Camera 被占用：OBS Studio 里正开着「虚拟摄像机」（同一个驱动同一时间只能给一个程序用）。\n"
    "请二选一：\n"
    "① 想让 PhoneCam 当系统摄像头（腾讯会议 / 直播伴侣等）：到 OBS 底部「控件」点「停止虚拟摄像机」（OBS 不用关），"
    "等 3 秒本页自动恢复，再打开右上角开关。\n"
    "② 只想在 OBS 里用手机画面：不用管这个提示，在 OBS 加「浏览器源」，地址填 http://127.0.0.1:8765/live（不占用虚拟摄像头驱动）。"
)
OBS_MISSING_HINT = "未安装 OBS Virtual Camera 驱动（安装 OBS Studio 后即可用）"
UNITY_MISSING_HINT = "未安装 UnityCapture 驱动"


def describe_error(backend, err):
    """把 pyvirtualcam 的原始报错翻译成可操作的中文提示（区分“被占用”与“未安装”）。"""
    msg = str(err)
    low = msg.lower()
    if backend == "obs":
        if "could not be started" in low:
            return OBS_OCCUPIED_HINT
        if "device not found" in low:
            return OBS_MISSING_HINT
    elif backend == "unitycapture":
        if "no camera registered" in low:
            return UNITY_MISSING_HINT
    return "%s: %s" % (backend, msg)


def _fit_letterbox(im, w: int, h: int):
    from PIL import Image
    iw, ih = im.size
    if (iw, ih) == (w, h):
        return im
    s = min(w / iw, h / ih)
    nw, nh = max(1, int(round(iw * s))), max(1, int(round(ih * s)))
    resized = im.resize((nw, nh), Image.BILINEAR)
    canvas = Image.new("RGB", (w, h), (0, 0, 0))
    canvas.paste(resized, ((w - nw) // 2, (h - nh) // 2))
    return canvas


class VirtualCamManager:
    def __init__(self, hub):
        self.hub = hub
        self.enabled = False
        self.probed = False
        self.auto_enable = False   # 驱动恢复可用时是否自动开启（用户手动关闭后不再自动开）
        self.available = None  # True / False；None 表示尚未探测
        self.device = ""
        self.backend = ""
        self.error = ""
        self.frames_sent = 0
        self.raw_frames = 0        # 走 H.264 直通帧（零图像处理）发送的帧数
        self.jpeg_frames = 0       # 走 JPEG 回落路径（PIL 解码 + 缩放）发送的帧数（直通在线时应不增长）
        self._cam = None
        self._mode = None          # 当前已打开设备对应的模式
        self._size = None
        self._last_seq = 0
        self._last_raw_seq = 0
        self._next_retry = 0.0
        self._probe_lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="vcam", daemon=True)

    # ---------------------------------------------------------------- 探测
    def probe(self):
        """探测本机是否有可用的虚拟摄像头后端（按默认横屏尺寸试开），不改变 enabled 状态。
        加锁：vcam 线程与「重新检测」按钮（HTTP 线程）可能同时探测同一设备。
        设备已由本程序打开（正常输出中）时直接视为可用——此时再试开会和自己冲突并被误判为「被占用」。"""
        with self._probe_lock:
            if self._cam is not None:
                self.available = True
                self.probed = True
                self.error = ""
                return
            self._probe_locked()

    def request_reprobe(self):
        """控制台「重新检测」按钮：立即重探一次驱动，不必等 3 秒重试周期。"""
        self._next_retry = 0.0
        self.probe()
        if self.available and self.auto_enable and not self.enabled:
            with self.hub.cond:
                self.enabled = True
                self.hub.cond.notify_all()
        return {"ok": True, "available": bool(self.available), "error": self.error}

    def _probe_locked(self):
        try:
            import pyvirtualcam  # noqa: F401
        except Exception:
            self.available = False
            self.probed = True
            self.error = "未安装 pyvirtualcam（执行 pip install pyvirtualcam）"
            return
        errs = {}
        w, h = MODES[DEFAULT_MODE]
        for backend in ("obs", "unitycapture"):
            cam = None
            try:
                import pyvirtualcam
                cam = pyvirtualcam.Camera(
                    width=w, height=h, fps=CAM_FPS, backend=backend, print_fps=False
                )
                self.device = cam.device
                self.backend = backend
                self.available = True
                self.probed = True
                self.error = ""
                return
            except Exception as e:  # 该后端不可用，换下一个
                errs[backend] = describe_error(backend, e)
            finally:
                if cam is not None:
                    try:
                        cam.close()
                    except Exception:
                        pass
        self.available = False
        self.probed = True
        obs_err = errs.get("obs", "")
        if obs_err == OBS_OCCUPIED_HINT:
            # 驱动装了、只是被 OBS 占着：直接给可操作提示，不掺 unitycapture 的噪音
            self.error = obs_err
        else:
            detail = "；".join(v for v in (errs.get("obs"), errs.get("unitycapture")) if v)
            self.error = "未找到可用虚拟摄像头驱动：" + detail

    # ---------------------------------------------------------------- 启停
    def start_thread(self):
        if not self._thread.is_alive():
            self._thread.start()

    def _open(self, size, mode):
        import pyvirtualcam
        from pyvirtualcam import PixelFormat
        w, h = size
        cam = pyvirtualcam.Camera(
            width=w,
            height=h,
            fps=CAM_FPS,
            fmt=PixelFormat.RGB,
            backend=self.backend or "obs",
            print_fps=False,
        )
        self._cam = cam
        self._size = (w, h)
        self._mode = mode
        self.device = cam.device
        self.error = ""

    def _close_cam(self):
        cam, self._cam = self._cam, None
        self._mode = None
        self._size = None
        if cam is not None:
            try:
                cam.close()
            except Exception:
                pass

    def shutdown(self):
        self.enabled = False
        with self.hub.cond:
            self.hub.cond.notify_all()
        # 交给工作线程关闭设备；等待片刻仍未关则由主线程兜底
        if self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._close_cam()

    # ---------------------------------------------------------------- 推帧
    def _push(self, jpeg: bytes, mirror: bool, size):
        import numpy as np
        from PIL import Image, ImageOps

        w, h = size
        im = Image.open(io.BytesIO(jpeg))
        im = im.convert("RGB")
        if mirror:
            im = ImageOps.mirror(im)
        im = _fit_letterbox(im, w, h)
        arr = np.asarray(im, dtype=np.uint8)
        self._cam.send(arr)
        self.frames_sent += 1
        self.jpeg_frames += 1

    def _push_raw(self, raw: bytes, size):
        """直通帧：ffmpeg 已按目标尺寸缩放/补边/镜像成 RGB24，这里只包一层零拷贝视图直接发送。"""
        import numpy as np

        w, h = size
        if len(raw) != w * h * 3:
            raise ValueError("直通帧长度不符：%d != %d" % (len(raw), w * h * 3))
        arr = np.frombuffer(raw, dtype=np.uint8).reshape(h, w, 3)
        self._cam.send(arr)
        self.frames_sent += 1
        self.raw_frames += 1

    def _run(self):
        """工作线程状态机：
        - 关闭态：若设备还开着则释放，然后等待；
        - 开启态但尺寸/模式变了：释放设备，按新尺寸重开；
        - 开启态且设备未打开：到点就尝试打开（不依赖是否有新帧，保证设备立即可被应用枚举）；
        - 设备已打开且来了新帧：推送到虚拟摄像头。
        """
        hub = self.hub
        while True:
            # 驱动不可用（被 OBS 占着 / 驱动刚装好）时定期重探；OBS 停止虚拟摄像机后自动接管
            if not self.enabled and not self.available:
                if time.time() >= self._next_retry:
                    self._next_retry = time.time() + 3.0
                    self.probe()
                    if self.available:
                        log("虚拟摄像头恢复可用：%s（后端 %s）" % (self.device, self.backend))
                        if self.auto_enable:
                            self._next_retry = 0.0   # 立即打开设备
                            with hub.cond:
                                self.enabled = True
                                hub.cond.notify_all()
                            log("虚拟摄像头已自动开启")
            with hub.cond:
                while True:
                    mode = hub.settings.get("vcam_mode") or DEFAULT_MODE
                    size = mode_size(mode)
                    if not self.enabled:
                        if self._cam is not None:
                            break  # 去关闭
                        if self.available is False:
                            # 驱动不可用（如被 OBS 虚拟摄像机占用）：到点退出内层，回外层做 probe 重探
                            if time.time() >= self._next_retry:
                                break
                            hub.cond.wait(0.2)
                            continue
                        hub.cond.wait(0.5)
                        continue
                    if self._cam is not None and (self._mode != mode or self._size != size):
                        break  # 去按新尺寸重开
                    if self._cam is None:
                        if not self.available:
                            hub.cond.wait(0.5)
                            continue
                        if time.time() >= self._next_retry:
                            break  # 去打开（即使暂无新帧）
                        hub.cond.wait(0.2)
                        continue
                    if hub.jpeg_seq != self._last_seq or hub.raw_seq != self._last_raw_seq:
                        break  # 有新帧（JPEG 或 H.264 直通帧）可推
                    hub.cond.wait(0.5)
                enabled = self.enabled
                mode = hub.settings.get("vcam_mode") or DEFAULT_MODE
                size = mode_size(mode)
                have_new = hub.jpeg_seq != self._last_seq
                seq = hub.jpeg_seq
                jpeg = hub.jpeg
                raw = hub.raw
                raw_seq = hub.raw_seq
                raw_w, raw_h = hub.raw_w, hub.raw_h
                raw_ts = hub.raw_ts
                mirror = bool(hub.settings.get("mirror"))
            if not enabled:
                self._close_cam()
                continue
            if self._cam is not None and (self._mode != mode or self._size != size):
                self._close_cam()
                continue
            if self._cam is None:
                try:
                    self._open(size, mode)
                except Exception as e:
                    self.error = "打开虚拟摄像头失败（%dx%d）：%s" % (size[0], size[1], e)
                    self._next_retry = time.time() + 3.0
                    with hub.cond:
                        hub.cond.wait(0.3)
                    continue
            raw_ok = (raw is not None and raw_seq != self._last_raw_seq and (raw_w, raw_h) == tuple(size))
            if raw_ok:
                # 优先直通帧：省掉 PIL 解 JPEG 与缩放（1080×1920 下每帧约 43ms）
                self._last_raw_seq = raw_seq
                self._last_seq = seq
                try:
                    self._push_raw(raw, size)
                except Exception as e:
                    self.error = "推送到虚拟摄像头失败（直通帧）：%s" % e
                    self._last_raw_seq = 0
                    self._close_cam()
                    self._next_retry = time.time() + 3.0
                continue
            # 直通管线在线（近期持续收到直通帧）：JPEG 一律跳过，不回落 PIL 解码/放大。
            # 否则 JPEG 帧率略高于直通帧率（实测 26 vs 17 fps）时，每来一帧 JPEG 就多做一次
            # PIL 解码+放大（1080×1920 约 40ms），把直通读帧线程饿住，CPU 占用反而翻倍。
            if raw is not None and (raw_w, raw_h) == tuple(size) and (time.time() - raw_ts) < 1.0:
                self._last_seq = seq        # 标记该 JPEG 帧已处理（跳过），避免内层等待循环空转
                continue
            if not have_new or jpeg is None:
                continue
            self._last_seq = seq
            try:
                self._push(jpeg, mirror, size)
            except Exception as e:
                self.error = "推送到虚拟摄像头失败：%s" % e
                self._close_cam()
                self._next_retry = time.time() + 3.0

    # ---------------------------------------------------------------- 状态
    def status(self):
        mode = self.hub.settings.get("vcam_mode") or DEFAULT_MODE
        w, h = mode_size(mode)
        active_size = list(self._size) if self._size else None
        return {
            "available": self.available,
            "probed": self.probed,
            "enabled": bool(self.enabled),
            "active": self._cam is not None,
            "device": self.device,
            "backend": self.backend,
            "mode": mode,
            "size": [w, h] if self._cam is None else active_size,
            "target_size": [w, h],
            "active_size": active_size,
            "modes": {k: list(v) for k, v in MODES.items()},
            "fps": CAM_FPS,
            "frames_sent": self.frames_sent,
            "raw_frames": self.raw_frames,
            "jpeg_frames": self.jpeg_frames,
            "error": self.error,
        }
