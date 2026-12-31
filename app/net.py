"""网络工具：局域网 IP 探测、二维码生成。"""
import io
import socket


def lan_ips():
    """返回本机可被手机访问的局域网 IPv4 列表（优先默认出口网卡地址）。"""
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.2)
        # UDP connect 不会真正发包，只用于让系统选出默认出口网卡地址
        s.connect(("10.255.255.255", 1))
        ips.append(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    out = [ip for ip in ips if not ip.startswith("127.") and not ip.startswith("169.254.")]

    def rank(ip):
        if ip.startswith("192.168."):
            return 0
        if ip.startswith("10."):
            return 1
        if ip.startswith("172."):
            return 2
        return 3

    out.sort(key=rank)
    return out or ["127.0.0.1"]


def make_qr_svg(data: str):
    """生成二维码 SVG 字节串；qrcode 未安装时返回 None。"""
    try:
        import qrcode
        import qrcode.image.svg
    except Exception:
        return None
    try:
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=10,
            border=2,
            image_factory=qrcode.image.svg.SvgPathImage,
        )
        qr.add_data(data)
        qr.make(fit=True)
        img = qr.make_image()
        buf = io.BytesIO()
        img.save(buf)
        return buf.getvalue()
    except Exception:
        return None
