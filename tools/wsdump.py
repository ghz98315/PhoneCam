"""临时诊断：明文 WS 探针，打印手机发来的每条消息 opcode/大小/速率。
用法：python tools/wsdump.py 8899
"""
import asyncio
import sys
import time


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    peer = writer.get_extra_info("peername")
    print("connect from", peer, flush=True)
    # 读 HTTP 头
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = await reader.read(4096)
        if not chunk:
            print("eof in header", flush=True)
            return
        data += chunk
    print("headers head:", data[:120].split(b"\r\n")[0], flush=True)
    key = b""
    for line in data.split(b"\r\n"):
        if line.lower().startswith(b"sec-websocket-key:"):
            key = line.split(b":", 1)[1].strip()
    import base64
    import hashlib
    accept = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
    writer.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                 b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n")
    await writer.drain()
    # 模拟 PC 行为：握手后立刻下发一条文本（config），每 2s 一次 ping
    writer.write(b"\x81")  # FIN + text（服务端帧不置 MASK 位）
    import json as _json
    cfg = _json.dumps({"type": "config", "mirror": False, "rotate": 0, "max_width": 1280,
                       "fps": 30, "quality": 0.86}).encode()
    writer.write(bytes([len(cfg)]) + cfg)
    print("sent config text frame", flush=True)
    last_ping = time.time()
    n = 0
    total = 0
    t0 = time.time()
    try:
        while True:
            hdr = await reader.readexactly(2)
            b0, b1 = hdr[0], hdr[1]
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            ln = b1 & 0x7F
            if ln == 126:
                ln = int.from_bytes(await reader.readexactly(2), "big")
            elif ln == 127:
                ln = int.from_bytes(await reader.readexactly(8), "big")
            if masked:
                mask = await reader.readexactly(4)
            payload = await reader.readexactly(ln) if ln else b""
            if masked:
                key = (mask * (ln // 4 + 1))[: max(ln, 1)]
                payload = bytes(c ^ k for c, k in zip(payload, key))
            n += 1
            total += ln
            dt = time.time() - t0
            if time.time() - last_ping > 2:
                last_ping = time.time()
                try:
                    p = _json.dumps({"type": "ping", "t": int(time.time() * 1000)}).encode()
                    writer.write(b"\x81" + bytes([len(p)]) + p)
                except Exception:
                    pass
            kind = {0x1: "text", 0x2: "bin", 0x8: "close", 0x9: "ping"}.get(opcode, str(opcode))
            preview = payload[:60] if opcode == 0x1 else b""
            if n <= 12 or n % 20 == 0:
                print("[%6.2fs] #%d op=%s len=%d total=%d rate=%.1ffps %.0fKB/s %s"
                      % (dt, n, kind, ln, total, n / dt if dt else 0, total / dt / 1024 if dt else 0,
                         preview[:60]), flush=True)
            if opcode == 0x9:  # 协议级 PING → 回 PONG（鸿蒙 netstack 默认 30s 心跳，不回会被断连）
                try:
                    writer.write(b"\x8a" + bytes([len(payload)]) + payload)
                    await writer.drain()
                except Exception:
                    pass
            if opcode == 0x8:
                print("close received", flush=True)
                return
    except (asyncio.IncompleteReadError, ConnectionResetError) as e:
        print("connection end:", type(e).__name__, e, "frames=%d" % n, flush=True)


async def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8899
    server = await asyncio.start_server(handle, "0.0.0.0", port)
    print("listening", port, flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
