"""帧中枢（Hub）：手机会话管理、帧分发、状态统计、控制入口、快照、MJPEG 订阅。

数据流：
    手机 WS ──publish──▶ Hub(最新帧 + 条件变量)
                             ├─▶ 虚拟摄像头线程（vcam.py）
                             ├─▶ 录制线程（recorder.py → ffmpeg）
                             ├─▶ MJPEG 订阅队列（控制台预览）
                             └─▶ 快照（同步取最新帧）
"""
import io
import json
import os
import queue
import threading
import time
from collections import deque

from . import __version__
from . import beauty as beauty_mod
from . import h264in
from .log import log
from .recorder import AUDIO_MAGIC, Recorder
from .vcam import MODES as VCAM_MODES, VirtualCamManager
from .wsproto import WSClosed


def default_record_dir(data_dir=""):
    """系统「下载」文件夹（Windows 走注册表 User Shell Folders，可处理重定向）；不可用时退回 data/recordings。"""
    if os.name == "nt":
        try:
            import winreg
            key = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
                val, _ = winreg.QueryValueEx(k, "{374DE290-123F-4565-9164-39C4925E467B}")
                p = os.path.expandvars(str(val))
            if p:
                os.makedirs(p, exist_ok=True)
                if os.path.isdir(p) and os.access(p, os.W_OK):
                    return os.path.abspath(p)
        except Exception:
            pass
    p = os.path.join(os.path.expanduser("~"), "Downloads")
    try:
        os.makedirs(p, exist_ok=True)
        if os.path.isdir(p) and os.access(p, os.W_OK):
            return p
    except Exception:
        pass
    if data_dir:
        fb = os.path.join(data_dir, "recordings")
        try:
            os.makedirs(fb, exist_ok=True)
        except Exception:
            pass
        return fb
    return p


def default_settings():
    return {
        "mirror": False,
        "rotate": 0,               # 0 / 180：手机倒置安装时旋转 180°
        "record_dir": "",          # 录制保存目录（空 = 系统「下载」文件夹，由 Hub 解析为绝对路径）
        "max_width": 1280,
        "fps": 30,
        "quality": 0.86,
        "vcam_mode": "landscape",   # landscape 1280x720 / portrait 720x1280 / portrait_hd 1080x1920
        "beauty": beauty_mod.default_beauty(),
    }


MAX_WIDTHS = (640, 854, 1280, 1920)


def jpeg_size(data: bytes):
    """从 JPEG 的 SOF 段读出宽高，避免为统计去解码整帧。"""
    n = len(data)
    if n < 4 or data[0] != 0xFF or data[1] != 0xD8:
        return 0, 0
    i = 2
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        m = data[i + 1]
        if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h = (data[i + 5] << 8) | data[i + 6]
            w = (data[i + 7] << 8) | data[i + 8]
            return w, h
        if m in (0xD8, 0xD9, 0x01) or 0xD0 <= m <= 0xD7:
            i += 2
            continue
        if i + 3 >= n:
            break
        ln = (data[i + 2] << 8) | data[i + 3]
        if ln < 2:
            break
        i += 2 + ln
    return 0, 0


class PhoneSession:
    """一部已连接手机的会话状态。"""

    def __init__(self, ws, name="手机"):
        self.ws = ws
        self.name = name
        self.device = ""
        self.width = 0
        self.height = 0
        self.phone_fps = 0.0
        self.phone_kbps = 0
        # 手机接入地址（由 run.py 按实际协议/端口/局域网 IP 写入）；控制台据此生成二维码与地址
        self.phone_urls = []
        self.drop = 0
        self.rtt_ms = None
        self.codec = "jpeg"        # 手机当前推流编码：jpeg（旧链路）/ h264（WebCodecs 硬编，PC 端 ffmpeg 解码）
        self.connected_at = time.time()
        self.last_seen = time.time()
        self.frames = 0
        self.closed = False
        self.outbox = queue.Queue(maxsize=32)

    def push_json(self, obj):
        if self.closed:
            return
        try:
            self.outbox.put_nowait(json.dumps(obj, ensure_ascii=False))
        except queue.Full:
            pass

    def drain_outbox(self):
        while not self.closed:
            try:
                item = self.outbox.get_nowait()
            except queue.Empty:
                break
            try:
                self.ws.send_text(item)
            except WSClosed:
                self.closed = True
                break


class Hub:
    def __init__(self, data_dir, settings=None, vcam_auto=True):
        self.data_dir = data_dir
        self.rec_dir = os.path.join(data_dir, "recordings")
        self.cap_dir = os.path.join(data_dir, "captures")
        os.makedirs(self.rec_dir, exist_ok=True)
        os.makedirs(self.cap_dir, exist_ok=True)

        self.settings_file = os.path.join(data_dir, "settings.json")
        self.settings = default_settings()
        # 优先级：默认值 < data/settings.json（上次运行保存）< 构造参数传入的 settings
        saved = self._read_saved_settings()
        if saved:
            self._apply_settings(saved)
        if settings:
            self._apply_settings(settings)
        # 录制目录：未指定或无效时默认系统「下载」文件夹
        self.settings["record_dir"] = self._resolve_record_dir(self.settings.get("record_dir"))

        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)

        # 最新帧
        self.seq = 0
        self.jpeg = None
        self.jpeg_ts = 0.0
        self.jpeg_seq = 0
        self.frame_w = 0
        self.frame_h = 0
        self.total_frames = 0
        self._frame_log = deque(maxlen=900)  # (ts, bytes)：解码后交给下游的帧
        # 手机→电脑 的实际入站字节（JPEG 整帧 / PCV1 分片）；控制台「码率」按它算，
        # 否则 H.264 模式会把 PC 端 ffmpeg 转出的中间 JPEG 体积当成手机上传码率（虚高 4 倍）
        self._wire_log = deque(maxlen=2400)

        # 手机与订阅者（主/副机：phone = 当前主会话，画面/音频/录制均取主；最多 1 台副机待切换）
        self.phone = None
        self._others = []          # 副机会话列表（最长 1 个）
        self._mjpeg_subs = set()
        self.last_snapshot = None

        self._vcam_auto = bool(vcam_auto)
        self.vcam = VirtualCamManager(self)
        self.recorder = Recorder(self, self.rec_dir)
        # H.264 硬编接入：PC 端要有 ffmpeg 才能解码手机 H.264（没有则手机自动走 JPEG）
        self.h264_ok = h264in.available()
        self.h264_ingest = None
        # H.264 直通原始帧（RGB24，已按虚拟摄像头目标尺寸缩放/补边/镜像）：vcam 直接发送，不再经过 JPEG
        self.raw = None
        self.raw_seq = 0
        self.raw_w = 0
        self.raw_h = 0
        self.raw_ts = 0.0

    # ---------------------------------------------------------------- 生命周期
    def start(self):
        self.vcam.probe()
        self.vcam.auto_enable = bool(self._vcam_auto)
        self.vcam.enabled = bool(self._vcam_auto and self.vcam.available)
        if self.vcam.available:
            log("虚拟摄像头可用：%s（后端 %s）" % (self.vcam.device, self.vcam.backend))
        else:
            log("虚拟摄像头不可用：%s" % self.vcam.error)
        self.vcam.start_thread()
        self.recorder.start_thread()

    def shutdown(self):
        if self.recorder.active:
            self.recorder.stop()
        self._close_h264()
        self.vcam.shutdown()
        sess = self.phone
        if sess is not None:
            sess.push_json({"type": "bye"})
            sess.drain_outbox()
            sess.closed = True
            try:
                sess.ws.close(1001, "server shutdown")
            except Exception:
                pass

    # ---------------------------------------------------------------- 帧入口
    def publish(self, jpeg: bytes, session: PhoneSession, source: str = "jpeg"):
        if not jpeg:
            return
        session.codec = source
        now = time.time()
        w, h = jpeg_size(jpeg)
        with self.cond:
            self.seq += 1
            self.jpeg = jpeg
            self.jpeg_ts = now
            self.jpeg_seq = self.seq
            self.frame_w, self.frame_h = w, h
            self.total_frames += 1
            self._frame_log.append((now, len(jpeg)))
            if source == "jpeg":
                self._wire_log.append((now, len(jpeg)))
            subs = list(self._mjpeg_subs)
            self.cond.notify_all()
        session.last_seen = now
        session.frames += 1
        for q in subs:
            self._offer(q, jpeg)

    def publish_raw(self, data: bytes, w: int, h: int, session: PhoneSession):
        """H.264 直通帧（RGB24，虚拟摄像头目标尺寸）：只留给 vcam 直接发送，不参与 JPEG 统计/订阅。"""
        if not data:
            return
        now = time.time()
        with self.cond:
            self.raw = data
            self.raw_w = w
            self.raw_h = h
            self.raw_ts = now
            self.raw_seq += 1
            self.cond.notify_all()
        session.last_seen = now

    def _raw_target(self):
        """虚拟摄像头当前需要的直通帧规格 (w, h, mirror)；未开启/不可用时返回 None。"""
        v = self.vcam
        if not v.enabled or not v.available:
            return None
        w, h = VCAM_MODES.get(self.settings.get("vcam_mode") or "landscape") or VCAM_MODES["landscape"]
        return (w, h, bool(self.settings.get("mirror")))

    def _sync_raw(self, ing):
        """直通目标随虚拟摄像头开关 / 尺寸 / 镜像变化时重启直通解码器（规格没变时是空操作）。"""
        tgt = self._raw_target()
        if tgt != ing.raw_target():
            ing.set_raw_target(tgt)

    @staticmethod
    def _offer(q: queue.Queue, jpeg: bytes):
        try:
            q.put_nowait(jpeg)
        except queue.Full:
            try:
                q.get_nowait()
            except queue.Empty:
                pass
            try:
                q.put_nowait(jpeg)
            except queue.Full:
                pass

    # ---------------------------------------------------------------- MJPEG 订阅
    def subscribe_mjpeg(self):
        q = queue.Queue(maxsize=3)
        with self.cond:
            self._mjpeg_subs.add(q)
            img = self.jpeg
        if img is not None:
            try:
                q.put_nowait(img)
            except queue.Full:
                pass
        return q

    def unsubscribe_mjpeg(self, q):
        with self.cond:
            self._mjpeg_subs.discard(q)

    # ---------------------------------------------------------------- 配置快照
    def _settings_snapshot(self):
        snap = dict(self.settings)
        snap["beauty"] = dict(self.settings.get("beauty") or {})
        return snap

    # ---------------------------------------------------------------- 手机会话
    MAX_PHONES = 2

    def serve_phone(self, ws, name="手机"):
        """在独立线程中服务一条手机 WebSocket 连接，阻塞直到断开。

        主/副机策略：空闲直接成为主会话；已有会话时新连接成为主会话、旧主降为副机；
        已满 2 台且无同名 → 替换最旧的副机（发 replaced）；同名重连原位替换。
        帧与音频只接受主会话；主会话断开时副机自动升为主。
        """
        sess = PhoneSession(ws, name)
        victims = []
        with self.cond:
            existing = ([self.phone] if self.phone is not None else []) + self._others
            dup = next((s for s in existing if s is not sess and s.name == name), None)
            if dup is not None:
                # 同名重连：原位替换（主还主、副还副）
                if self.phone is dup:
                    self.phone = sess
                else:
                    self._others[self._others.index(dup)] = sess
                victims.append(dup)
            elif self.phone is None:
                self.phone = sess
            else:
                # 新连接优先展示：旧主降为副机；副机满员时替换最旧的副机
                if len(self._others) >= max(0, self.MAX_PHONES - 1):
                    victims.append(self._others.pop(0))
                self._others.append(self.phone)
                self.phone = sess
            settings = self._settings_snapshot()
        for v in victims:
            if v is None:
                continue
            v.closed = True
            v.push_json({"type": "replaced"})
            try:
                v.ws.close(4000, "replaced")
            except Exception:
                pass
        log("手机已连接：%s" % name)
        sess.push_json({"type": "config", "video_h264": bool(self.h264_ok), **settings})
        # 告诉手机当前是否在录制（连着时就开始录，手机据此开关麦克风）
        sess.push_json({"type": "record", "on": bool(self.recorder.active)})
        last_ping = 0.0
        try:
            while not sess.closed:
                try:
                    msg = ws.recv(0.2)
                except WSClosed:
                    break
                now = time.time()
                if msg is not None:
                    op, payload = msg
                    sess.last_seen = now
                    if op == 0x2:  # 二进制：音频分片（PCA1）/ H.264 硬编分片（PCV1）/ 一帧 JPEG
                        if sess is self.phone:
                            if payload[:4] == AUDIO_MAGIC:
                                self.recorder.feed_audio(payload)
                            elif payload[:4] == h264in.H264_MAGIC:
                                self.feed_h264(payload, sess)
                            else:
                                self.publish(payload, sess)
                        else:
                            # 副机：只累计统计（用于状态展示），画面/音频不进管线
                            if payload[:4] != AUDIO_MAGIC and payload[:4] != h264in.H264_MAGIC:
                                sess.frames += 1
                    else:
                        self._handle_phone_text(sess, payload)
                sess.drain_outbox()
                if now - last_ping > 2.0:
                    sess.push_json({"type": "ping", "t": int(now * 1000)})
                    last_ping = now
                if now - sess.last_seen > 15.0:
                    log("手机心跳超时，断开")
                    break
        finally:
            sess.closed = True
            self._close_h264(sess)
            with self.cond:
                if self.phone is sess:
                    # 主会话断开：副机自动升为主
                    self.phone = self._others.pop(0) if self._others else None
                elif sess in self._others:
                    self._others.remove(sess)
            try:
                ws.close()
            except Exception:
                pass
            log("手机已断开：%s（共 %d 帧）" % (sess.name, sess.frames))

    def switch_phone(self, name: str = "", index: int = -1):
        """把一台副机切换为主画面会话（原主降为副机）。按 name 或 index（others 下标）定位。

        录制中不允许切换：H.264 直存流不能混入另一台手机的码流（JPEG 转码也会串源）。
        """
        if self.recorder.active:
            return {"ok": False, "error": "录制中不允许切换主画面，请先停止录制"}
        with self.cond:
            target = None
            if name:
                target = next((s for s in self._others if s.name == name), None)
            elif 0 <= index < len(self._others):
                target = self._others[index]
            if target is None:
                return {"ok": False, "error": "没有匹配的副机（当前 %d 台副机）" % len(self._others)}
            old = self.phone
            self.phone = target
            self._others[self._others.index(target)] = old
        # H.264 解码管线绑定旧主会话，直接关闭；新主的分片到达时按其会话重建
        self._close_h264()
        log("主画面已切换：%s" % target.name)
        return {"ok": True, "active": target.name}

    # ---------------------------------------------------------------- H.264 硬编接入
    def _close_h264(self, sess=None):
        """关闭 H.264 解码管线（sess=None 表示无条件关闭）。"""
        ing = self.h264_ingest
        if ing is None:
            return
        if sess is not None and ing.session is not sess:
            return
        self.h264_ingest = None
        with self.cond:
            self.raw = None
            self.raw_w = 0
            self.raw_h = 0
            self.raw_seq += 1        # 唤醒 vcam：直通帧已清空，回落 JPEG 路径
            self.cond.notify_all()
        try:
            ing.close()
        except Exception:
            pass

    def feed_h264(self, payload: bytes, sess: PhoneSession):
        """收到手机端 H.264 分片（PCV1 + 标志字节 + Annex-B）→ 交 ffmpeg 解码，产出 JPEG 帧再走 publish。"""
        key = len(payload) > 4 and bool(payload[4] & 1)
        data = payload[5:]
        if not data:
            return
        # 录制直存：录制器处于 h264 模式且已武装时，把原始分片原样写入录制管道（未录制时为空操作）
        self.recorder.feed_h264(key, data)
        ing = self.h264_ingest
        if ing is None or ing.session is not sess or not ing.alive:
            if ing is not None:
                self._close_h264()
            ing = h264in.H264Ingest(self, sess)
            if not ing.start():
                sess.codec = "jpeg"
                if not getattr(sess, "_h264_err_noted", False):
                    sess._h264_err_noted = True
                    log("H.264 解码器启动失败：%s（手机端会继续/退回 JPEG 推流）" % ing.error)
                return
            self.h264_ingest = ing
            log("手机 H.264 硬编推流已接入（PC 端 ffmpeg 解码 → JPEG 管线）")
        self._sync_raw(ing)
        if not ing.feed(key, data):
            self._close_h264(sess)
            return
        with self.cond:
            self._wire_log.append((time.time(), len(payload)))

    @staticmethod
    def _handle_phone_text(sess: PhoneSession, payload: bytes):
        try:
            data = json.loads(payload.decode("utf-8"))
        except Exception:
            return
        t = data.get("type")
        if t == "hello":
            sess.name = str(data.get("name") or sess.name)[:40]
            sess.device = str(data.get("device") or "")[:80]
            try:
                sess.width = int(data.get("w") or 0)
                sess.height = int(data.get("h") or 0)
            except Exception:
                pass
        elif t == "pong":
            try:
                sess.rtt_ms = max(0.0, round(time.time() * 1000 - float(data["t"]), 1))
                # 回传给手机端用于显示“延迟”
                sess.push_json({"type": "rtt", "ms": sess.rtt_ms})
            except Exception:
                pass
        elif t == "stats":
            try:
                sess.phone_fps = float(data.get("fps") or 0)
                sess.phone_kbps = int(data.get("kbps") or 0)
                sess.drop = int(data.get("drop") or 0)
                if data.get("w"):
                    sess.width = int(data["w"])
                    sess.height = int(data.get("h") or 0)
                if data.get("device"):
                    sess.device = str(data["device"])[:80]
            except Exception:
                pass

    # ---------------------------------------------------------------- 统计
    def measured_fps(self):
        now = time.time()
        with self.cond:
            log = list(self._frame_log)
        n = sum(1 for t, _ in log if now - t <= 1.5)
        return n / 1.5 if n else 0.0

    def status(self):
        now = time.time()
        with self.cond:
            log = [x for x in self._frame_log if now - x[0] <= 3.0]
            self._frame_log = deque(log, maxlen=self._frame_log.maxlen)
            wlog = [x for x in self._wire_log if now - x[0] <= 3.0]
            self._wire_log = deque(wlog, maxlen=self._wire_log.maxlen)
            sess = self.phone
            jpeg_ts = self.jpeg_ts
            fw, fh = self.frame_w, self.frame_h
            settings = self._settings_snapshot()
            total = self.total_frames

        recent = [x for x in log if now - x[0] <= 1.0]
        fps = float(len(recent))
        recent_wire = [x for x in wlog if now - x[0] <= 1.0]
        kbps = round(sum(n for _, n in recent_wire) * 8 / 1000.0, 1)

        phone = None
        if sess is not None and not sess.closed:
            phone = {
                "name": sess.name,
                "device": sess.device,
                "width": sess.width,
                "height": sess.height,
                "phone_fps": sess.phone_fps,
                "phone_kbps": sess.phone_kbps,
                "rtt_ms": sess.rtt_ms,
                "drop": sess.drop,
                "codec": sess.codec,
                "connected_at": sess.connected_at,
                "frames": sess.frames,
                "streaming": (now - sess.last_seen) < 1.6 and (now - jpeg_ts) < 2.0,
            }
        with self.cond:
            others = list(self._others)
        second = None
        for o in others:
            if o.closed:
                continue
            second = {
                "name": o.name,
                "device": o.device,
                "codec": o.codec,
                "frames": o.frames,
                "phone_fps": o.phone_fps,
                "last_seen_age_ms": int((now - o.last_seen) * 1000),
            }
            break

        return {
            "ok": True,
            "app": "phonecam",
            "version": __version__,
            "now": now,
            "phone": phone,
            "second_phone": second,
            "phone_urls": list(self.phone_urls),
            "stream": {
                "fps": fps,
                "kbps": kbps,
                "width": fw,
                "height": fh,
                "codec": (sess.codec if sess is not None and not sess.closed else "jpeg"),
                "last_frame_age_ms": int((now - jpeg_ts) * 1000) if jpeg_ts else None,
                "total_frames": total,
            },
            "h264_ready": bool(self.h264_ok),
            "settings": settings,
            "vcam": self.vcam.status(),
            "recording": self.recorder.status(),
            "last_snapshot": self.last_snapshot,
        }

    # ---------------------------------------------------------------- 控制
    def control(self, payload: dict):
        action = str(payload.get("action") or "")
        if action == "vcam":
            return self.set_vcam(bool(payload.get("on")))
        if action == "vcam_reprobe":
            return self.vcam.request_reprobe()
        if action == "record":
            if payload.get("on"):
                r = self.recorder.start()
            else:
                r = self.recorder.stop()
            if r.get("ok"):
                # 通知手机开始/停止采集麦克风（失败不影响录制本身）
                sess = self.phone
                if sess is not None and not sess.closed:
                    sess.push_json({"type": "record", "on": bool(self.recorder.active)})
                    try:
                        sess.drain_outbox()
                    except Exception:
                        pass
            return r
        if action == "snapshot":
            return self.snapshot()
        if action == "switch_camera":
            sess = self.phone
            if sess is None or sess.closed:
                return {"ok": False, "error": "当前没有连接的手机"}
            sess.push_json({"type": "switch_camera"})
            sess.drain_outbox()
            return {"ok": True}
        if action == "switch_phone":
            return self.switch_phone(name=str(payload.get("name") or ""),
                                     index=int(payload.get("index", -1)))
        if action == "settings":
            return self.update_settings(payload)
        if action == "kick":
            sess = self.phone
            if sess is None or sess.closed:
                return {"ok": False, "error": "当前没有连接的手机"}
            sess.push_json({"type": "replaced"})
            sess.drain_outbox()
            sess.closed = True
            try:
                sess.ws.close(4000, "kicked")
            except Exception:
                pass
            return {"ok": True}
        return {"ok": False, "error": "未知操作：%s" % action}

    def set_vcam(self, on: bool):
        v = self.vcam
        if on and v.available is False:
            return {"ok": False, "error": v.error or "虚拟摄像头不可用"}
        v.enabled = bool(on)
        v.auto_enable = bool(on)   # 手动关闭后，驱动恢复也不再自动开
        if on:
            v._next_retry = 0.0    # 立即打开设备，不用等重试周期
        with self.cond:
            self.cond.notify_all()
        log("虚拟摄像头已%s" % ("开启" if on else "关闭"))
        return {"ok": True, "enabled": v.enabled}

    def _apply_settings(self, payload: dict):
        """把 payload 合并进 self.settings（含钳制与校验），不负责锁/广播/落盘。返回新快照。"""
        s = self.settings
        if not isinstance(payload, dict):
            return dict(s)
        if "mirror" in payload:
            s["mirror"] = bool(payload["mirror"])
        if "rotate" in payload:
            try:
                s["rotate"] = 180 if int(payload["rotate"]) % 360 == 180 else 0
            except Exception:
                pass
        if "record_dir" in payload:
            raw = str(payload.get("record_dir") or "").strip().strip('"')
            s["record_dir"] = self._resolve_record_dir(raw) if raw else default_record_dir(self.data_dir)
        if "max_width" in payload:
            try:
                w = int(payload["max_width"])
            except Exception:
                w = s["max_width"]
            s["max_width"] = min(MAX_WIDTHS, key=lambda x: abs(x - w))
        if "fps" in payload:
            try:
                s["fps"] = max(5, min(60, int(payload["fps"])))
            except Exception:
                pass
        if "quality" in payload:
            try:
                s["quality"] = round(max(0.3, min(0.95, float(payload["quality"]))), 2)
            except Exception:
                pass
        if "vcam_mode" in payload and str(payload["vcam_mode"]) in VCAM_MODES:
            s["vcam_mode"] = str(payload["vcam_mode"])
        if "beauty_preset" in payload:
            nb = beauty_mod.apply_preset(s["beauty"], str(payload["beauty_preset"]))
            if nb is not None:
                s["beauty"] = nb
        if isinstance(payload.get("beauty"), dict):
            s["beauty"] = beauty_mod.apply_patch(s["beauty"], payload["beauty"])
        if "beauty_on" in payload:
            s["beauty"] = beauty_mod.apply_patch(s["beauty"], {"on": bool(payload["beauty_on"])})
        return dict(s)

    def _resolve_record_dir(self, raw):
        """把设置里的录制目录解析为可写的绝对路径；空或无效时回退默认（下载文件夹）。"""
        raw = str(raw or "").strip().strip('"')
        if raw:
            p = os.path.abspath(os.path.expanduser(raw))
            try:
                os.makedirs(p, exist_ok=True)
                if os.path.isdir(p) and os.access(p, os.W_OK):
                    return p
            except Exception:
                pass
        return default_record_dir(self.data_dir)

    def _read_saved_settings(self):
        try:
            with open(self.settings_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return None
            # 旧版（v1.x）美颜参数风格与 2.0 差异大：丢弃旧 beauty，其余设置保留
            if beauty_mod.is_legacy(data.get("beauty")):
                data.pop("beauty", None)
            return data
        except Exception:
            return None

    def _save_settings(self, snapshot: dict):
        try:
            tmp = self.settings_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.settings_file)
        except Exception as e:
            log("保存设置失败：%s" % e)

    def update_settings(self, payload: dict):
        if isinstance(payload, dict) and "record_dir" in payload:
            raw = str(payload.get("record_dir") or "").strip().strip('"')
            payload = dict(payload)
            if raw:
                p = os.path.abspath(os.path.expanduser(raw))
                try:
                    os.makedirs(p, exist_ok=True)
                except Exception as e:
                    return {"ok": False, "error": "无法创建录制目录：%s" % e}
                if not os.path.isdir(p) or not os.access(p, os.W_OK):
                    return {"ok": False, "error": "录制目录不可写：%s" % p}
                payload["record_dir"] = p
            else:
                payload["record_dir"] = ""
        with self.cond:
            self._apply_settings(payload)
            snapshot = self._settings_snapshot()
            sess = self.phone
            self.cond.notify_all()
        self._save_settings(snapshot)
        if sess is not None and not sess.closed:
            sess.push_json({"type": "config", **snapshot})
        return {"ok": True, "settings": snapshot}

    # ---------------------------------------------------------------- 快照
    def _flip_jpeg(self, jpeg: bytes) -> bytes:
        try:
            from PIL import Image, ImageOps
            im = ImageOps.mirror(Image.open(io.BytesIO(jpeg)).convert("RGB"))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=92)
            return buf.getvalue()
        except Exception:
            return jpeg

    def latest_jpeg(self):
        """返回（按当前镜像设置处理过的）最新一帧；没有则 None。"""
        with self.cond:
            jpeg = self.jpeg
            mirror = bool(self.settings.get("mirror"))
        if jpeg is not None and mirror:
            jpeg = self._flip_jpeg(jpeg)
        return jpeg

    def snapshot(self):
        jpeg = self.latest_jpeg()
        if not jpeg:
            return {"ok": False, "error": "尚未收到手机画面"}
        os.makedirs(self.cap_dir, exist_ok=True)
        name = "snap_%s_%03d.jpg" % (time.strftime("%Y%m%d_%H%M%S"), int(time.time() * 1000) % 1000)
        path = os.path.join(self.cap_dir, name)
        with open(path, "wb") as f:
            f.write(jpeg)
        self.last_snapshot = path
        log("已保存快照 → %s" % path)
        return {"ok": True, "path": path}
