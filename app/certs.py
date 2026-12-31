"""自签 HTTPS 证书管理：浏览器调用摄像头要求安全上下文，手机通过局域网 IP 访问必须是 HTTPS。

策略（按优先级）：
1. 用 cryptography 纯 Python 生成/校验证书 —— 不依赖任何外部二进制，Windows 普通 cmd 可直接用；
2. 没有 cryptography 时回退 openssl（PATH、常见安装路径、以及由 git 位置反推的 PortableGit）；
3. 两者都没有但磁盘上已有证书时，仍直接加载（宁可用旧证书也不降级 HTTP）。

证书为 RSA2048、10 年，SAN 覆盖 localhost / 127.0.0.1 与当前所有局域网 IP；
局域网 IP 变化（换 Wi-Fi / DHCP 重新分配）或证书临近过期（<7 天）时自动重签。
"""
import datetime
import ipaddress
import os
import shutil
import ssl
import subprocess
import sys

_EXTRA_PATHS = [
    r"C:\Program Files\Git\usr\bin\openssl.exe",
    r"C:\Program Files\Git\mingw64\bin\openssl.exe",
    r"C:\Program Files\OpenSSL-Win64\bin\openssl.exe",
    r"C:\Program Files\OpenSSL\bin\openssl.exe",
    r"C:\msys64\usr\bin\openssl.exe",
]


def find_openssl():
    p = shutil.which("openssl")
    if p:
        return p
    for c in _EXTRA_PATHS:
        if os.path.exists(c):
            return c
    # 由 git 可执行文件位置反推 PortableGit 自带的 openssl（WorkBuddy / Git for Windows 均为此结构）
    git = shutil.which("git")
    if git:
        base = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(git))))
        for rel in (os.path.join("usr", "bin", "openssl.exe"), os.path.join("mingw64", "bin", "openssl.exe")):
            cand = os.path.join(base, rel)
            if os.path.exists(cand):
                return cand
    return None


# ---------------------------------------------------------------- 证书内容校验
def _norm_ips(ips):
    out = set()
    for ip in ips or []:
        try:
            out.add(str(ipaddress.ip_address(str(ip))))
        except ValueError:
            pass
    return out


def _cert_covers_crypto(cert_path, ips):
    """用 cryptography 判断现有证书是否有效、未临近过期、SAN 覆盖当前 IP。无法判定返回 None。"""
    if not os.path.exists(cert_path):
        return False
    try:
        from cryptography import x509
    except Exception:
        return None
    try:
        with open(cert_path, "rb") as f:
            cert = x509.load_pem_x509_certificate(f.read())
        now = datetime.datetime.now(datetime.timezone.utc)
        not_after = getattr(cert, "not_valid_after_utc", None)
        if not_after is None:
            not_after = cert.not_valid_after.replace(tzinfo=datetime.timezone.utc)
        if not_after - now < datetime.timedelta(days=7):
            return False
        try:
            ext = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        except x509.ExtensionNotFound:
            return False
        dns = {str(n).lower() for n in ext.get_values_for_type(x509.DNSName)}
        ipset = {str(a) for a in ext.get_values_for_type(x509.IPAddress)}
        if "localhost" not in dns or "127.0.0.1" not in ipset:
            return False
        return _norm_ips(ips).issubset(ipset)
    except Exception:
        return False


def _generate_crypto(cert_dir, ips):
    """用 cryptography 生成自签证书，成功返回 True。"""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    except Exception:
        return False
    cert_path = os.path.join(cert_dir, "cert.pem")
    key_path = os.path.join(cert_dir, "key.pem")
    try:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, "PhoneCam Local"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "PhoneCam"),
        ])
        now = datetime.datetime.now(datetime.timezone.utc)
        san = [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
        for ip in sorted(_norm_ips(ips)):
            san.append(x509.IPAddress(ipaddress.ip_address(ip)))
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True, content_commitment=False, key_encipherment=True,
                    data_encipherment=False, key_agreement=False, key_cert_sign=False,
                    crl_sign=False, encipher_only=False, decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectAlternativeName(san), critical=False)
            .sign(key, hashes.SHA256())
        )
        with open(cert_path, "wb") as f:
            f.write(cert.public_bytes(serialization.Encoding.PEM))
        with open(key_path, "wb") as f:
            f.write(
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.TraditionalOpenSSL,
                    serialization.NoEncryption(),
                )
            )
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- openssl 回退
def _run(openssl, args):
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        [openssl] + args,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        creationflags=flags,
        timeout=60,
    )


def _cert_covers_openssl(openssl, cert_path, ips):
    if not os.path.exists(cert_path):
        return False
    try:
        r = _run(openssl, ["x509", "-in", cert_path, "-noout", "-checkend", "604800"])
        if r.returncode != 0:
            return False
        r = _run(openssl, ["x509", "-in", cert_path, "-noout", "-text"])
        text = r.stdout.decode("utf-8", "replace")
        for ip in _norm_ips(ips):
            if ("IP Address:" + ip) not in text:
                return False
        return "DNS:localhost" in text
    except Exception:
        return False


def _generate_openssl(openssl, cert_dir, ips):
    cert_path = os.path.join(cert_dir, "cert.pem")
    key_path = os.path.join(cert_dir, "key.pem")
    cfg_path = os.path.join(cert_dir, "san.cnf")
    alt = ["DNS.1=localhost", "IP.1=127.0.0.1"]
    for i, ip in enumerate(sorted(_norm_ips(ips)), start=2):
        alt.append("IP.%d=%s" % (i, ip))
    cfg = (
        "[req]\n"
        "distinguished_name=dn\n"
        "x509_extensions=v3\n"
        "prompt=no\n"
        "[dn]\n"
        "CN=PhoneCam Local\n"
        "O=PhoneCam\n"
        "[v3]\n"
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectAltName=@alt\n"
        "[alt]\n" + "\n".join(alt) + "\n"
    )
    with open(cfg_path, "w", encoding="ascii") as f:
        f.write(cfg)
    r = _run(
        openssl,
        [
            "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", key_path, "-out", cert_path,
            "-days", "3650", "-config", cfg_path,
        ],
    )
    if r.returncode != 0 or not os.path.exists(cert_path) or not os.path.exists(key_path):
        return False
    return True


# ---------------------------------------------------------------- 对外入口
def ensure_cert(cert_dir, ips):
    """确保存在可用的自签证书并返回 (ssl.SSLContext, cert_path)；彻底无法获得证书时返回 (None, None)。"""
    os.makedirs(cert_dir, exist_ok=True)
    cert_path = os.path.join(cert_dir, "cert.pem")
    key_path = os.path.join(cert_dir, "key.pem")
    have = os.path.exists(cert_path) and os.path.exists(key_path)

    need_sign = not have
    if have:
        covers = _cert_covers_crypto(cert_path, ips)
        if covers is None:
            openssl = find_openssl()
            covers = _cert_covers_openssl(openssl, cert_path, ips) if openssl else None
        # covers 为 None 表示无工具可校验：沿用已有证书，不贸然重签
        need_sign = covers is False

    if need_sign:
        ok = _generate_crypto(cert_dir, ips)
        if not ok:
            openssl = find_openssl()
            if openssl:
                ok = _generate_openssl(openssl, cert_dir, ips)
        if not ok and not have:
            return None, None
        # 重签失败但已有旧证书：继续用旧的，不降级 HTTP

    if not (os.path.exists(cert_path) and os.path.exists(key_path)):
        return None, None

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
    except Exception as e:
        sys.stderr.write("加载 HTTPS 证书失败: %s\n" % e)
        return None, None
    return ctx, cert_path
