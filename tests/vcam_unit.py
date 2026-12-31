"""虚拟摄像头线程单测（不依赖 OBS 驱动，用假摄像头替身）。

验证 2.7.0 的「直通在线时不回落 JPEG」逻辑，三段：
1) 只有 JPEG：走 JPEG 路径（jpeg_frames 增长）；
2) 直通帧在线 + JPEG 帧率更高：只推直通帧，jpeg_frames 不再增长；
3) 直通帧停发超过 1 秒：自动回落 JPEG 路径（jpeg_frames 继续增长）。

运行：python tests/vcam_unit.py
"""
import io
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.vcam import MODES, VirtualCamManager  # noqa: E402

W, H = MODES["landscape"]


def make_jpeg(w=W, h=H):
    from PIL import Image

    im = Image.new("RGB", (w, h), (30, 120, 200))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=80)
    return buf.getvalue()


class FakeCam:
    def __init__(self, w, h):
        self.w, self.h = w, h
        self.sent = 0

    def send(self, arr):
        shape = tuple(arr.shape)
        assert shape == (self.h, self.w, 3), shape
        self.sent += 1

    def close(self):
        pass


class StubHub:
    def __init__(self):
        self.settings = {"vcam_mode": "landscape", "mirror": False}
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.jpeg = b""
        self.jpeg_seq = 0
        self.raw = None
        self.raw_seq = 0
        self.raw_w = 0
        self.raw_h = 0
        self.raw_ts = 0.0


def push_jpeg(hub, jpeg):
    with hub.cond:
        hub.jpeg = jpeg
        hub.jpeg_seq += 1
        hub.cond.notify_all()


def push_raw(hub, raw):
    with hub.cond:
        hub.raw = raw
        hub.raw_w, hub.raw_h = W, H
        hub.raw_ts = time.time()
        hub.raw_seq += 1
        hub.cond.notify_all()


def wait_for(fn, timeout=2.0, desc=""):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if fn():
            return True
        time.sleep(0.02)
    raise AssertionError("等待超时：%s" % desc)


def main():
    hub = StubHub()
    v = VirtualCamManager(hub)
    v.available = True
    v.probed = True
    v.backend = "fake"
    v.enabled = True
    v.auto_enable = False

    def fake_open(size, mode):
        v._cam = FakeCam(*size)
        v._size = tuple(size)
        v._mode = mode
        v.device = "fake-cam"
        v.error = ""

    # 预热：_push 内部延迟导入 numpy/PIL，首次导入约 0.4s，提前付出避免计时抖动
    import numpy  # noqa: F401
    from PIL import Image, ImageOps  # noqa: F401

    v._open = fake_open
    v.start_thread()
    try:
        wait_for(lambda: v._cam is not None, 2.0, "虚拟摄像头打开")
        jpeg = make_jpeg()

        # 阶段 1：只有 JPEG（按 30fps 节奏推 10 帧）
        for _ in range(10):
            push_jpeg(hub, jpeg)
            time.sleep(0.033)
        wait_for(lambda: v.jpeg_frames >= 6, 2.0, "阶段1 JPEG 推送")
        time.sleep(0.15)   # 等线程处理完残留帧，避免带入阶段 2
        j1 = v.jpeg_frames
        print("阶段1 只有 JPEG：raw_frames=%d jpeg_frames=%d" % (v.raw_frames, j1))
        assert v.raw_frames == 0 and j1 >= 6, (v.raw_frames, j1)

        # 阶段 2：直通帧在线（约 15fps），同时 JPEG 以 30fps 继续来（模拟解码管线转出的 JPEG 更快）
        raw = bytes(W * H * 3)
        r0 = v.raw_frames
        j0 = v.jpeg_frames
        t_end = time.time() + 1.0
        i = 0
        while time.time() < t_end:
            if i % 2 == 0:
                push_raw(hub, raw)     # 先推 raw 再推 jpeg：JPEG 到达时 raw 必为新鲜
            push_jpeg(hub, jpeg)
            i += 1
            time.sleep(0.033)
        time.sleep(0.25)
        r1, j1b = v.raw_frames, v.jpeg_frames
        print("阶段2 直通在线 + JPEG 更快：raw_frames %d→%d，jpeg_frames %d→%d"
              % (r0, r1, j0, j1b))
        assert r1 - r0 >= 8, r1 - r0
        assert j1b == j0, "直通在线时不应再推 JPEG（多推了 %d 帧）" % (j1b - j0)

        # 阶段 3：直通帧停发，超过 1 秒新鲜度窗口后应回落 JPEG
        time.sleep(1.2)
        j2 = v.jpeg_frames
        for _ in range(10):
            push_jpeg(hub, jpeg)
            time.sleep(0.033)
        wait_for(lambda: v.jpeg_frames >= j2 + 4, 2.0, "阶段3 回落 JPEG")
        j3 = v.jpeg_frames
        print("阶段3 直通停发后回落：jpeg_frames %d→%d（raw_frames=%d）"
              % (j2, j3, v.raw_frames))
        assert j3 > j2 and v.raw_frames == r1, (j3, j2, v.raw_frames)

        # 阶段 4：直通帧恢复后再次切回直通
        r2 = v.raw_frames
        for _ in range(10):
            push_raw(hub, raw)
            push_jpeg(hub, jpeg)
            time.sleep(0.033)
        wait_for(lambda: v.raw_frames >= r2 + 4, 2.0, "阶段4 直通恢复")
        r3 = v.raw_frames
        print("阶段4 直通恢复：raw_frames %d→%d" % (r2, r3))
        assert r3 > r2

        st = v.status()
        for k in ("raw_frames", "jpeg_frames", "frames_sent"):
            assert k in st, k
        assert st["frames_sent"] == st["raw_frames"] + st["jpeg_frames"], st
        print("vcam_unit 全部通过：frames_sent=%d（raw=%d, jpeg=%d）"
              % (st["frames_sent"], st["raw_frames"], st["jpeg_frames"]))
    finally:
        v.shutdown()


if __name__ == "__main__":
    main()
