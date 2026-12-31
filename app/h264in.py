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
        self._wlock = threading.Lock()
        self._thread = None
        self.err_lines = deque(maxlen=12)
        self._err_logged = False
        self._dbg = bool(os.environ.get("PHONECAM_H264_DEBUG"))
        self._fed_chunks = 0
        self._fed_bytes = 0
        self._out_bytes = 0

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
        return True

    @property
    def alive(self):
        p = self._proc
        return bool(self._alive and p is not None and p.poll() is None)

    def feed(self, key, data):
        """写入一片 Annex-B 数据（手机端回调线程直接调用，需足够快，不做重活）。"""
        p = self._proc
        if p is None or p.poll() is not None or not data:
            return False
        if key:
            self.keyframes += 1
        try:
            with self._wlock:
                p.stdin.write(data)
                p.stdin.flush()
        except Exception as e:
            self.error = "写入解码器失败：%s" % e
            return False
        self.last_feed = time.time()
        self._fed_chunks += 1
        self._fed_bytes += len(data)
        if self._dbg and self._fed_chunks % 30 == 0:
            log("H.264 dbg: fed chunks=%d bytes=%d key=%d | out bytes=%d frames=%d errs=%d"
                % (self._fed_chunks, self._fed_bytes, self.keyframes, self._out_bytes, self.frames, len(self.err_lines)))
        return True

    def close(self):
        self._stop = True
        self._alive = False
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
