"""录制器：把中枢里的 JPEG 帧通过管道喂给 ffmpeg，编码为 MP4（H.264 / yuv420p / faststart）。

状态语义：
- active=True 表示“录制管线存在”（含停止时的收尾阶段），直到 ffmpeg 退出、文件落盘完成才变 False，
  因此外部（控制台/测试）看到 active=False 时即可安全读取文件；
- _writing 表示是否还在接收新帧（stop() 后立即为 False，写入线程随即停止写管道）。

声音：手机端在录制期间用 MediaRecorder 采麦克风（Opus/WebM 或 WAV 等容器分片），
以二进制帧 `PCA1` + 容器字节经同一条 WebSocket 发来；这里按序写入临时文件，停止录制后
用第二遍 ffmpeg（-c:v copy + AAC）无损合入 MP4。没有收到音频时保持静音视频，不影响录制。
"""
import os
import shutil
import subprocess
import threading
import time

from .log import log

AUDIO_MAGIC = b"PCA1"      # 音频二进制帧前缀（与 web/phone.html 约定）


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
        self._audio_bytes = 0
        self.has_audio = None      # 最近一次录制成片是否含音轨（None=未录过）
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
            fps = int(round(self.hub.measured_fps() or self.hub.settings.get("fps", 30)))
            fps = max(5, min(60, fps))
            cmd = [
                ff, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "image2pipe", "-vcodec", "mjpeg", "-framerate", str(fps), "-i", "-",
                "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
                "-pix_fmt", "yuv420p", "-movflags", "+faststart", path,
            ]
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            try:
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, creationflags=flags,
                )
            except Exception as e:
                return {"ok": False, "error": "启动 ffmpeg 失败：%s" % e}
            # 音频临时文件：录制期间按到达顺序追加手机端发来的音频容器分片
            audio_path = (path[:-4] if path.lower().endswith(".mp4") else path) + ".audio.webm"
            audio_fp = None
            try:
                audio_fp = open(audio_path, "wb")
            except Exception as e:
                audio_path = None
                log("无法创建音频临时文件：%s（本次录制无声音）" % e)
            with self.hub.cond:
                self._last_seq = self.hub.jpeg_seq
            self._audio_fp = audio_fp
            self._audio_path = audio_path
            self._audio_bytes = 0
            self.has_audio = None
            self._proc = proc
            self.path = path
            self.started_at = time.time()
            self.active = True
            self._writing = True
            self.error = ""
            log("开始录制 → %s（%d fps，等待手机麦克风）" % (path, fps))
            return {"ok": True, "path": path, "fps": fps}

    def feed_audio(self, payload: bytes):
        """接收手机端音频分片：`PCA1` + 容器字节（WebM/Opus、WAV 等，由 ffmpeg 按内容识别）。"""
        if len(payload) <= len(AUDIO_MAGIC) or len(payload) > 262144 or not payload.startswith(AUDIO_MAGIC):
            return
        data = payload[len(AUDIO_MAGIC):]
        with self._lock:
            if not self._writing or not self.active or self._audio_fp is None:
                return
            try:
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
        log("录制结束 → %s（%.1f KB，%ss，%s）" % (path, size / 1024.0, elapsed,
                                             "含手机声音" if audio_ok else "无声音"))
        res = {"ok": True, "path": path, "size": size, "elapsed": elapsed, "audio": audio_ok}
        if warning:
            res["warning"] = warning
            log(warning)
        if size == 0:
            res["ok"] = False
            res["error"] = "录制期间没有收到画面帧，文件为空"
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
                "path": self.path if active else (self.last_path or self.path),
                "started_at": self.started_at if active else 0,
                "elapsed_s": round(time.time() - self.started_at, 1) if active and self.started_at else 0,
                "error": self.error,
                "audio": (self._audio_bytes > 0) if active else self.has_audio,
                "audio_bytes": self._audio_bytes if active else 0,
            }
