"""人像美颜参数模型（对标直播伴侣「摄像头美颜」的基础页签）。

- 参数全部量化到 0–100（或 -50–50 的调色量），服务端做统一校验与钳制；
- 预设（自然 / 白皙 / 好气色 / 奶油肌 / 通透）由服务端展开为具体参数，手机端与控制台共用同一份；
- 真正的像素处理在手机浏览器 WebGL 片元着色器里完成（web/phone.html），这里只负责“参数真相源”。
"""
import copy

FILTERS = ("none", "cold", "pink", "soft", "warm", "cream", "film", "fresh")

# key -> (min, max)
BEAUTY_RANGES = {
    "smooth": (0, 100),      # 磨皮（保边低通，皮肤区域）
    "whiten": (0, 100),      # 美白
    "rosy": (0, 100),        # 红润
    "even": (0, 100),        # 匀肤（大半径低频肤色均衡，消除斑驳）
    "glow": (0, 100),        # 柔光（高光扩散，降低反差，画面更柔和）
    "denoise": (0, 100),     # 时域降噪（帧间自适应融合，抑制噪点/闪烁）
    "clarity": (0, 100),     # 清晰（人物细节 / 局部对比）
    "sharpen": (0, 100),     # 锐化
    "brightness": (-50, 50), # 亮度
    "contrast": (-50, 50),   # 对比度
    "saturation": (-50, 50), # 饱和度
    "temp": (-50, 50),       # 色温（正=暖，负=冷）
    "filter_strength": (0, 100),
}

# 2.0 默认风格：对标 iVCam 的「柔和均匀」——以时域降噪 + 匀肤 + 柔光为主，
# 默认不做清晰/锐化（这两个参数会把噪点与皮肤纹理的反差放大，画面显得硬、花）。
DEFAULT_BEAUTY = {
    "on": True,
    "preset": "natural",
    "smooth": 30, "whiten": 16, "rosy": 12, "even": 30, "glow": 24, "denoise": 45,
    "clarity": 0, "sharpen": 0,
    "brightness": 0, "contrast": 0, "saturation": 0, "temp": 0,
    "filter": "none", "filter_strength": 0,
}

_NEUTRAL = {
    "brightness": 0, "contrast": 0, "saturation": 0, "temp": 0,
}

# 预设值参考直播伴侣公开的“自然档”常用参数区间（磨皮 20–50、美白 ≤45、锐化约磨皮一半）
PRESETS = {
    "natural": dict(smooth=30, whiten=16, rosy=12, even=30, glow=24, denoise=45,
                    clarity=0, sharpen=0, filter="none", filter_strength=0, **_NEUTRAL),
    "fair": dict(smooth=28, whiten=42, rosy=8, even=32, glow=26, denoise=45,
                 clarity=0, sharpen=0, filter="cold", filter_strength=22, **_NEUTRAL),
    "rosy": dict(smooth=28, whiten=12, rosy=38, even=32, glow=26, denoise=45,
                 clarity=0, sharpen=0, filter="pink", filter_strength=18, **_NEUTRAL),
    "creamy": dict(smooth=46, whiten=26, rosy=20, even=42, glow=40, denoise=55,
                   clarity=0, sharpen=0, filter="cream", filter_strength=30, **_NEUTRAL),
    "clear": dict(smooth=18, whiten=14, rosy=8, even=18, glow=10, denoise=35,
                  clarity=20, sharpen=10, filter="soft", filter_strength=15, **_NEUTRAL),
}


def is_legacy(value):
    """v1.x 保存的美颜对象没有 denoise 字段，风格与 2.0 差异大，读取时整体作废回到新默认。"""
    return isinstance(value, dict) and "denoise" not in value


def default_beauty():
    return copy.deepcopy(DEFAULT_BEAUTY)


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def sanitize(value):
    """把任意来源（settings.json / 请求）的美颜对象清洗成合法结构。"""
    b = default_beauty()
    if isinstance(value, dict):
        b = apply_patch(b, value, keep_preset=True)
    return b


def apply_patch(base, patch, keep_preset=False):
    """在 base 上合并局部修改；修改了具体参数而没显式指定 preset 时标为 custom。"""
    out = copy.deepcopy(base)
    if not isinstance(patch, dict):
        return out
    touched = False
    explicit_preset = None
    if "on" in patch:
        out["on"] = bool(patch["on"])
    if "preset" in patch and str(patch["preset"]) in PRESETS:
        explicit_preset = str(patch["preset"])
    for k, (lo, hi) in BEAUTY_RANGES.items():
        if k in patch:
            try:
                v = float(patch[k])
            except (TypeError, ValueError):
                continue
            if v != v:  # NaN
                continue
            iv = int(round(v))
            out[k] = _clamp(iv, lo, hi)
            touched = True
    if "filter" in patch:
        f = str(patch["filter"])
        if f in FILTERS:
            out["filter"] = f
            touched = True
    if explicit_preset is not None:
        out["preset"] = explicit_preset
    elif touched and not keep_preset:
        out["preset"] = "custom"
    return out


def apply_preset(base, name):
    """套用预设（同时开启美颜）；name='off' 表示关闭美颜。未知预设返回 None。"""
    out = copy.deepcopy(base)
    if name == "off":
        out["on"] = False
        return out
    if name not in PRESETS:
        return None
    out.update(copy.deepcopy(PRESETS[name]))
    out["on"] = True
    out["preset"] = name
    return out
