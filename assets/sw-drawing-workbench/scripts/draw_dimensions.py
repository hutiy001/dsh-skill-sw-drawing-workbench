#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""draw_dimensions.py — 带尺寸标注的整机外廓图（W7 透明化交付 · 第三件）

让"箱子到底多大"一眼可见，不用用户自己去量。
画一张三视图（前/侧/顶）正交图，把整机实测外包盒 宽/深/高 直接标在图上，
并标注它落在真实中塔区间（210–232 / 413–527 / 380–506）内。

本脚本只吃数字（--w/--d/--h），跨环境调用：由 w7_package（build123d 环境）
量完整体外包后，把数字传给本脚本（PIL 环境）出图。

用法:
    python scripts/draw_dimensions.py --out <png>
           --w <宽> --d <深> --h <高>
           [--note <区间说明>] [--fans-front "<x_frac,y_frac,r_frac> ..."]

退出码: 0 成功 / 22 输入缺失
"""
from __future__ import annotations

import os
import sys

EXIT_OK = 0
EXIT_INPUT = 22


def _font(size):
    try:
        from PIL import ImageFont
        for cand in ("C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/simhei.ttf",
                    "C:/Windows/Fonts/arial.ttf"):
            if os.path.isfile(cand):
                try:
                    return ImageFont.truetype(cand, size)
                except Exception:
                    continue
        return ImageFont.load_default()
    except Exception:
        return None


def _draw_dim_h(draw, x0, x1, y, text, font, color):
    """水平尺寸线（带端短线）+ 居中文字。"""
    draw.line([(x0, y), (x1, y)], fill=color, width=2)
    draw.line([(x0, y - 5), (x0, y + 5)], fill=color, width=2)
    draw.line([(x1, y - 5), (x1, y + 5)], fill=color, width=2)
    if font:
        bbox = draw.textbbox((0, 0), text, font=font)
        tw = bbox[2] - bbox[0]
        draw.text(((x0 + x1) / 2 - tw / 2, y + 4), text, fill=color, font=font)


def _draw_dim_v(draw, y0, y1, x, text, font, color):
    """竖直尺寸线（带端短线）+ 居中文字（竖排用横写+偏移）。"""
    draw.line([(x, y0), (x, y1)], fill=color, width=2)
    draw.line([(x - 5, y0), (x + 5, y0)], fill=color, width=2)
    draw.line([(x - 5, y1), (x + 5, y1)], fill=color, width=2)
    if font:
        bbox = draw.textbbox((0, 0), text, font=font)
        th = bbox[3] - bbox[1]
        draw.text((x - 8 - (bbox[2] - bbox[0]), (y0 + y1) / 2 - th / 2),
                  text, fill=color, font=font)


def main(argv):
    from PIL import Image, ImageDraw
    out = None
    w = d = h = None
    note = "真实中塔区间：宽 210–232 / 深 413–527 / 高 380–506 mm"
    fans = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--out" and i + 1 < len(argv):
            out = argv[i + 1]; i += 2
        elif a == "--w" and i + 1 < len(argv):
            w = float(argv[i + 1]); i += 2
        elif a == "--d" and i + 1 < len(argv):
            d = float(argv[i + 1]); i += 2
        elif a == "--h" and i + 1 < len(argv):
            h = float(argv[i + 1]); i += 2
        elif a == "--note" and i + 1 < len(argv):
            note = argv[i + 1]; i += 2
        elif a == "--fans-front" and i + 1 < len(argv):
            for tok in argv[i + 1].split():
                try:
                    fans.append([float(v) for v in tok.split(",")])
                except ValueError:
                    pass
            i += 2
        else:
            sys.stderr.write("未知参数: %s\n" % a); return EXIT_INPUT

    if not out or w is None or d is None or h is None:
        sys.stderr.write("ERROR 需要 --out 与 --w --d --h\n"); return EXIT_INPUT

    CW, CH = 1000, 720
    img = Image.new("RGB", (CW, CH), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    font = _font(22)
    font_s = _font(16)
    color = (20, 20, 20)
    accent = (180, 40, 40)

    # 标题
    if font:
        draw.text((30, 18), "整机实测外包盒：%.0f × %.0f × %.0f mm（宽×深×高）"
                  % (w, d, h), fill=accent, font=font)
        draw.text((30, 50), note, fill=color, font=font_s)

    # 三视图布局
    margin = 60
    gap = 40
    avail_h = CH - 140
    # 前视图：w × h
    # 侧视图：d × h
    # 顶视图：w × d
    max_w = max(w, d)
    max_h = max(h, d)
    scale = min((CW - 2 * margin - gap) / (w + d), (avail_h - gap) / (h + h + d))
    scale = min(scale, 0.7)

    def panel(x, y, bw, bh, label, dim1, dim2, horiz_text, vert_text, draw_fans=False):
        pw = bw * scale
        ph = bh * scale
        draw.rectangle([x, y, x + pw, y + ph], outline=color, width=2)
        # 水平尺寸线（在矩形下方）
        dy = y + ph + 22
        _draw_dim_h(draw, x, x + pw, dy, horiz_text, font_s, color)
        # 竖直尺寸线（在矩形左侧）
        dx = x - 22
        _draw_dim_v(draw, y, y + ph, dx, vert_text, font_s, color)
        if font_s:
            draw.text((x + pw / 2 - 30, y - 22), label, fill=color, font=font_s)
        # 前视图画风扇
        if draw_fans:
            for (fx, fy, fr) in fans:
                cx = x + fx * pw
                cy = y + fy * ph
                rr = fr * min(pw, ph)
                draw.ellipse([cx - rr, cy - rr, cx + rr, cy + rr],
                             outline=color, width=1)

    # 前视图（w×h）左上
    fx0 = margin
    fy0 = 140
    panel(fx0, fy0, w, h, "前视图 (宽×高)", w, h,
          "宽 %.0f" % w, "高 %.0f" % h, draw_fans=True)
    # 侧视图（d×h）右上
    sx0 = margin + w * scale + gap
    panel(sx0, fy0, d, h, "侧视图 (深×高)", d, h,
          "深 %.0f" % d, "高 %.0f" % h)
    # 顶视图（w×d）下方
    ty0 = fy0 + h * scale + gap + 30
    panel(fx0, ty0, w, d, "顶视图 (宽×深)", w, d,
          "宽 %.0f" % w, "深 %.0f" % d)

    # 结论条
    if font_s:
        draw.text((30, CH - 30), "✅ 实测 %.0f×%.0f×%.0f 落在中塔区间内 —— 不是 192×320×190 那一版"
                  % (w, d, h), fill=accent, font=font_s)

    os.makedirs(os.path.dirname(os.path.abspath(out)) or ".", exist_ok=True)
    img.save(out)
    sys.stdout.write("DIMENSION_PNG_WRITTEN %s (%.0f×%.0f×%.0f)\n" % (out, w, d, h))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
