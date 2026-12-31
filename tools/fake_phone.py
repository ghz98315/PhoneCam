#!/usr/bin/env python3
"""模拟手机推流客户端 —— 没有手机时用于演示 / 自动化测试。

它按与 web/phone.html 完全相同的协议连接电脑端：
    WS /ws?role=phone  文本=JSON 控制消息，二进制=单帧 JPEG

用法：
    python tools/fake_phone.py                                # 连接 https://127.0.0.1:8765
    python tools/fake_phone.py --url https://192.168.3.2:8765 --fps 24 --width 1280 --height 720
    python tools/fake_phone.py --seconds 10                   # 推 10 秒后自动退出
"""
import argparse
import base64
import io
import json
import os
import select
import socket
import ssl
import struct
import sys
import threading
import time
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.wsproto import unmask  # noqa: E402


def _mask_payload(data: bytes, mask: bytes) -> bytes:
    n = len(data)
    if n == 0:
        return data
    full = mask * (n // 4) + mask[: n % 4]
    return (int.from_bytes(data, "big") ^ int.from_bytes(full, "big")).to_bytes(n, "big")


class _ClientWS:
    """够用的 WebSocket 客户端（仅用于本工具与测试）。"""

    def __init__(self, sock, initial: bytes = b""):
        self.sock = sock
        self.buf = bytearray(initial)
        self.lock = threading.Lock()
        self.closed = False
        # 发送用互斥（send_json 可能和 send_binary 同时调用）；读路径不抢这把锁：
        # 之前「读线程持锁 + settimeout 轮询」会让发送线程每帧等到轮询超时，测试帧率被压到 14-16 fps。
        # 现在读用 select 等可读（不持锁、不改 socket 超时），recv 在可读后立即返回。
        self._io_lock = threading.Lock()

    def _readable(self, wait: float) -> bool:
        """select 等可读；TLS 层可能已有解出的缓冲数据（pending），需单独判断。"""
        try:
            if isinstance(self.sock, ssl.SSLSocket) and self.sock.pending() > 0:
                return True
            r, _, _ = select.select([self.sock], [], [], max(0.0, wait))
            return bool(r)
        except (OSError, ValueError):
            return False

    def _read(self, n: int, deadline: float):
        while len(self.buf) < n:
            remain = deadline - time.time()
            if remain <= 0:
                return None
            if not self._readable(remain):
                return None
            try:
                chunk = self.sock.recv(262144)
            except (socket.timeout, ssl.SSLWantReadError):
                continue
            except OSError:
                self.closed = True
                return None
            if not chunk:
                self.closed = True
                return None
            self.buf += chunk
        data = bytes(self.buf[:n])
        del self.buf[:n]
        return data

    def recv(self, timeout: float = 0.05):
        """返回 (opcode, payload)；超时或关闭返回 None。"""
        deadline = time.time() + timeout
        h = self._read(2, deadline)
        if h is None:
            return None
        b0, b1 = h[0], h[1]
        op = b0 & 0x0F
        ln = b1 & 0x7F
        masked = b1 & 0x80
        if ln == 126:
            ext = self._read(2, deadline)
            if ext is None:
                return None
            ln = struct.unpack(">H", ext)[0]
        elif ln == 127:
            ext = self._read(8, deadline)
            if ext is None:
                return None
            ln = struct.unpack(">Q", ext)[0]
        mask = self._read(4, deadline) if masked else None
        payload = self._read(ln, deadline) if ln else b""
        if payload is None:
            return None
        if mask:
            payload = unmask(payload, mask)
        return op, payload

    def send(self, op: int, payload: bytes = b""):
        n = len(payload)
        head = bytearray([0x80 | op])
        if n < 126:
            head.append(0x80 | n)
        elif n < 65536:
            head.append(0x80 | 126)
            head += struct.pack(">H", n)
        else:
            head.append(0x80 | 127)
            head += struct.pack(">Q", n)
        mask = os.urandom(4)
        frame = bytes(head) + mask + _mask_payload(payload, mask)
        with self.lock:
            if self.closed:
                raise OSError("连接已关闭")
            with self._io_lock:
                self.sock.settimeout(15.0)
                self.sock.sendall(frame)

    def send_json(self, obj):
        self.send(0x1, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def send_binary(self, data: bytes):
        self.send(0x2, data)


def _font(size: int):
    from PIL import ImageFont
    for name in ("arial.ttf", "segoeui.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    return ImageFont.load_default()


class FakePhone(threading.Thread):
    def __init__(self, url="https://127.0.0.1:8765", fps=20, width=1280, height=720,
                 seconds=0, quality=80, name="FakePhone"):
        super().__init__(daemon=True)
        self.url = url
        self.base_w, self.base_h = int(width), int(height)
        self.width, self.height = int(width), int(height)
        self.fps = int(fps)
        self.seconds = float(seconds)
        self.quality = int(quality)
        self.phone_name = name
        self.stop_event = threading.Event()
        self.connected = threading.Event()
        self.frames_sent = 0
        self.last_config = None
        self.error = None
        self._ws = None
        self._bg = None
        self._font_big = None
        self._font_small = None
        self._replaced = False

    # ------------------------------------------------------------ 连接
    def _connect(self):
        u = urllib.parse.urlparse(self.url)
        host = u.hostname or "127.0.0.1"
        port = u.port or (443 if u.scheme == "wss" else 80)
        secure = u.scheme == "wss"
        raw = socket.create_connection((host, port), timeout=8)
        if secure:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            raw = ctx.wrap_socket(raw, server_hostname=host)
        raw.settimeout(8)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = "/ws?role=phone&name=" + urllib.parse.quote(self.phone_name)
        req = (
            "GET %s HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (path, host, port, key)
        )
        raw.sendall(req.encode("ascii"))
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = raw.recv(4096)
            if not chunk:
                raise RuntimeError("WS 握手失败：连接被关闭")
            resp += chunk
        head, _, rest = resp.partition(b"\r\n\r\n")
        status_line = head.split(b"\r\n")[0].decode("latin1", "replace")
        if "101" not in status_line:
            raise RuntimeError("WS 握手失败：" + status_line)
        self._ws = _ClientWS(raw, rest)

    # ------------------------------------------------------------ 渲染
    def _render(self, n: int) -> bytes:
        from PIL import Image, ImageDraw

        w, h = self.width, self.height
        if self._bg is None or self._bg.size != (w, h):
            # 小尺寸渐变放大，避免逐像素 Python 循环
            sw, sh = 48, 27
            small = Image.new("RGB", (sw, sh))
            px = small.load()
            for y in range(sh):
                for x in range(sw):
                    px[x, y] = (int(18 + 46 * x / sw), int(30 + 70 * y / sh), int(52 + 96 * (1 - x / sw)))
            self._bg = small.resize((w, h), Image.BILINEAR)
            self._font_big = _font(max(18, h // 14))
            self._font_small = _font(max(14, h // 26))
            self._font_small2 = None
        im = self._bg.copy()
        d = ImageDraw.Draw(im)
        # 移动竖条（颜色与界面强调色一致，便于验证画面确实送到了虚拟摄像头）
        bar_w = max(40, w // 16)
        bx = int((n * max(6, w // 100)) % (w + bar_w)) - bar_w
        d.rectangle([bx, 0, bx + bar_w, h], fill=(45, 212, 167))
        d.rectangle([0, 0, w - 1, h - 1], outline=(230, 240, 250), width=max(2, w // 300))
        d.text((w // 24, h // 16), "PhoneCam FAKE PHONE", fill=(240, 248, 255), font=self._font_big)
        d.text((w // 24, h // 16 + int(h / 11)), time.strftime("%H:%M:%S") + "  frame %d" % n,
               fill=(200, 230, 245), font=self._font_small)
        d.text((w // 24, h - h // 6), "%dx%d  target %d fps" % (w, h, self.fps),
               fill=(190, 215, 235), font=self._font_small)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=self.quality)
        return buf.getvalue()

    # ------------------------------------------------------------ 收到的控制消息
    def _apply_config(self, cfg: dict):
        self.last_config = cfg
        if isinstance(cfg.get("fps"), (int, float)):
            self.fps = max(5, min(60, int(cfg["fps"])))
        if isinstance(cfg.get("quality"), (int, float)):
            self.quality = int(round(max(0.3, min(0.95, float(cfg["quality"]))) * 100))
        if isinstance(cfg.get("max_width"), (int, float)):
            mw = max(320, min(1920, int(cfg["max_width"])))
            scale = min(1.0, mw / float(self.base_w))
            ev = lambda v: max(2, int(round(v / 2.0)) * 2)
            nw, nh = ev(self.base_w * scale), ev(self.base_h * scale)
            if (nw, nh) != (self.width, self.height):
                self.width, self.height = nw, nh
                self._bg = None

    def _poll_incoming(self):
        ws = self._ws
        if ws is None:
            return
        for _ in range(8):
            msg = ws.recv(0.0005)
            if msg is None:
                break
            op, payload = msg
            if op == 0x1:
                try:
                    d = json.loads(payload.decode("utf-8"))
                except Exception:
                    continue
                t = d.get("type")
                if t == "ping":
                    ws.send_json({"type": "pong", "t": d.get("t")})
                elif t == "config":
                    self._apply_config(d)
                elif t == "replaced":
                    self._replaced = True
                    self.stop_event.set()
            elif op == 0x8:
                self.stop_event.set()
                break
            elif op == 0x9:
                ws.send(0xA, payload)

    # ------------------------------------------------------------ 主循环
    def run(self):
        try:
            self._connect()
        except Exception as e:
            self.error = "%s: %s" % (type(e).__name__, e)
            return
        ws = self._ws
        # 预热：提前导入 PIL / 构建背景与字体，避免首帧渲染拖慢握手后的响应（影响 RTT 观测）
        try:
            self._render(0)
        except Exception:
            pass
        self.connected.set()
        ws.send_json({"type": "hello", "name": self.phone_name, "device": "FakePhone Generator",
                      "w": self.width, "h": self.height, "fps": self.fps})
        started = time.time()
        end_at = started + self.seconds if self.seconds > 0 else None
        last_frame = 0.0
        last_stat = 0.0
        n = 0
        try:
            while not self.stop_event.is_set():
                now = time.time()
                if end_at is not None and now >= end_at:
                    break
                if now - last_frame >= 1.0 / max(1, self.fps):
                    last_frame = now
                    jpeg = self._render(n)
                    ws.send_binary(jpeg)
                    n += 1
                    self.frames_sent = n
                    if now - last_stat >= 1.0:
                        last_stat = now
                        ws.send_json({"type": "stats", "fps": self.fps,
                                      "kbps": int(len(jpeg) * 8 * self.fps / 1000),
                                      "drop": 0, "w": self.width, "h": self.height,
                                      "device": "FakePhone Generator"})
                self._poll_incoming()
                self.stop_event.wait(0.004)
        except Exception as e:
            if not self._replaced:
                self.error = "%s: %s" % (type(e).__name__, e)
        finally:
            try:
                ws.closed = True
                ws.sock.close()
            except Exception:
                pass


def main(argv=None):
    ap = argparse.ArgumentParser(description="PhoneCam 模拟手机推流客户端")
    ap.add_argument("--url", default="https://127.0.0.1:8765", help="电脑端地址（wss:// 或 ws://）")
    ap.add_argument("--fps", type=int, default=20)
    ap.add_argument("--width", type=int, default=1280)
    ap.add_argument("--height", type=int, default=720)
    ap.add_argument("--quality", type=int, default=80, help="JPEG 质量 1-100")
    ap.add_argument("--seconds", type=float, default=0, help="推流时长（秒），0 表示一直推")
    ap.add_argument("--name", default="FakePhone")
    args = ap.parse_args(argv)

    fp = FakePhone(url=args.url, fps=args.fps, width=args.width, height=args.height,
                   seconds=args.seconds, quality=args.quality, name=args.name)
    fp.start()
    deadline = time.time() + 10
    while time.time() < deadline and not fp.connected.is_set() and fp.is_alive():
        time.sleep(0.05)
    if fp.error:
        print("[fake_phone] 连接失败：%s" % fp.error, flush=True)
        return 1
    print("[fake_phone] 已连接 %s，按 Ctrl+C 结束" % args.url, flush=True)
    try:
        last = 0
        while fp.is_alive():
            time.sleep(1.0)
            if fp.frames_sent != last:
                last = fp.frames_sent
                print("[fake_phone] 已发送 %d 帧  (%dx%d @ %d fps)" % (last, fp.width, fp.height, fp.fps), flush=True)
                if fp.last_config:
                    print("[fake_phone] 收到配置：%s" % json.dumps(fp.last_config, ensure_ascii=False), flush=True)
    except KeyboardInterrupt:
        pass
    fp.stop_event.set()
    fp.join(timeout=2)
    if fp.error:
        print("[fake_phone] 结束：%s" % fp.error, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
