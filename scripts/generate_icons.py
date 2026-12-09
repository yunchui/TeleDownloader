#!/usr/bin/env python3
"""生成 fpk 应用图标(纯标准库,无第三方依赖)。

产出:
  ICON.PNG            64x64(包根目录)
  ICON_256.PNG        256x256(包根目录)
  app/ui/images/icon_{16,24,32,48,64,128,256}.png(桌面入口图标)
"""
from __future__ import annotations

import struct
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 主题渐变(与 Web 界面一致):蓝 -> 紫
C1 = (59, 108, 246)
C2 = (123, 91, 242)

SS = 4  # 超采样倍数(抗锯齿)


def in_rounded_rect(x: float, y: float, w: float, radius: float) -> bool:
    r = radius
    if x < r and y < r:
        return (x - r) ** 2 + (y - r) ** 2 <= r * r
    if x >= w - r and y < r:
        return (x - (w - r)) ** 2 + (y - r) ** 2 <= r * r
    if x < r and y >= w - r:
        return (x - r) ** 2 + (y - (w - r)) ** 2 <= r * r
    if x >= w - r and y >= w - r:
        return (x - (w - r)) ** 2 + (y - (w - r)) ** 2 <= r * r
    return 0 <= x < w and 0 <= y < w


def in_rounded_box(x, y, x1, y1, x2, y2, r) -> bool:
    if x < x1 + r and y < y1 + r:
        return (x - (x1 + r)) ** 2 + (y - (y1 + r)) ** 2 <= r * r
    if x > x2 - r and y < y1 + r:
        return (x - (x2 - r)) ** 2 + (y - (y1 + r)) ** 2 <= r * r
    if x < x1 + r and y > y2 - r:
        return (x - (x1 + r)) ** 2 + (y - (y2 - r)) ** 2 <= r * r
    if x > x2 - r and y > y2 - r:
        return (x - (x2 - r)) ** 2 + (y - (y2 - r)) ** 2 <= r * r
    return x1 <= x <= x2 and y1 <= y <= y2


def glyph_alpha(x: float, y: float, w: float) -> float:
    """白色下载图形(箭头 + 托盘)的覆盖度 0..1。"""
    cx = w / 2

    # 箭杆
    stem_top, stem_bot, half = 0.24 * w, 0.46 * w, 0.065 * w
    if stem_top <= y <= stem_bot and abs(x - cx) <= half:
        return 1.0

    # 箭头(三角形)
    head_top, head_bot, head_half = 0.42 * w, 0.62 * w, 0.185 * w
    if head_top <= y <= head_bot:
        t = (y - head_top) / (head_bot - head_top)
        if abs(x - cx) <= head_half * t:
            return 1.0

    # 托盘(圆角横条)
    if in_rounded_box(
        x, y,
        cx - 0.235 * w, 0.70 * w, cx + 0.235 * w, 0.77 * w,
        0.035 * w,
    ):
        return 1.0
    return 0.0


def render(size: int) -> list:
    w = float(size)
    radius = 0.225 * w
    rows = []
    for y in range(size):
        row = []
        for x in range(size):
            # SS×SS 子像素平均抗锯齿
            r_acc = g_acc = b_acc = a_acc = 0
            for sy in range(SS):
                for sx in range(SS):
                    px = x + (sx + 0.5) / SS
                    py = y + (sy + 0.5) / SS
                    if not in_rounded_rect(px, py, w, radius):
                        continue
                    t = (px + py) / (2 * w)
                    r, g, b = (round(c1 + (c2 - c1) * t) for c1, c2 in zip(C1, C2))
                    a = 255
                    ga = glyph_alpha(px, py, w)
                    if ga > 0:
                        r = round(r + (255 - r) * ga)
                        g = round(g + (255 - g) * ga)
                        b = round(b + (255 - b) * ga)
                    r_acc += r
                    g_acc += g
                    b_acc += b
                    a_acc += a
            n = SS * SS
            if a_acc == 0:
                row.append((0, 0, 0, 0))
            else:
                row.append((r_acc // n, g_acc // n, b_acc // n, a_acc // n))
        rows.append(row)
    return rows


def write_png(path: Path, pixels: list) -> None:
    h = len(pixels)
    w = len(pixels[0])
    raw = b"".join(
        b"\x00" + b"".join(struct.pack("4B", *px) for px in row) for row in pixels
    )

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)
    print(f"生成 {path.relative_to(ROOT)} ({w}x{h})")


def main() -> None:
    write_png(ROOT / "ICON_256.PNG", render(256))
    write_png(ROOT / "ICON.PNG", render(64))
    for size in (16, 24, 32, 48, 64, 128, 256):
        write_png(ROOT / f"app/ui/images/icon_{size}.png", render(size))


if __name__ == "__main__":
    main()
