"""make_icon.py — Hairline 应用图标：毫发级细环 + 针眼点（品牌隐喻：精度）。

Pillow 4x 超采样绘制，圆角外天然透明；导出 png + 多尺寸 ico。
设计合约同 Mio 系：单强调蓝 #2F5FE3 + 中性底 #F6F7F9，扁平无渐变。
"""
from pathlib import Path

from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
S = 4096  # 4x 超采样

ACCENT = (47, 95, 227, 255)     # #2F5FE3
TILE = (246, 247, 249, 255)     # #F6F7F9


def main() -> None:
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([0, 0, S - 1, S - 1], radius=720, fill=TILE)
    # 毫发级细环（线宽约为半径的 1/18，细而清晰）
    cx, cy, r = S // 2, int(S * 0.47), int(S * 0.255)
    w = 56
    d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=ACCENT, width=w)
    # 针眼实心点
    dr = 144
    d.ellipse([cx - dr, cy - dr, cx + dr, cy + dr], fill=ACCENT)
    # 四向毫发刻度（测量隐喻）
    tick_l, tick_w = 120, 24
    for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
        x0 = cx + dx * (r + 160)
        y0 = cy + dy * (r + 160)
        x1 = cx + dx * (r + 160 + tick_l)
        y1 = cy + dy * (r + 160 + tick_l)
        d.line([x0, y0, x1, y1], fill=ACCENT, width=tick_w)
    out = im.resize((1024, 1024), Image.LANCZOS)
    out.save(HERE / "hairline_icon.png")
    out.save(HERE / "hairline_icon.ico",
             sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    strip = Image.new("RGBA", (640, 128), (27, 31, 39, 255))
    x = 24
    for s in (16, 24, 32, 48, 64, 96):
        th = out.resize((s, s), Image.LANCZOS)
        strip.paste(th, (x, (128 - s) // 2), th)
        x += s + 32
    strip.convert("RGB").save(HERE / "icon_preview.png")
    print("icon saved:", (HERE / "hairline_icon.png").stat().st_size, "B")


if __name__ == "__main__":
    main()
