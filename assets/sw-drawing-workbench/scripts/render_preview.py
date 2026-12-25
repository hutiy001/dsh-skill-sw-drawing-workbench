#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
render_preview.py — 把 STL 渲成三视图 PNG，让人（和 Agent）真的看一眼

为什么需要（真机事故，v1.6.9）
------------------------------
6204 轴承被画成两个同心光环，当时全部门禁全绿、报告 PASSED，交付给用户。
用户只用了**一秒钟**就看出不对：轴承不是那个样子。

也就是说：整条流水线里没有任何一步需要"看"。所有门禁读的都是数字，
而"两个环"在数字上是完全自洽的 —— 共轴、无干涉、能相对转动、体积收敛。

这道工序不判对错，它只负责**产出一张能看的图**。判定交给同目录的
verify_structure.py（尺寸兑现）和看图的人/Agent。把"看一眼"变成流程里
必须存在的一步，才是这次事故真正的防复发手段。

为什么不用 SolidWorks 截图
--------------------------
本机宏引擎失效，ShowNamedView2 + SaveBMP 这条老路在 v1.6.3 已整体移除。
这里直接读 STL 离线光栅化：无需 COM、无需 SW 启动、可在自测里跑，
20 万面以内 1-2 秒出图。

用法
----
    python scripts/render_preview.py <assembly.STL> [--out review/preview.png]
                                    [--reference <参考图.png/jpg>]
                                    [--report review/visual.json] [--panel 560]

退出码（90-99 号段归证据生产者）
    0  PREVIEW_OK
    93 PREVIEW_BLANK      （出图了但几乎空白 —— 通常意味着 STL 是空壳）
    94 STL_MISSING        （STL 不存在或读不进）
"""

from __future__ import annotations

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import logio  # noqa: E402

EXIT_OK = 0
EXIT_BLANK = 93
EXIT_STL_MISSING = 94

# 背景与材质：跟随浅色主题。深色字/深色底在这里没意义 —— 交付图和 IDE 主题
# 无关，白底图在 Word / PPT / 聊天窗口里都好看。
BG = (252, 252, 253)
BODY = (96, 124, 160)
EDGE = (44, 60, 82)

# 三个标准视角：等轴测（看整体）、俯视（看滚道/孔位）、正视（看层叠/轴肩）
VIEWS = (
    ("iso", -38.0, 26.0),
    ("top", 0.0, 90.0),
    ("front", 0.0, 0.0),
)


def view_matrix(az_deg: float, el_deg: float):
    import numpy as np

    a, e = np.radians(az_deg), np.radians(el_deg)
    d = np.array([np.cos(e) * np.cos(a), np.cos(e) * np.sin(a), np.sin(e)])
    up = np.array([0.0, 0.0, 1.0])
    if abs(float(np.dot(up, d))) > 0.999:      # 正上方俯视时换一个 up
        up = np.array([0.0, 1.0, 0.0])
    r = np.cross(up, d)
    r /= (np.linalg.norm(r) or 1.0)
    u = np.cross(d, r)
    return np.stack([r, u, d])                  # 行 = 视图 x / y / 深度


def render_panel(tris, mat, size: int):
    """把一个视角光栅化成 PIL 图，返回 (image, ink_ratio)。

    画家算法：按面心深度从远到近叠多边形。几万个三角面足够快，
    对装配体预览的精度要求也够 —— 这里要的不是渲染质量，是"能不能看出
    它长什么样"。
    """
    import numpy as np
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (size, size), BG)
    draw = ImageDraw.Draw(img)

    v = tris.reshape(-1, 3).dot(mat.T)
    v = v.reshape(-1, 3, 3)
    depth = v[:, :, 2].mean(axis=1)

    # 视图内法线（用于平面着色）：屏幕空间叉积，等价于变换后的法线，
    # 但省一次矩阵乘，且天然给出朝向（背面为负）。
    e1 = v[:, 1] - v[:, 0]
    e2 = v[:, 2] - v[:, 0]
    n = np.cross(e1, e2)
    ln = np.linalg.norm(n, axis=1)
    ln[ln == 0] = 1.0
    n = n / ln[:, None]

    light = np.array([-0.35, 0.45, 0.82])
    light = light / np.linalg.norm(light)
    lam = np.clip(n.dot(light), 0.0, 1.0)
    lam = np.abs(lam) * 0.75 + 0.25           # 背面也给底光，避免死黑

    xy = v[:, :, :2]
    lo = xy.reshape(-1, 2).min(axis=0)
    hi = xy.reshape(-1, 2).max(axis=0)
    span = float((hi - lo).max()) or 1.0
    pad = size * 0.08
    k = (size - 2 * pad) / span

    order = np.argsort(depth)                  # 远 -> 近
    for i in order:
        pts = (xy[i] - lo) * k + pad
        shade = float(lam[i])
        col = tuple(int(c * shade) for c in BODY)
        draw.polygon([(float(p[0]), float(p[1])) for p in pts], fill=col,
                     outline=EDGE)
    return img, ink_ratio(img)


def ink_ratio(img) -> float:
    """非背景像素占比。空壳 STL / 全黑图都过不去。"""
    import numpy as np

    a = np.asarray(img.convert("RGB"), dtype=np.int16)
    bg = np.array(BG, dtype=np.int16)
    diff = np.abs(a - bg).sum(axis=2)
    return float((diff > 12).mean())


def load_reference(path: str, height: int):
    from PIL import Image

    im = Image.open(path).convert("RGB")
    w = max(1, int(im.width * height / im.height))
    return im.resize((w, height), Image.LANCZOS)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("stl")
    ap.add_argument("--out", default="")
    ap.add_argument("--reference", default="",
                    help="参考图（真机照片/标准件截图）。给了就拼进同一张图，"
                         "方便一眼对比，而不是靠记忆")
    ap.add_argument("--panel", type=int, default=560)
    ap.add_argument("--report", default="")
    ap.add_argument("--min-ink", type=float, default=0.01,
                    help="非背景像素下限；低于它判 PREVIEW_BLANK")
    args = logio.parse_cli(ap)

    stl = os.path.abspath(args.stl)
    if not os.path.isfile(stl):
        sys.stderr.write("ERROR STL_MISSING: %s\n" % stl)
        return EXIT_STL_MISSING

    try:
        import trimesh
    except ImportError:
        sys.stderr.write("ERROR STL_MISSING: 需要 trimesh\n")
        return EXIT_STL_MISSING
    try:
        mesh = trimesh.load(stl, force="mesh")
    except Exception as exc:
        sys.stderr.write("ERROR STL_MISSING: 读不进 %s (%s)\n" % (stl, exc))
        return EXIT_STL_MISSING

    if args.out:
        out = os.path.abspath(args.out)
    else:
        run_dir = os.path.dirname(os.path.dirname(stl))
        out = os.path.join(run_dir, "review", "preview.png")
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)

    from PIL import Image

    tris = mesh.triangles.astype("float64")
    extent = [round(float(x), 3) for x in (mesh.bounds[1] - mesh.bounds[0])]

    panels = []
    inks = {}
    for name, az, el in VIEWS:
        panel, ink = render_panel(tris, view_matrix(az, el), args.panel)
        panels.append((name, panel))
        inks[name] = round(ink, 4)

    gap = 12
    width = args.panel * len(panels) + gap * (len(panels) + 1)
    ref_img = None
    if args.reference and os.path.isfile(args.reference):
        ref_img = load_reference(args.reference, args.panel)
        width += gap + ref_img.width
    canvas = Image.new("RGB", (width, args.panel + 34), BG)

    x = gap
    from PIL import ImageDraw
    d = ImageDraw.Draw(canvas)
    for name, panel in panels:
        canvas.paste(panel, (x, 30))
        d.text((x + 4, 8), name, fill=(70, 70, 78))
        x += args.panel + gap
    if ref_img is not None:
        canvas.paste(ref_img, (x, 30))
        d.text((x + 4, 8), "reference", fill=(150, 90, 40))

    canvas.save(out)

    worst = min(inks.values())
    ok = worst >= args.min_ink
    status = "PREVIEW_OK" if ok else "PREVIEW_BLANK"
    print("预览图: %s  (%dx%d)" % (out, canvas.width, canvas.height))
    print("视角: %s" % ", ".join("%s ink=%.3f" % (k, v) for k, v in inks.items()))
    print("三角面=%d 包围盒=%s mm" % (len(tris), extent))
    if ref_img is None and args.reference:
        print("参考图未找到，已跳过: %s" % args.reference)
    print("->", status)

    payload = {
        "status": status,
        "image": out,
        "views": [{"name": k, "ink": v} for k, v in sorted(inks.items())],
        "reference": os.path.abspath(args.reference) if ref_img is not None else None,
        "triangles": int(len(tris)),
        "bbox_mm": extent,
        "stl": stl,
    }
    report = args.report or os.path.join(os.path.dirname(out), logio.EVIDENCE_VISUAL)
    os.makedirs(os.path.dirname(os.path.abspath(report)) or ".", exist_ok=True)
    with open(report, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    print("报告: %s" % report)
    return EXIT_OK if ok else EXIT_BLANK


if __name__ == "__main__":
    raise SystemExit(main())
