"""icon_comfy.py — ComfyUI 原图 → 应用图标（圆角透明 + 小尺寸光学补偿）。

用法：python icon_comfy.py [raw文件名] [输出前缀]
Hairline 品牌 = 毫发细环；但细线在 16-64px 会低于像素消失。
光学补偿：按目标尺寸把蓝色笔画膨胀到约 1.5px 可见宽度（图标设计常规做法），
大尺寸（>=256）保留 ComfyUI 原始毫发质感。底色自动取样（支持深色高级底）。
"""
import sys
from collections import deque
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter

HERE = Path(__file__).resolve().parent
RAW = HERE / "comfy_out" / (sys.argv[1] if len(sys.argv) > 1 else "hairline_icon_00001_.png")
PREFIX = sys.argv[2] if len(sys.argv) > 2 else "hairline_icon"
ACCENT = (47, 95, 227)


def main() -> None:
    im = Image.open(RAW).convert("RGBA")
    a = np.array(im)
    # 蓝色笔画掩膜
    blue = (a[:, :, 2].astype(int) > a[:, :, 0].astype(int) + 30) & \
           (a[:, :, 2].astype(int) > a[:, :, 1].astype(int) + 20)
    minrgb = a[:, :, :3].min(axis=2).astype(int)
    h, w = a.shape[:2]
    tile_dark = np.median(minrgb[~blue]) < 128
    if tile_dark:
        # 深色底：先泛洪去掉圆角外背景（含 ComfyUI 轻微噪点），再对边缘 unmix
        outer = minrgb >= 200
        seen = np.zeros_like(outer)
        dq = deque()
        for seed in [(0, 0), (0, w - 1), (h - 1, 0), (h - 1, w - 1)]:
            if outer[seed] and not seen[seed]:
                seen[seed] = True
                dq.append(seed)
        while dq:
            y, x = dq.popleft()
            for ny, nx in ((y + 1, x), (y - 1, x), (y, x + 1), (y, x - 1)):
                if 0 <= ny < h and 0 <= nx < w and outer[ny, nx] and not seen[ny, nx]:
                    seen[ny, nx] = True
                    dq.append((ny, nx))
        a[seen, 3] = 0
        core = (~blue) & (minrgb < 200)
        tmed = [int(np.median(a[:, :, c][core])) for c in range(3)]
        tilemin = np.median(minrgb[core])
        cov = np.clip((255 - minrgb) / max(1.0, 255 - tilemin), 0, 1)
        edge = (~blue) & (~seen)
        a[edge, 3] = (cov[edge] * 255).astype(np.uint8)
        a[edge, 0], a[edge, 1], a[edge, 2] = tmed
        blue = blue & ~seen  # 圆角外蓝色噪点不算笔画
    else:
        # 浅色底：圆角外纯白角料 → 透明（从四角泛洪）
        white = (a[:, :, 0] >= 249) & (a[:, :, 1] >= 249) & (a[:, :, 2] >= 249)
        h, w = white.shape
        seen = np.zeros_like(white)
        dq = deque()
        for seed in [(0, 0), (0, w - 1), (h - 1, 0), (h - 1, w - 1)]:
            if white[seed] and not seen[seed]:
                seen[seed] = True
                dq.append(seed)
        while dq:
            y, x = dq.popleft()
            for ny, nx in ((y + 1, x), (y - 1, x), (y, x + 1), (y, x - 1)):
                if 0 <= ny < h and 0 <= nx < w and white[ny, nx] and not seen[ny, nx]:
                    seen[ny, nx] = True
                    dq.append((ny, nx))
        a[seen, 3] = 0
        blue = blue & ~seen
    blue = blue & (a[:, :, 3] > 0)
    mask = Image.fromarray((blue * 255).astype(np.uint8), "L")
    # 底色自动取样（非蓝、非透像素的中位色）
    tile_px = (~blue) & (a[:, :, 3] > 0)
    TILE = tuple(int(np.median(a[:, :, c][tile_px])) for c in range(3))
    # 小尺寸去掉外刻度（膨胀后会与环连成齿轮状）：连通域过滤，只留环+中心点
    lab = np.zeros(blue.shape, np.int32)
    cur = 0
    sizes_comp = []
    ys, xs = np.nonzero(blue)
    pts = set(zip(ys.tolist(), xs.tolist()))
    for p in list(pts):
        if p not in pts:
            continue
        cur += 1
        comp = []
        dq = deque([p])
        pts.discard(p)
        while dq:
            y, x = dq.popleft()
            comp.append((y, x))
            for ny, nx in ((y + 1, x), (y - 1, x), (y, x + 1), (y, x - 1),
                           (y + 1, x + 1), (y + 1, x - 1), (y - 1, x + 1), (y - 1, x - 1)):
                q = (ny, nx)
                if q in pts:
                    pts.discard(q)
                    dq.append(q)
        sizes_comp.append(len(comp))
        for (y, x) in comp:
            lab[y, x] = cur
    keep = np.zeros_like(blue)
    for i, n in enumerate(sizes_comp, 1):
        if n >= 500:  # 环与中心点；刻度为小连通域
            keep[lab == i] = True
    mask_small = Image.fromarray((keep * 255).astype(np.uint8), "L")
    # 底 tile（蓝色位置填 tile 色）
    tile_arr = a.copy()
    tile_arr[blue, 0], tile_arr[blue, 1], tile_arr[blue, 2] = TILE
    tile = Image.fromarray(tile_arr)
    blue_img = Image.new("RGBA", (w, h), ACCENT + (255,))

    sizes = [16, 24, 32, 48, 64, 128, 256]
    variants = []
    for s in sizes:
        k = max(0, round(1.5 * 1024 / s) - 3)
        src = mask_small if s <= 48 else mask
        if k >= 3:
            k |= 1  # 奇数核
            ms = src.filter(ImageFilter.MaxFilter(k))
        else:
            ms = src
        comp = tile.copy()
        comp.paste(blue_img, (0, 0), ms)
        variants.append(comp.resize((s, s), Image.LANCZOS))
    full = Image.fromarray(a)
    full.save(HERE / f"{PREFIX}.png")
    full.save(HERE / f"{PREFIX}.ico", sizes=[(s, s) for s in sizes])
    strip = Image.new("RGBA", (640, 128), (27, 31, 39, 255))
    x = 24
    for s, v in zip(sizes, variants):
        strip.paste(v, (x, (128 - s) // 2), v)
        x += s + 32
    strip.convert("RGB").save(HERE / f"{PREFIX}_preview.png")
    print(f"icon processed: {PREFIX}.png + .ico(7 sizes) + _preview.png, tile={TILE}")


if __name__ == "__main__":
    main()
