"""极简 WebSocket（RFC 6455）服务端实现，零第三方依赖。

能力：
- 握手 key 计算
- 读取客户端帧：掩码还原（大整数异或，C 速度）、分片重组、ping 自动回 pong、close 处理
- 空闲超时返回 None（调用方据此轮询外发队列 / 发心跳）
- 发送：文本/二进制/关闭帧，线程安全
"""
import base64
import hashlib
import socket
import struct
import threading

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_FRAME = 32 * 1024 * 1024  # 单帧上限，防止异常客户端耗尽内存


class WSClosed(Exception):
    """连接已关闭 / 协议错误 / 读取超时。"""


def accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + _GUID).encode("ascii")).digest()).decode("ascii")


def unmask(data: bytes, mask: bytes) -> bytes:
    """用 4 字节掩码还原数据。用大整数异或避免逐字节 Python 循环。"""
    n = len(data)
    if n == 0:
        return data
    full = mask * (n // 4) + mask[: n % 4]
    return (int.from_bytes(data, "big") ^ int.from_bytes(full, "big")).to_bytes(n, "big")


class WebSocket:
    def __init__(self, sock):
        self.sock = sock
        self._send_lock = threading.Lock()
        self._buf = bytearray()
        self.closed = False

    # ------------------------------------------------------------------ 读
    def _fill(self, n: int, idle_timeout: float) -> bool:
        """尽量让缓冲区至少有 n 字节。缓冲区为空且空闲超时时返回 False。"""
        while len(self._buf) < n:
            timeout = idle_timeout if not self._buf else 10.0
            self.sock.settimeout(timeout)
            try:
                chunk = self.sock.recv(262144)
            except socket.timeout:
                if self._buf:
                    raise WSClosed("读取帧超时")
                return False
            except ValueError:
                # SSLSocket 在未完成握手/已关闭时可能抛 ValueError
                raise WSClosed("套接字不可用")
            except OSError as e:
                raise WSClosed(str(e))
            if not chunk:
                raise WSClosed("对端关闭连接")
            self._buf += chunk
        return True

    def _read_exact(self, n: int) -> bytes:
        if not self._fill(n, 10.0):
            raise WSClosed("读取超时")
        data = bytes(self._buf[:n])
        del self._buf[:n]
        return data

    def _read_frame(self, idle_timeout: float):
        if not self._fill(2, idle_timeout):
            return None
        hdr = self._read_exact(2)
        fin = bool(hdr[0] & 0x80)
        opcode = hdr[0] & 0x0F
        masked = bool(hdr[1] & 0x80)
        ln = hdr[1] & 0x7F
        if ln == 126:
            ln = struct.unpack(">H", self._read_exact(2))[0]
        elif ln == 127:
            ln = struct.unpack(">Q", self._read_exact(8))[0]
        if ln > _MAX_FRAME:
            raise WSClosed("帧过大")
        mask = self._read_exact(4) if masked else None
        payload = self._read_exact(ln) if ln else b""
        if mask:
            payload = unmask(payload, mask)
        return fin, opcode, payload

    def recv(self, idle_timeout: float = 0.2):
        """读取一条完整消息，返回 (opcode, payload)；空闲超时返回 None；关闭抛 WSClosed。"""
        frag_op = None
        frag = bytearray()
        while True:
            frame = self._read_frame(idle_timeout if frag_op is None else 10.0)
            if frame is None:
                return None
            fin, op, payload = frame
            if op == 0x8:  # close
                try:
                    self._send_raw(0x8, payload[:2])
                except Exception:
                    pass
                self.closed = True
                raise WSClosed("对端发送 close")
            if op == 0x9:  # ping → pong
                try:
                    self._send_raw(0xA, payload)
                except Exception:
                    raise WSClosed("回 pong 失败")
                continue
            if op == 0xA:  # pong
                continue
            if op in (0x1, 0x2):
                if fin:
                    return op, payload
                frag_op = op
                frag = bytearray(payload)
            elif op == 0x0:  # continuation
                if frag_op is None:
                    raise WSClosed("非法续帧")
                frag += payload
                if fin:
                    return frag_op, bytes(frag)
            else:
                raise WSClosed("未知操作码 %d" % op)

    # ------------------------------------------------------------------ 写
    def _send_raw(self, opcode: int, payload: bytes = b"") -> None:
        with self._send_lock:
            if self.closed:
                raise WSClosed("连接已关闭")
            n = len(payload)
            head = bytearray([0x80 | opcode])
            if n < 126:
                head.append(n)
            elif n < 65536:
                head.append(126)
                head += struct.pack(">H", n)
            else:
                head.append(127)
                head += struct.pack(">Q", n)
            try:
                self.sock.sendall(bytes(head) + payload)
            except OSError as e:
                self.closed = True
                raise WSClosed(str(e))

    def send_text(self, text: str) -> None:
        self._send_raw(0x1, text.encode("utf-8"))

    def send_binary(self, data: bytes) -> None:
        self._send_raw(0x2, data)

    def close(self, code: int = 1000, reason: str = "") -> None:
        if self.closed:
            return
        try:
            self._send_raw(0x8, struct.pack(">H", code) + reason.encode("utf-8")[:100])
        except Exception:
            pass
        self.closed = True
