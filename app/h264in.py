"""手机端 H.264 硬编推流接入（PC 侧）：把 Annex-B 分片喂给 ffmpeg 解码，得到 JPEG 帧后交回 Hub.publish。

背景（为什么需要它）：
    旧链路是手机每帧「WebGL 美颜 → canvas.toBlob('image/jpeg', 0.86) → WS 发整帧 JPEG」。
    720×1280 下每帧约 100~120 KB，手机编码一帧要 60~80 ms，实测只跑到 11~12 fps、码率 11 Mbps。
    改用 WebCodecs 硬件 H.264 编码后，每帧仅几 KB~十几 KB，编码由手机硬件完成，720p30 码率 2~4 Mbps 即可，
    帧率、延迟、CPU 占用同时改善；参数依然由手机端先做完（美颜、旋转、镜像都在手机上生效后才编码）。

协议（手机 → PC，WebSocket 二进制帧）：
    b"PCV1" + 1 字节标志（bit0=1 表示关键帧，其后紧跟 SPS/PPS 参数集）+ H.264 Annex-B 字节流分片
    与旧的 `PCA1`（音频分片）/ 裸 JPEG（首字节 0xFF 0xD8）互不冲突。

PC 侧实现选择：
    不自己写解码器、也不引入新依赖：ffmpeg 解码 H.264 并直接编码成 MJPEG 输出到 image2pipe，
    本模块从管道里切出完整 JPEG 帧交给 Hub.publish —— 于是虚拟摄像头、录制、MJPEG 预览、快照、镜像翻转
    这些下游全部零改动。ffmpeg 查找顺序与 Recorder 一致（PHONECAM_FFMPEG → exe 同目录 → 内置 → PATH）。
"""
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import deque

from .log import log

H264_MAGIC = b"PCV1"
# ffmpeg 写入队列上限（帧数）：约 0.4s@30fps。满则清空积压并等下一个关键帧，
# 保证「下游跟不上时丢旧帧」，而不是让旧帧在队列/管道里排队拉高画面延迟。
H264_WQ_MAX = 12


def ffmpeg_path():
    """查找 ffmpeg：环境变量 PHONECAM_FFMPEG → exe 同目录 → 打包内置 → PATH。"""
    cands = [os.environ.get("PHONECAM_FFMPEG")]
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        cands.append(os.path.join(exe_dir, "ffmpeg.exe" if os.name == "nt" else "ffmpeg"))
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        cands.append(os.path.join(meipass, "ffmpeg.exe" if os.name == "nt" else "ffmpeg"))
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return shutil.which("ffmpeg")


def available():
    return bool(ffmpeg_path())


class RawFeed:
    """直通解码器（第二条 ffmpeg 管线）：H.264 → 目标尺寸 RGB24 原始帧，供虚拟摄像头直接发送。

    动机：vcam 原来拿到每帧 JPEG 要做 PIL 解码（720×1280 实测 ~14.5ms）+ 放大到输出尺寸
    （720×1280→1080×1920 bilinear 实测 ~28.8ms），30fps 时仅这两步就吃掉大半个 CPU 核。
    改由 ffmpeg swscale 一次性完成缩放/补边/镜像（实测 720×1280→1080×1920 约 9ms/帧，含解码），
    Python 端只做 np.frombuffer 零拷贝视图 → 直接写虚拟摄像头，省掉 JPEG 编解码往返与 PIL 缩放。
    """

    def __init__(self, hub, session, size, mirror):
        self.hub = hub
        self.session = session
        self.w, self.h = int(size[0]), int(size[1])
        self.mirror = bool(mirror)
        self.frames = 0
        self.error = ""
        self._proc = None
        self._alive = False
        self._stop = False
        self._thread = None
        self._frame_bytes = self.w * self.h * 3
        # 异步写队列：feed() 只入队（绝不阻塞 Hub 读线程），由写线程喂 ffmpeg。
        # 管道阻塞（ffmpeg/虚拟摄像头跟不上）时队列满 → 清空积压并只等下一个关键帧，
        # 以避免「旧帧在队列/管道里排队」造成画面延迟不断累积。
        self._wq = deque()
        self._wcond = threading.Condition()
        self._wthread = None
        self._need_key = False
        self._written = 0
        self._qdrop = 0

    def start(self):
        ff = ffmpeg_path()
        if not ff:
            self.error = "未找到 ffmpeg"
            return False
        vf = ("hflip," if self.mirror else "") + (
            "scale=%d:%d:force_original_aspect_ratio=decrease:flags=bilinear,"
            "pad=%d:%d:(ow-iw)/2:(oh-ih)/2:black" % (self.w, self.h, self.w, self.h)
        )
        cmd = [
            ff, "-hide_banner", "-loglevel", "error",
            "-flags", "low_delay", "-probesize", "32", "-analyzeduration", "0",
            "-f", "h264", "-i", "pipe:0", "-an", "-vf", vf,
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-threads", "2", "pipe:1",
        ]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            self._proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=flags, bufsize=0,
            )
        except Exception as e:
            self.error = "启动直通解码器失败：%s" % e
            return False
        self._alive = True
        self._thread = threading.Thread(target=self._read_loop, name="h264raw", daemon=True)
        self._thread.start()
        self._wthread = threading.Thread(target=self._write_loop, name="h264raw-w", daemon=True)
        self._wthread.start()
        return True

    @property
    def alive(self):
        p = self._proc
        return bool(self._alive and p is not None and p.poll() is None)

    def feed(self, data, key=False):
        """非阻塞入队。key=该分片是否为关键帧（含 SPS/PPS）。"""
        p = self._proc
        if p is None or p.poll() is not None or not data:
            return False
        with self._wcond:
            if self._stop:
                return False
            if self._need_key:
                if not key:
                    return True          # 丢弃：等关键帧重新对齐
                self._need_key = False
            if len(self._wq) >= H264_WQ_MAX:
                # 下游跟不上：清空积压，等下一个关键帧（旧帧丢弃，延迟优先）
                self._wq.clear()
                self._qdrop += 1
                self._need_key = True
                if not key:
                    return True
                self._need_key = False
            self._wq.append(data)
            self._wcond.notify()
        return True

    def _write_loop(self):
        p = self._proc
        if p is None or p.stdin is None:
            return
        while not self._stop:
            with self._wcond:
                while not self._stop and not self._wq:
                    self._wcond.wait(0.2)
                if self._stop:
                    return
                data = self._wq.popleft()
            try:
                p.stdin.write(data)
                p.stdin.flush()
                self._written += 1
            except Exception as e:
                if not self._stop:
                    self.error = "写入直通解码器失败：%s" % e
                self._alive = False
                return

    def close(self):
        self._stop = True
        self._alive = False
        with self._wcond:
            self._wq.clear()
            self._wcond.notify_all()
        p = self._proc
        if p is None:
            return
        try:
            if p.stdin:
                p.stdin.close()
        except Exception:
            pass
        try:
            p.wait(timeout=1.0)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        self._proc = None

    def _read_loop(self):
        p = self._proc
        if p is None:
            return
        need = self._frame_bytes
        # 预分配整帧缓冲 + readinto：Windows 管道 read() 每次只返回已到达的零碎字节（实测 60 帧上万次），
        # 逐次 extend 大 bytearray 会反复扩容拷贝，单帧 CPU 从 ~1ms 涨到 20ms+
        buf = bytearray(need)
        mv = memoryview(buf)
        got = 0
        out = p.stdout
        try:
            while not self._stop:
                n = out.readinto(mv[got:])
                if not n:
                    break
                got += n
                if got >= need:
                    self.frames += 1
                    try:
                        self.hub.publish_raw(bytes(buf), self.w, self.h, self.session)
                    except Exception:
                        pass
                    got = 0
        except Exception as e:
            self.error = "读取直通帧失败：%s" % e
        finally:
            self._alive = False


class H264Ingest:
    """一条手机会话对应的 H.264 → JPEG 解码管线（ffmpeg 子进程 + 读帧线程）。"""

    def __init__(self, hub, session):
        self.hub = hub
        self.session = session
        self.frames = 0
        self.keyframes = 0
        self.error = ""
        self.started_at = time.time()
        self.last_feed = 0.0
        self._proc = None
        self._alive = False
        self._stop = False
        self._thread = None
        self._wq = deque()
        self._wcond = threading.Condition()
        self._wthread = None
        self._need_key = False
        self._qdrop = 0
        self.err_lines = deque(maxlen=12)
        self._err_logged = False
        self._dbg = bool(os.environ.get("PHONECAM_H264_DEBUG"))
        self._fed_chunks = 0
        self._fed_bytes = 0
        self._out_bytes = 0
        # 调试：PHONECAM_H264_DUMP=<目录> 时把收到的前 40 个分片原样落盘，便于分析手机端码流格式
        self._dump_dir = os.environ.get("PHONECAM_H264_DUMP") or None
        self._dump_n = 0
        # 虚拟摄像头直通管线（可选）：None 表示不需要；(w,h,mirror) 为当前目标规格
        self._raw = None
        self._raw_key = None
        self._last_key = None      # 最近一个关键帧分片（含 SPS/PPS）：新建直通解码器时先喂它，马上能出帧
        self._synced = False       # 是否已收到首个关键帧（此前的中途残帧不喂解码器，否则 ffmpeg 会永久卡住）

    # ------------------------------------------------------------ 生命周期
    def start(self):
        ff = ffmpeg_path()
        if not ff:
            self.error = "未找到 ffmpeg（无法解码手机 H.264 画面，请安装 ffmpeg 或改用 JPEG 推流）"
            return False
        # 注意：不要加 -fflags nobuffer。Chrome/HarmonyOS 的 WebCodecs 输出是多 slice 帧，
        # 实测 nobuffer 会让 ffmpeg 的 h264 解复用在首帧后停摆（120 帧只出 2 帧）；
        # -flags low_delay + -probesize 32 -analyzeduration 0 已足够低延迟（首帧即出）。
        cmd = [
            ff, "-hide_banner", "-loglevel", "error",
            "-flags", "low_delay", "-probesize", "32", "-analyzeduration", "0",
            "-f", "h264", "-i", "pipe:0",
            "-an", "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "4", "-threads", "2",
            "pipe:1",
        ]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            self._proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=flags, bufsize=0,
            )
        except Exception as e:
            self.error = "启动 H.264 解码器失败：%s" % e
            return False
        self._alive = True
        threading.Thread(target=self._err_loop, name="h264in-err", daemon=True).start()
        self._thread = threading.Thread(target=self._read_loop, name="h264in", daemon=True)
        self._thread.start()
        self._wthread = threading.Thread(target=self._write_loop, name="h264in-w", daemon=True)
        self._wthread.start()
        return True

    @property
    def alive(self):
        p = self._proc
        return bool(self._alive and p is not None and p.poll() is None)

    def feed(self, key, data):
        """写入一片 Annex-B 数据（手机端回调线程直接调用，需足够快，不做重活）。

        同步门控：手机中途重连（WS 断开重连）时首个分片往往是 P 帧残帧，这种流直接喂给
        `ffmpeg -f h264 -probesize 32` 会让解复用器卡在「non-existing PPS」状态、后续关键帧也解不出来
        （实测 40 帧只出 2 帧，永久停摆）。所以未同步前的非关键帧一律丢弃，等到带 SPS/PPS 的关键帧才开始写。
        """
        p = self._proc
        if p is None or p.poll() is not None or not data:
            return False
        if not self._synced:
            if not key:
                return True            # 丢弃中途残帧（返回 True：分片已正常收到，不算管线故障）
            self._synced = True
        if key:
            self.keyframes += 1
        self.last_feed = time.time()
        # 非阻塞入队：真正的管道写入在独立写线程（_write_loop）。Hub 的 WebSocket 读线程
        # 绝不能阻塞在 ffmpeg 管道上——否则 ping/pong 无法处理（rtt 飙升到数秒），
        # 且 TCP 反压让手机端发送队列无限积压（画面延迟越拖越大）。
        with self._wcond:
            if self._stop:
                return False
            if self._need_key:
                if not key:
                    return True        # 丢帧期：等下一个关键帧重新对齐
                self._need_key = False
            if len(self._wq) >= H264_WQ_MAX:
                self._wq.clear()
                self._qdrop += 1
                self._need_key = True
                if not key:
                    return True
                self._need_key = False
            self._wq.append(data)
            self._wcond.notify()
        self._fed_chunks += 1
        self._fed_bytes += len(data)
        if self._dump_dir and self._dump_n < 200:
            try:
                os.makedirs(self._dump_dir, exist_ok=True)
                nm = os.path.join(self._dump_dir, "%03d_%s.bin" % (self._dump_n, "K" if key else "P"))
                with open(nm, "wb") as f:
                    f.write(data)
                self._dump_n += 1
            except Exception:
                pass
        if key:
            self._last_key = data
        rf = self._raw
        if rf is not None:
            rf.feed(data, key)
        if self._dbg and self._fed_chunks % 30 == 0:
            log("H.264 dbg: fed chunks=%d bytes=%d key=%d qdrop=%d | out bytes=%d frames=%d errs=%d last=%s"
                % (self._fed_chunks, self._fed_bytes, self.keyframes, self._qdrop, self._out_bytes, self.frames,
                   len(self.err_lines), (self.err_lines[-1][:120] if self.err_lines else "")))
        return True

    def _write_loop(self):
        """独立写线程：把队列里的分片写入解码 ffmpeg 的 stdin（允许阻塞，不拖累读线程）。"""
        p = self._proc
        if p is None or p.stdin is None:
            return
        while not self._stop:
            with self._wcond:
                while not self._stop and not self._wq:
                    self._wcond.wait(0.2)
                if self._stop:
                    return
                data = self._wq.popleft()
            try:
                p.stdin.write(data)
                p.stdin.flush()
            except Exception as e:
                if not self._stop:
                    self.error = "写入解码器失败：%s" % e
                self._alive = False
                return

    def close(self):
        old, self._raw = self._raw, None
        self._raw_key = None
        if old is not None:
            old.close()
        self._stop = True
        self._alive = False
        with self._wcond:
            self._wq.clear()
            self._wcond.notify_all()
        p = self._proc
        if p is None:
            return
        try:
            if p.stdin:
                p.stdin.close()
        except Exception:
            pass
        try:
            p.wait(timeout=1.0)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        self._proc = None

    # ------------------------------------------------------------ 虚拟摄像头直通
    def raw_target(self):
        return self._raw_key

    def set_raw_target(self, tgt):
        """设置直通目标 (w, h, mirror) 或 None（关闭）。规格变化时重启直通解码器，并用最近关键帧预热。"""
        if tgt == self._raw_key:
            return
        old, self._raw = self._raw, None
        self._raw_key = tgt
        if old is not None:
            old.close()
        if tgt is None:
            return
        rf = RawFeed(self.hub, self.session, (tgt[0], tgt[1]), tgt[2])
        if rf.start():
            self._raw = rf
            if self._last_key:
                rf.feed(self._last_key, True)
        else:
            self._raw_key = None
            log("H.264 直通解码器启动失败：%s（虚拟摄像头回退 JPEG 路径）" % rf.error)

    def raw_stats(self):
        rf = self._raw
        return {
            "target": list(self._raw_key) if self._raw_key else None,
            "frames": rf.frames if rf is not None else 0,
            "error": rf.error if rf is not None else "",
        }

    # ------------------------------------------------------------ 错误输出（必须持续排空，否则 ffmpeg 写满 stderr 管道会卡死）
    def _err_loop(self):
        p = self._proc
        if p is None or p.stderr is None:
            return
        try:
            for raw in iter(p.stderr.readline, b""):
                line = raw.decode("utf-8", "ignore").strip()
                if not line:
                    continue
                self.err_lines.append(line)
                # 「error while decoding MB」是单 slice 截断/丢片的一次性解码告警（如推流中途断开），不代表管线失效，
                # 不往控制台日志刷；其余（解码器缺失、参数集错误等）只提示第一条。
                if not self._err_logged and "error while decoding MB" not in line:
                    self._err_logged = True
                    log("H.264 解码器提示：%s" % line[:160])
        except Exception:
            pass

    # ------------------------------------------------------------ 读帧
    def _read_loop(self):
        p = self._proc
        if p is None:
            return
        buf = bytearray()
        out = p.stdout
        try:
            while not self._stop:
                chunk = out.read(65536)
                if not chunk:
                    if self._dbg:
                        log("H.264 dbg: stdout EOF after %d bytes" % self._out_bytes)
                    break
                self._out_bytes += len(chunk)
                if self._dbg and self._out_bytes == len(chunk):
                    log("H.264 dbg: first stdout chunk %d bytes head=%s" % (len(chunk), chunk[:16].hex()))
                buf.extend(chunk)
                while True:
                    i = buf.find(b"\xff\xd8")          # JPEG SOI
                    if i < 0:
                        if len(buf) > 2:
                            del buf[:-1]              # 只保留可能是半个标记的尾巴
                        break
                    j = buf.find(b"\xff\xd9", i + 2)   # JPEG EOI（熵编码段内 0xFF 必被字节填充，不会误判）
                    if j < 0:
                        if i > 0:
                            del buf[:i]               # 丢掉帧前垃圾，等这一帧收全
                        break
                    jpeg = bytes(buf[i:j + 2])
                    del buf[:j + 2]
                    self.frames += 1
                    self.session.codec = "h264"
                    try:
                        self.hub.publish(jpeg, self.session, source="h264")
                    except Exception:
                        pass
        except Exception as e:
            self.error = "读取解码输出失败：%s" % e
        finally:
            self._alive = False
            if self.err_lines and not self._stop:
                self.error = self.err_lines[-1][:180]
