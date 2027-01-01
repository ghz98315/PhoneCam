"""录制器：把中枢里的画面帧通过管道喂给 ffmpeg，写成 MP4（H.264 / yuv420p / faststart）。

两种模式（start() 时按手机当前链路自动选择）：
- mode="h264"（2.7.0，推荐）：手机走 H.264 硬编时，把 PCV1 分片里的 Annex-B 原始流**原样**喂给
  `ffmpeg -f h264 -i pipe:0 -c:v copy`，只做封装（remux）不重新编码——零画质损失，CPU 近乎为 0。
  录制从手机发出的下一个关键帧起写（该帧自带 SPS/PPS），成片首帧完整可解。
- mode="mjpeg"（兼容）：手机走 JPEG 链路（或浏览器不支持 WebCodecs）时，沿用旧路径
  JPEG → libx264（ultrafast / crf 20）转码。

状态语义：
- active=True 表示“录制管线存在”（含停止时的收尾阶段），直到 ffmpeg 退出、文件落盘完成才变 False，
  因此外部（控制台/测试）看到 active=False 时即可安全读取文件；
- _writing 表示是否还在接收新帧（stop() 后立即为 False，写入线程随即停止写管道）。

声音：手机端在录制期间用 MediaRecorder 采麦克风（Opus/WebM 或 WAV 等容器分片），
以二进制帧 `PCA1` + 容器字节经同一条 WebSocket 发来；这里按序写入临时文件，停止录制后
用第二遍 ffmpeg（-c:v copy + AAC）无损合入 MP4。没有收到音频时保持静音视频，不影响录制。
（两种模式成片都是 H.264 视频轨，音频合成步骤完全复用。）
"""
import os
import shutil
import subprocess
import threading
import time

from .log import log

AUDIO_MAGIC = b"PCA1"      # 音频二进制帧前缀（与 web/phone.html 约定）
AUDIO_PCM_FLAG = 0x01      # 鸿蒙原生 PCM 分片标志字节（紧随 PCA1）


def _wav_header():
    """44 字节标准 PCM WAV 头（48000Hz / 16bit / 单声道），尺寸字段先占位、停止录制时回填。"""
    import struct
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 0xFFFFFFFF, b"WAVE",
        b"fmt ", 16, 1, 1, 48000, 96000, 2, 16,
        b"data", 0xFFFFFFFF,
    )


class Recorder:
    def __init__(self, hub, out_dir):
        self.hub = hub
        self.out_dir = out_dir
        self.active = False
        self.path = None
        self.last_path = None
        self.started_at = 0.0
        self.error = ""
        self._lock = threading.Lock()
        self._writing = False
        self._proc = None
        self._last_seq = 0
        self._audio_fp = None
        self._audio_path = None
        self._audio_base = None
        self._audio_wav = False    # 音频临时文件是否为 WAV（鸿蒙原生 PCM）
        self._audio_bytes = 0
        self.has_audio = None      # 最近一次录制成片是否含音轨（None=未录过）
        self.mode = "mjpeg"        # 当前/最近一次录制模式："h264"（直存不转码）或 "mjpeg"（转码）
        self._h264_wait_key = True  # 直存模式：等下一个关键帧再开始写（保证首帧可解）
        self._h264_chunks = 0       # 直存模式已写入的分片数（诊断用）
        self._thread = threading.Thread(target=self._run, name="recorder", daemon=True)

    def start_thread(self):
        if not self._thread.is_alive():
            self._thread.start()

    def _ffmpeg(self):
        """查找 ffmpeg：环境变量 PHONECAM_FFMPEG → exe 同目录 → 打包内置 → PATH。"""
        import sys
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

    @staticmethod
    def _spawn(ff, fps, use_h264, path):
        """按模式启动 ffmpeg：h264=原始 Annex-B 直存（-c:v copy），mjpeg=JPEG 转码。"""
        if use_h264:
            cmd = [
                ff, "-hide_banner", "-loglevel", "error", "-y",
                # 注意：必须用输入选项 -r（而不是 -framerate）强制帧率。手机硬编码 SPS 带 VUI timing
                # （30fps 码流被标成 60fps），ffmpeg 会优先信码流时序，-framerate 无效，成片变成 2 倍速；
                # 实测 -r 放在 -i 之前能覆盖码流时序：154 帧 → 5.13s@30fps 正确。
                "-r", str(fps), "-f", "h264", "-i", "pipe:0",
                "-an", "-c:v", "copy", "-movflags", "+faststart", path,
            ]
        else:
            cmd = [
                ff, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "image2pipe", "-vcodec", "mjpeg", "-framerate", str(fps), "-i", "-",
                "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
                "-pix_fmt", "yuv420p", "-movflags", "+faststart", path,
            ]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        return subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=flags,
        )

    def _switch_to_mjpeg(self):
        """H.264 中途停摆且尚未写入任何分片时，自动切到 JPEG 转码，避免空文件。

        调用方需持有 self._lock。旧 ffmpeg 未写出有效数据，直接重启到同一路径。
        """
        old = self._proc
        if old is not None:
            try:
                if old.stdin:
                    old.stdin.close()
            except Exception:
                pass
            try:
                old.wait(timeout=3)
            except Exception:
                try:
                    old.kill()
                except Exception:
                    pass
        ff = self._ffmpeg()
        # 优先用手机上报帧率；此时 measured_fps() 常因编码器刚停摆偏低，会把成片时长带短
        sess = getattr(self.hub, "phone", None)
        pf = float(getattr(sess, "phone_fps", 0) or 0)
        fps = max(5, min(60, int(round(pf if 5 <= pf <= 60 else self.hub.settings.get("fps", 30)))))
        try:
            self._proc = self._spawn(ff, fps, False, self.path)
        except Exception as e:
            self.error = "H.264 中断后切换 JPEG 转码失败：%s" % e
            self._writing = False
            return
        self.mode = "mjpeg"
        self._last_seq = self.hub.jpeg_seq
        log("手机 H.264 推流中断（未收到直存分片），录制自动切换为 JPEG 转码（%d fps）" % fps)

    def start(self):
        with self._lock:
            if self.active:
                return {"ok": False, "error": "已经在录制中"}
            ff = self._ffmpeg()
            if not ff:
                return {"ok": False, "error": "未找到 ffmpeg（请安装并加入 PATH），无法录制"}
            # 保存目录以当前设置为准（默认系统「下载」文件夹，可在控制台修改）
            out_dir = (self.hub.settings.get("record_dir") or self.out_dir)
            try:
                os.makedirs(out_dir, exist_ok=True)
            except Exception as e:
                return {"ok": False, "error": "无法创建录制目录 %s：%s" % (out_dir, e)}
            if not os.access(out_dir, os.W_OK):
                return {"ok": False, "error": "录制目录不可写：%s" % out_dir}
            self.out_dir = out_dir
            path = os.path.join(out_dir, "rec_" + time.strftime("%Y%m%d_%H%M%S") + ".mp4")
            # 手机走 H.264 硬编 → 直存原始流（-c:v copy，不转码）；否则沿用 JPEG → libx264 转码
            sess = getattr(self.hub, "phone", None)
            ing = getattr(self.hub, "h264_ingest", None)
            # 必须「解码器活着 + 手机当前 codec=h264 + 1 秒内有真实 H.264 分片到达」才走直存：
            # WebCodecs 编码器可能因前后台/负载重建或退回 JPEG，此时 ing.alive 仍为 True，
            # 若据此选直存，JPEG 帧无人接收会产出 0 字节空文件（browser_e2e 实测复现）。
            use_h264 = bool(ing is not None and ing.alive and sess is not None and not sess.closed
                            and sess.codec == "h264" and (time.time() - getattr(ing, "last_feed", 0)) <= 1.0)
            if use_h264:
                # 直存流没有时间戳，靠输入帧率打 PTS：优先用手机上报的实际帧率（手机按 config.fps 编码），
                # 其次配置帧率；不用 measured_fps()——它随解码启动会短时偏低（实测 13 vs 实际 30），把成片时长带偏
                pf = float(getattr(sess, "phone_fps", 0) or 0)
                target = int(self.hub.settings.get("fps", 30) or 30)
                # 与配置帧率相差 3fps 内视为同一档（手机上报常有 ±1 抖动），取配置值保持成片稳定；
                # 偏差更大（手机被限帧）才用实测值，避免强行按 30fps 打时间戳造成快放/慢放。
                if 5 <= pf <= 60 and abs(pf - target) > 3:
                    fps = int(round(pf))
                else:
                    fps = target
            else:
                fps = int(round(self.hub.measured_fps() or self.hub.settings.get("fps", 30)))
            fps = max(5, min(60, fps))
            try:
                proc = self._spawn(ff, fps, use_h264, path)
            except Exception as e:
                return {"ok": False, "error": "启动 ffmpeg 失败：%s" % e}
            # 音频临时文件：惰性创建——收到首个音频分片时按格式落盘
            # （浏览器 WebM/Opus → .audio.webm；鸿蒙原生 PCM → .audio.wav，见 feed_audio）
            self._audio_base = (path[:-4] if path.lower().endswith(".mp4") else path) + ".audio"
            audio_fp = None
            audio_path = None
            with self.hub.cond:
                self._last_seq = self.hub.jpeg_seq
            self._audio_fp = audio_fp
            self._audio_path = audio_path
            self._audio_wav = False
            self._audio_bytes = 0
            self.has_audio = None
            self._proc = proc
            self.path = path
            self.started_at = time.time()
            self.active = True
            self._writing = True
            self.error = ""
            self.mode = "h264" if use_h264 else "mjpeg"
            self._h264_wait_key = True
            self._h264_chunks = 0
            if use_h264:
                log("开始录制 → %s（%d fps，H.264 直存不转码，等待手机关键帧与麦克风）" % (path, fps))
            else:
                log("开始录制 → %s（%d fps，等待手机麦克风）" % (path, fps))
            return {"ok": True, "path": path, "fps": fps, "mode": self.mode}

    def feed_h264(self, key: bool, data: bytes):
        """H.264 直存模式：把手机上传的 Annex-B 原始分片原样写进 ffmpeg（-c:v copy，不转码）。

        只在录制以 mode="h264" 开始时生效；从下一个关键帧起写（该帧自带 SPS/PPS），
        关键帧前的残帧直接丢弃，保证成片首帧完整可解。
        """
        if not data:
            return
        with self._lock:
            if self.mode != "h264" or not self.active or not self._writing:
                return
            if self._h264_wait_key:
                if not key:
                    return
                self._h264_wait_key = False
            proc = self._proc
            if proc is None or proc.stdin is None:
                return
            try:
                proc.stdin.write(data)
                self._h264_chunks += 1
            except Exception as e:
                self.error = "写入 H.264 录制流失败：%s" % e
                self._writing = False

    def _open_audio(self, ext: str):
        """惰性创建音频临时文件（首次收到音频分片时调用）。"""
        try:
            path = self._audio_base + ext
            self._audio_fp = open(path, "wb")
            self._audio_path = path
        except Exception as e:
            self._audio_fp = None
            self._audio_path = None
            log("无法创建音频临时文件：%s（本次录制无声音）" % e)

    def feed_audio(self, payload: bytes):
        """接收手机端音频分片。

        - 浏览器：`PCA1` + WebM/Opus 分片，按序写入 .audio.webm（ffmpeg 按内容识别）
        - 鸿蒙原生：`PCA1` + 0x01 + 裸 PCM（48000Hz/16bit/单声道），首次到达时写
          WAV 头并落盘 .audio.wav，停止录制时回填 RIFF 尺寸（0x01 与 WebM 的
          EBML 首字节 0x1A 永不冲突）
        """
        if len(payload) <= len(AUDIO_MAGIC) or len(payload) > 262144 or not payload.startswith(AUDIO_MAGIC):
            return
        data = payload[len(AUDIO_MAGIC):]
        with self._lock:
            if not self._writing or not self.active:
                return
            try:
                if data[:1] == b"\x01" and len(data) >= 1:
                    pcm = data[1:]
                    if self._audio_fp is None:
                        self._open_audio(".wav")
                        if self._audio_fp is None:
                            return
                        self._audio_fp.write(_wav_header())
                        self._audio_wav = True
                    self._audio_fp.write(pcm)
                    self._audio_bytes += len(pcm)
                else:
                    if self._audio_fp is None:
                        self._open_audio(".webm")
                        if self._audio_fp is None:
                            return
                    self._audio_fp.write(data)
                    self._audio_bytes += len(data)
            except Exception as e:
                self.error = "写入音频失败：%s" % e

    def stop(self):
        with self._lock:
            if not self.active:
                return {"ok": False, "error": "当前没有在录制"}
            self._writing = False
            proc, self._proc = self._proc, None
        if proc is None:
            with self._lock:
                self.active = False
            return {"ok": True, "path": self.last_path}
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=15)
        except Exception:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        path = self.path
        with self._lock:
            audio_fp, self._audio_fp = self._audio_fp, None
            audio_path = self._audio_path
            audio_bytes = self._audio_bytes
        if audio_fp is not None:
            try:
                audio_fp.close()
            except Exception:
                pass
        # WAV（鸿蒙原生 PCM）：回填 RIFF/data 尺寸字段，否则 ffmpeg 读到的是坏头
        if audio_path and self._audio_wav and os.path.exists(audio_path) and os.path.getsize(audio_path) >= 44:
            import struct
            total = os.path.getsize(audio_path)
            try:
                with open(audio_path, "r+b") as f:
                    f.seek(4)
                    f.write(struct.pack("<I", total - 8))
                    f.seek(40)
                    f.write(struct.pack("<I", total - 44))
            except Exception as e:
                log("回填 WAV 尺寸失败：%s" % e)
        # 有音频则做第二遍合成（视频流原样复制，音频转 AAC；失败则保留静音视频）
        audio_ok = False
        warning = ""
        if audio_bytes > 0 and audio_path and os.path.exists(audio_path) and os.path.getsize(audio_path) > 0:
            ff = self._ffmpeg()
            tmp = (path[:-4] if path.lower().endswith(".mp4") else path) + ".mux.mp4"
            if not ff:
                warning = "未找到 ffmpeg，无法合成声音（视频已保存，无声）"
            else:
                cmd = [
                    ff, "-hide_banner", "-loglevel", "error", "-y",
                    "-i", path, "-i", audio_path,
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-c:v", "copy", "-c:a", "aac", "-b:a", "128k", "-ac", "2",
                    "-shortest", "-movflags", "+faststart", tmp,
                ]
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
                try:
                    pr = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180)
                    if pr.returncode == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 0:
                        os.replace(tmp, path)
                        audio_ok = True
                    else:
                        msg = (pr.stderr or b"").decode("utf-8", "replace").strip().splitlines()
                        warning = "音频合成失败（已保留静音视频）：%s" % (msg[-1][:140] if msg else "ffmpeg 返回 %s" % pr.returncode)
                except Exception as e:
                    warning = "音频合成失败（已保留静音视频）：%s" % e
                finally:
                    try:
                        if os.path.exists(tmp):
                            os.remove(tmp)
                    except Exception:
                        pass
        elif audio_bytes > 0:
            warning = "收到音频数据但临时文件缺失，未能合成声音"
        if audio_path:
            try:
                if os.path.exists(audio_path):
                    os.remove(audio_path)
            except Exception:
                pass
        size = os.path.getsize(path) if path and os.path.exists(path) else 0
        elapsed = round(time.time() - self.started_at, 1) if self.started_at else 0
        log("录制结束 → %s（%.1f KB，%ss，%s，%s）" % (path, size / 1024.0, elapsed,
                                              "含手机声音" if audio_ok else "无声音",
                                              "H.264 直存" if self.mode == "h264" else "JPEG 转码"))
        res = {"ok": True, "path": path, "size": size, "elapsed": elapsed, "audio": audio_ok, "mode": self.mode}
        if warning:
            res["warning"] = warning
            log(warning)
        if size == 0:
            res["ok"] = False
            res["error"] = ("录制期间没有收到 H.264 画面帧（手机未在推流），文件为空" if self.mode == "h264"
                            else "录制期间没有收到画面帧，文件为空")
        with self._lock:
            self.last_path = path
            self.active = False
            self._audio_path = None
            self._audio_bytes = 0
            self.has_audio = audio_ok
        return res

    def _run(self):
        hub = self.hub
        while True:
            with hub.cond:
                while (not self._writing) or hub.jpeg_seq == self._last_seq:
                    hub.cond.wait(0.5)
                self._last_seq = hub.jpeg_seq
                jpeg = hub.jpeg
            with self._lock:
                if self.mode == "h264":
                    # H.264 直存由 feed_h264() 直接写管道；本线程借 JPEG 帧到达做兜底巡检：
                    # 若 2s 内一个分片都没写入而 JPEG 持续在来，说明手机已退回 JPEG 或编码器停摆，
                    # 自动切 JPEG 转码，避免 0 字节空文件。
                    if (self._writing and self._h264_chunks == 0 and self.started_at
                            and (time.time() - self.started_at) > 2.0):
                        self._switch_to_mjpeg()
                    continue
                proc = self._proc
                if not self._writing or proc is None or proc.stdin is None:
                    continue
                try:
                    proc.stdin.write(jpeg)
                except Exception as e:
                    self.error = "写入编码器失败：%s" % e
                    self._writing = False

    def status(self):
        with self._lock:
            active = self.active
            return {
                "active": active,
                "mode": self.mode,
                "path": self.path if active else (self.last_path or self.path),
                "started_at": self.started_at if active else 0,
                "elapsed_s": round(time.time() - self.started_at, 1) if active and self.started_at else 0,
                "error": self.error,
                "audio": (self._audio_bytes > 0) if active else self.has_audio,
                "audio_bytes": self._audio_bytes if active else 0,
            }
