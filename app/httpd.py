"""HTTP/HTTPS 路由层：页面、控制 API、MJPEG 流、快照、WebSocket 升级。"""
import json
import os
import queue
import socket
import ssl
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .net import make_qr_svg
from .wsproto import WSClosed, accept_key


def _web_dir():
    """开发态取项目 web/；PyInstaller 冻结后取解包目录（_MEIPASS）/web。"""
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, "web")


WEB_DIR = _web_dir()

_CTYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".webmanifest": "application/manifest+json; charset=utf-8",
}


class AppServer(ThreadingHTTPServer):
    """同一端口同时接受 HTTPS 与明文 HTTP：

    - 首字节为 0x16（TLS ClientHello）→ 按 HTTPS 握手（手机端 getUserMedia 必须是安全上下文）；
    - 其余按明文 HTTP 处理（本机桌面窗口 / http://localhost 控制台，无需自签证书信任）。
    嗅探在每连接的子线程里做，不阻塞 accept。
    """
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, hub, ssl_context=None):
        self.hub = hub
        self.ssl_context = ssl_context
        super().__init__(addr, Handler)

    def process_request(self, request, client_address):
        t = threading.Thread(target=self._process, args=(request, client_address), daemon=True)
        t.start()

    def _process(self, request, client_address):
        try:
            if self.ssl_context is not None:
                try:
                    request.settimeout(10)
                    head = request.recv(1, socket.MSG_PEEK)
                    if not head:
                        request.close()
                        return
                    if head[0] == 0x16:
                        request = self.ssl_context.wrap_socket(request, server_side=True)
                    request.settimeout(None)
                except (ssl.SSLError, OSError):
                    try:
                        request.close()
                    except Exception:
                        pass
                    return
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            try:
                self.shutdown_request(request)
            except Exception:
                pass

    def server_bind(self):
        # 跳过 HTTPServer.server_bind 里的 getfqdn 反向解析（Windows 上可能卡 1 秒以上）
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name = "phonecam"
        self.server_port = self.server_address[1]

    def handle_error(self, request, client_address):
        import sys
        et = sys.exc_info()[0]
        if et is not None and issubclass(et, (ssl.SSLError, OSError, WSClosed, TimeoutError, ValueError)):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PhoneCam/2.0"
    sys_version = ""

    def log_message(self, fmt, *args):  # 静默常规访问日志，关键事件由 Hub 打印
        pass

    # ---------------------------------------------------------------- 响应工具
    def _send_bytes(self, body: bytes, ctype: str, status: int = 200, extra=None):
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("Connection", "close")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _send_json(self, obj, status: int = 200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(body, "application/json; charset=utf-8", status)

    def _send_file(self, name: str):
        path = os.path.join(WEB_DIR, name)
        try:
            with open(path, "rb") as f:
                body = f.read()
        except OSError:
            return self._send_bytes(b"page not found", "text/plain; charset=utf-8", 404)
        ext = os.path.splitext(name)[1].lower()
        self._send_bytes(body, _CTYPES.get(ext, "application/octet-stream"))

    # ---------------------------------------------------------------- GET
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/ws":
            return self._handle_ws(qs)
        if path in ("/", "/index.html", "/console", "/console.html"):
            return self._send_file("console.html")
        if path in ("/phone", "/phone.html"):
            return self._send_file("phone.html")
        if path in ("/live", "/live.html"):
            return self._send_file("live.html")
        # 手机端 PWA（添加到桌面）所需资源
        if path == "/manifest.webmanifest":
            return self._send_file("manifest.webmanifest")
        if path in ("/icon-192.png", "/icon-512.png", "/icon-maskable-512.png", "/apple-touch-icon.png"):
            return self._send_file("icon-192.png" if path == "/apple-touch-icon.png" else path[1:])
        if path == "/api/status":
            return self._send_json(self.server.hub.status())
        if path == "/api/qr.svg":
            data = (qs.get("data") or [""])[0][:512]
            svg = make_qr_svg(data) if data else None
            if not svg:
                return self._send_json({"ok": False, "error": "二维码不可用（未安装 qrcode）"}, 501)
            return self._send_bytes(svg, "image/svg+xml")
        if path == "/stream.mjpeg":
            return self._handle_mjpeg()
        if path == "/snapshot.jpg":
            jpeg = self.server.hub.latest_jpeg()
            if not jpeg:
                return self._send_json({"ok": False, "error": "尚无画面"}, 404)
            return self._send_bytes(jpeg, "image/jpeg")
        if path == "/favicon.ico":
            return self._send_file("favicon.ico")
        return self._send_bytes(b"not found", "text/plain; charset=utf-8", 404)

    # ---------------------------------------------------------------- POST
    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/control":
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n < 0 or n > (1 << 20):
                    raise ValueError("请求体过大")
                raw = self.rfile.read(n) if n else b"{}"
                body = json.loads(raw.decode("utf-8") or "{}")
                if not isinstance(body, dict):
                    raise ValueError("请求体须为 JSON 对象")
            except Exception:
                return self._send_json({"ok": False, "error": "请求体不是合法 JSON"}, 400)
            try:
                res = self.server.hub.control(body)
            except Exception as e:
                res = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
            self._send_json(res, 200 if res.get("ok") else 400)
            return
        self._send_json({"ok": False, "error": "not found"}, 404)

    # ---------------------------------------------------------------- WebSocket
    def _handle_ws(self, qs):
        if (self.headers.get("Upgrade") or "").lower() != "websocket":
            return self._send_json({"ok": False, "error": "需要 WebSocket 升级"}, 426)
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            return self._send_json({"ok": False, "error": "缺少 Sec-WebSocket-Key"}, 400)
        role = (qs.get("role") or ["phone"])[0]
        if role != "phone":
            return self._send_json({"ok": False, "error": "未知角色：%s" % role}, 400)
        name = (qs.get("name") or ["手机"])[0][:40]
        handshake = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Accept: %s\r\n\r\n" % accept_key(key)
        )
        try:
            self.connection.sendall(handshake.encode("ascii"))
        except OSError:
            return
        self.close_connection = True
        from .wsproto import WebSocket
        ws = WebSocket(self.connection)
        try:
            self.server.hub.serve_phone(ws, name)
        except Exception as e:
            import traceback
            traceback.print_exc()

    # ---------------------------------------------------------------- MJPEG
    def _handle_mjpeg(self):
        hub = self.server.hub
        q = hub.subscribe_mjpeg()
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.flush()
            while True:
                try:
                    jpeg = q.get(timeout=5.0)
                except queue.Empty:
                    continue
                chunk = (
                    b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                    + str(len(jpeg)).encode("ascii")
                    + b"\r\n\r\n" + jpeg + b"\r\n"
                )
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, ValueError):
            pass
        finally:
            hub.unsubscribe_mjpeg(q)
