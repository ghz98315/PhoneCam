#!/usr/bin/env python3
"""生成 PhoneCam 品牌图标（手机端 PWA / 浏览器标签 / exe 与安装程序图标）。

用法（在 PhoneCam 目录下，需 Pillow）：
    python tools/make_icons.py

设计（2.5 版，简约风）：
    亮绿渐变圆角底 + 白色实心相机剪影 + 绿色镜头环孔与白色镜头芯，无描边、无光晕、小尺寸也清晰。
    与手机端强调色接近（#2dd4a7 → 更亮的 #22d47a / #10b981），一眼能认出是「摄像头」。
产物：
    web/icon-192.png / icon-512.png / icon-maskable-512.png / favicon.ico
    tools/icon.ico（多尺寸：16/24/32/48/64/128/256，供 PhoneCam.exe / PhoneCamSetup.exe / 快捷方式使用）
"""
import os

from PIL import Image, ImageDraw

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB = os.path.join(ROOT, "web")
TOOLS = os.path.join(ROOT, "tools")

S = 512          # 设计基准尺寸
SS = 4           # 超采样倍数（先画大图再缩小，边缘更干净）

G_TOP = (46, 232, 134)      # #2ee886 顶部亮绿
G_BOT = (16, 185, 129)      # #10b981 底部青绿
WHITE = (255, 255, 255, 255)


def _gradient(size):
    """对角线性渐变（左上亮绿 → 右下青绿），用 numpy 向量化生成。"""
    img = Image.new("RGB", (size, size))
    import numpy as np
    yy, xx = np.mgrid[0:size, 0:size].astype("float32")
    t = (xx + yy) / float(2 * (size - 1))           # 0..1 对角
    t = np.clip((t - 0.08) / 0.84, 0, 1)
    top = np.array(G_TOP, dtype="float32")
    bot = np.array(G_BOT, dtype="float32")
    arr = top[None, None, :] * (1 - t[..., None]) + bot[None, None, :] * t[..., None]
    arr = arr.astype("uint8")
    return Image.fromarray(arr, "RGB").convert("RGBA")


def _glyph(size, scale=1.0):
    """透明底白色相机剪影：圆角机身 + 顶部取景器凸起 + 镜头镂空环 + 白色镜头芯。"""
    k = size / 512.0 * scale
    ox = size / 2.0 - 256 * k
    oy = size / 2.0 - 256 * k

    def P(x, y):
        return (ox + x * k, oy + y * k)

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # 机身
    d.rounded_rectangle([P(86, 178), P(426, 398)], radius=52 * k, fill=WHITE)
    # 取景器凸起（与机身融合）
    d.rounded_rectangle([P(196, 130), P(316, 210)], radius=30 * k, fill=WHITE)
    # 镜头外环：镂空（透明，露出绿色底）
    d.ellipse([P(256 - 86, 300 - 86), P(256 + 86, 300 + 86)], fill=(0, 0, 0, 0))
    # 镜头环（白色圆环）与镜头芯（白色圆点），形成参考图的「白环 + 白点」
    d.ellipse([P(256 - 62, 300 - 62), P(256 + 62, 300 + 62)], fill=WHITE)
    d.ellipse([P(256 - 38, 300 - 38), P(256 + 38, 300 + 38)], fill=(0, 0, 0, 0))
    d.ellipse([P(256 - 16, 300 - 16), P(256 + 16, 300 + 16)], fill=WHITE)
    return img


def make_icon(out_size, maskable=False, rounded=True):
    size = S * SS
    base = _gradient(size)
    if maskable:
        gly = _glyph(size, scale=0.70)
    elif rounded:
        gly = _glyph(size, scale=0.98)
    else:
        gly = _glyph(size, scale=0.94)
    out = Image.alpha_composite(base, gly)
    if rounded and not maskable:
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, size - 1, size - 1], radius=int(116 * SS), fill=255)
        out.putalpha(mask)
    return out.resize((out_size, out_size), Image.LANCZOS)


def main():
    os.makedirs(WEB, exist_ok=True)
    jobs = [
        ("icon-192.png", 192, False, True),
        ("icon-512.png", 512, False, True),
        ("icon-maskable-512.png", 512, True, False),
    ]
    for name, sz, maskable, rounded in jobs:
        im = make_icon(sz, maskable=maskable, rounded=rounded)
        p = os.path.join(WEB, name)
        im.save(p, "PNG", optimize=True)
        print("已生成 %s（%d×%d，%d 字节）" % (p, sz, sz, os.path.getsize(p)))

    # 多尺寸 ICO：浏览器 favicon + exe/安装程序图标 + 快捷方式图标
    sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    frames = [make_icon(max(w, h), maskable=True, rounded=False) for w, h in sizes]
    ico_web = os.path.join(WEB, "favicon.ico")
    frames[-1].save(ico_web, format="ICO", sizes=sizes)
    print("已生成 %s（%d 字节）" % (ico_web, os.path.getsize(ico_web)))
    ico_tools = os.path.join(TOOLS, "icon.ico")
    frames[-1].save(ico_tools, format="ICO", sizes=sizes)
    print("已生成 %s（%d 字节）" % (ico_tools, os.path.getsize(ico_tools)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
