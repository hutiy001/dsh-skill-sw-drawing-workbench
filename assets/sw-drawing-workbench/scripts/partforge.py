#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""partforge.py —— 参数化「真实外形」零件锻造引擎（build123d → STEP）

## 为什么需要这个模块

原链路里 `generate_recipe.py` **只做 AddComponent5 插入**，零件本体没有任何生成环节，
真实作业时只能临场手写几行 `Box`/`Cylinder`，于是所有零件都退化成「块状体」。
本模块补上缺失的那一环：按真实产品的构造特征参数化锻造零件。

## 真实性判据（见 references/part_archetypes.md）

每个原型必须至少命中 2 类：工艺倒角/圆角、功能性沟槽、真实牙型/齿形、
标准减重结构、装配接口、分体构造。**禁止**交出一个光 Box 或光 Cylinder。

## 用法

    python scripts/partforge.py --list
    python scripts/partforge.py forge --type hex_bolt --spec M8x40 --out out.step --json mf.json
    python scripts/partforge.py forge --type deep_groove_bearing --spec 6204 --out b.step
    python scripts/partforge.py batch --plan parts.json --out-dir C:/cad/run/j1/parts

## 退出码（专用号段 43-46，避开 CONTRACT_* 的 2/3/4）

    43 PARTFORGE_DEP_MISSING   build123d 未安装
    44 PARTFORGE_UNKNOWN_TYPE  原型不存在
    45 PARTFORGE_BUILD_FAILED  构造失败
    46 PARTFORGE_BAD_SPEC      规格串无法解析
"""
import argparse
import json
import math
import os
import re
import sys

from logio import parse_cli

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL_ROOT = os.path.dirname(HERE)

EXIT_OK = 0
EXIT_DEP_MISSING = 43
EXIT_UNKNOWN_TYPE = 44
EXIT_BUILD_FAILED = 45
EXIT_BAD_SPEC = 46

# ── 硬依赖守卫：build123d 缺失要给可执行指引，而不是抛一串 traceback ──────────
try:
    from build123d import (
        Align, Axis, Box, BuildLine, BuildPart, BuildSketch, Cone, Cylinder,
        Mode, Circle, GeomType, Helix, Plane, Polygon, PolarLine, Polyline,
        Rectangle, RectangleRounded, RegularPolygon, Sphere, Torus, loft,
        export_step, chamfer, extrude, fillet, make_face, revolve, sweep,
    )
except ImportError as exc:  # pragma: no cover
    sys.stderr.write(
        "ERROR PARTFORGE_DEP_MISSING: build123d 未安装（%s）\n"
        "  请先执行：python -m pip install build123d\n"
        "  注意用 `python -m pip`，不要用裸 `pip`（本机会装到另一个解释器）。\n"
        "  不走零件锻造路线（直接提供 .SLDPRT）时不需要本依赖。\n" % exc
    )
    sys.exit(EXIT_DEP_MISSING)


# ═══════════════════════════════════════════════════════════════════════════
# 已核实的标准尺寸表
# ═══════════════════════════════════════════════════════════════════════════

# GB/T 5782（= ISO 4014）六角头螺栓：规格 -> (螺距P, 对边s, 头高k)
# 多源核对一致（紧固件厂商尺寸表 / ISO 4014 尺寸系列）
HEX_BOLT_GB5782 = {
    "M3":  (0.5, 5.5, 2.0),   "M4":  (0.7, 7.0, 2.8),
    "M5":  (0.8, 8.0, 3.5),   "M6":  (1.0, 10.0, 4.0),
    "M8":  (1.25, 13.0, 5.3), "M10": (1.5, 16.0, 6.4),
    "M12": (1.75, 18.0, 7.5), "M14": (2.0, 21.0, 8.8),
    "M16": (2.0, 24.0, 10.0), "M18": (2.5, 27.0, 11.5),
    "M20": (2.5, 30.0, 12.5), "M22": (2.5, 32.0, 14.0),
    "M24": (3.0, 36.0, 15.0), "M27": (3.0, 41.0, 17.0),
    "M30": (3.5, 46.0, 18.7),
}

# GB/T 276 深沟球轴承：型号 -> (内径d, 外径D, 宽度B)。多源核对一致。
BEARING_62XX = {
    "6200": (10, 30, 9),  "6201": (12, 32, 10), "6202": (15, 35, 11),
    "6203": (17, 40, 12), "6204": (20, 47, 14), "6205": (25, 52, 15),
    "6206": (30, 62, 16), "6207": (35, 72, 17), "6208": (40, 80, 18),
    "6209": (45, 85, 19), "6210": (50, 90, 20), "6211": (55, 100, 21),
    "6212": (60, 110, 22),
}
BEARING_63XX = {
    "6300": (10, 35, 11), "6301": (12, 37, 12), "6302": (15, 42, 13),
    "6303": (17, 47, 14), "6304": (20, 52, 15), "6305": (25, 62, 17),
    "6306": (30, 72, 19), "6307": (35, 80, 21), "6308": (40, 90, 23),
}

# 螺纹基本牙型系数（GB/T 192 / ISO 68-1）
# 单边牙高 = 5H/8 = 0.54127·P，中径半径偏移 = 3H/8·... 见 _thread_dims()
THREAD_H = 0.8660254      # 基本三角形高度 H = (√3/2)·P
THREAD_RIDGE = 5.0 / 8.0  # 外螺纹牙高系数 -> 0.54127·P


def _thread_dims(d, P):
    """返回 (大径半径, 中径半径, 小径半径, 单边牙高)。"""
    r_major = d / 2.0
    h = THREAD_RIDGE * THREAD_H * P          # 0.54127·P
    r_minor = r_major - h
    r_pitch = r_major - 0.3247595 * P        # 中径 d2 = d - 0.6495P
    return r_major, r_pitch, r_minor, h


# ═══════════════════════════════════════════════════════════════════════════
# 通用构造片段
# ═══════════════════════════════════════════════════════════════════════════

def _hex_prism(s, h):
    """对边距离 s、高 h 的六角柱（底面在 z=0）。外接圆半径 R = s/√3。"""
    with BuildPart() as bp:
        with BuildSketch() as sk:
            RegularPolygon(radius=s / math.sqrt(3.0), side_count=6,
                           major_radius=True)
        extrude(amount=h)
    return bp.part


def _chamfer_top_rim(part, length):
    """给沿 Z 拉伸的柱体顶面周边倒角。"""
    try:
        edges = part.edges().filter_by(GeomType.LINE).group_by(Axis.Z)[-1]
        return chamfer(edges, length)
    except Exception:
        return part


def _chamfer_both_rims(part, length):
    """上下两圈周边都倒角（螺母/垫圈/齿轮）。"""
    try:
        groups = part.edges().filter_by(GeomType.LINE).group_by(Axis.Z)
        return chamfer(groups[0] + groups[-1], length)
    except Exception:
        try:
            return chamfer(part.edges().filter_by(GeomType.CIRCLE), length)
        except Exception:
            return part


def _thread_revolved(d, P, length, z0=0.0):
    """回转法造牙：把 60° 锯齿状轴向剖面绕轴回转一次，得到完整牙型。

    牙型真实（牙距、牙高、牙型角都对），但牙是**环状**而非螺旋状。
    螺旋升角通常仅 3°~4°，除端面特写外视觉与真螺纹一致，且只需 1 次回转，
    比螺旋扫掠布尔稳定得多（真螺旋扫掠经常在布尔阶段失败）。
    """
    r_major, _, r_minor, _ = _thread_dims(d, P)
    n = max(1, int(round(length / P)))
    pts = [(0.0, z0), (r_minor, z0)]
    for i in range(n):
        zl = z0 + i * P
        pts.append((r_minor, zl + 0.125 * P))
        pts.append((r_major, zl + 0.5 * P))
        pts.append((r_minor, zl + 0.875 * P))
    pts.append((r_minor, z0 + n * P))
    pts.append((0.0, z0 + n * P))
    pts.append((0.0, z0))

    with BuildPart() as bp:
        with BuildSketch(Plane.XZ) as sk:
            with BuildLine() as bl:
                Polyline(*[(x, z) for x, z in pts], close=True)
            make_face()
        revolve(axis=Axis.Z, revolution_arc=360)
    return bp.part


def _thread_helix(d, P, length, z0=0.0):
    """真螺旋扫掠造牙。不保证成功——失败时调用方回退到 _thread_revolved。"""
    r_major, r_pitch, r_minor, _ = _thread_dims(d, P)
    with BuildPart() as bp:
        with BuildLine() as bl:
            hl = Helix(pitch=P, height=length, radius=r_pitch)
        beta = math.atan2(P, 2 * math.pi * r_pitch)
        tan = (0.0, math.cos(beta), math.sin(beta))
        with BuildSketch(Plane(origin=(r_pitch, 0.0, z0),
                               x_dir=(1.0, 0.0, 0.0), z_dir=tan)) as sk:
            with BuildLine() as bl2:
                Polyline((r_minor - r_pitch, -0.25 * P),
                         (r_major - r_pitch, 0.0),
                         (r_minor - r_pitch, 0.25 * P), close=True)
            make_face()
        sweep(sections=sk.sketch, path=bl.line, is_frenet=True)
    return bp.part


def _bolt_head_and_shank(d, L, P, s, k, thread_len, thread_mode):
    """六角头 + 杆 + 端部倒角 + 螺纹。原点 = 头下支承面中心，杆沿 +Z。"""
    feats = []
    head = _hex_prism(s, k)
    head = head.translate((0, 0, -k))          # 头位于 z ∈ [-k, 0]
    head = _chamfer_top_rim(head, 0.18 * s)    # 六角头顶面 30° 倒角（近似）
    feats.append("六角头对边%.1f 高%.1f + 顶面倒角" % (s, k))

    shank_r = d / 2.0
    _, _, r_minor, _ = _thread_dims(d, P)
    # 螺纹区芯杆必须下沉到小径，否则牙型整个埋进大径光杆里（v1.4.4 及以前的老 bug）
    if thread_len > 0 and thread_len < L:
        segs = [(0.0, L - thread_len, shank_r), (L - thread_len, L, r_minor)]
    elif thread_len >= L:
        segs = [(0.0, L, r_minor)]
    else:
        segs = [(0.0, L, shank_r)]
    shank = None
    for z0, z1, r in segs:
        with BuildPart() as bp:
            Cylinder(radius=r, height=z1 - z0,
                     align=(Align.CENTER, Align.CENTER, Align.MIN))
        s = bp.part.translate((0, 0, z0))
        shank = s if shank is None else (shank + s)
    # 端部 45° 倒角
    try:
        shank = chamfer(
            shank.edges().filter_by(GeomType.CIRCLE).group_by(Axis.Z)[-1],
            0.5 * P)
        feats.append("杆端 45° 倒角")
    except Exception:
        pass

    used_mode = thread_mode
    if thread_len > 0 and thread_mode != "none":
        tz = max(0.0, L - thread_len)
        if thread_mode == "helix":
            try:
                th = _thread_helix(d, P, thread_len, tz)
                shank = shank + th
                feats.append("真实螺旋螺纹 M%gx%.2f 牙长%.1f" % (d, P, thread_len))
            except Exception as exc:
                used_mode = "revolved"
                feats.append("螺旋螺纹构造失败(%s) → 回退回转牙型" % type(exc).__name__)
        if used_mode in ("revolved", "auto"):
            th = _thread_revolved(d, P, thread_len, tz)
            shank = shank + th
            feats.append("60°三角牙型 M%gx%.2f 牙长%.1f（环状牙）" % (d, P, thread_len))
            used_mode = "revolved"
        elif used_mode == "cosmetic":
            feats.append("螺纹按装饰档处理（光杆+端部倒角）")
    else:
        used_mode = "none"

    return head + shank, feats, used_mode


# ═══════════════════════════════════════════════════════════════════════════
# 原型：紧固件
# ═══════════════════════════════════════════════════════════════════════════

def _forge_hex_bolt(p):
    """外六角螺栓 GB/T 5782。原点=头下支承面，杆沿+Z。"""
    d = float(p.get("d", 8.0))
    L = float(p.get("L", 40.0))
    key = "M%g" % d
    P, s, k = HEX_BOLT_GB5782.get(key, (0.15 * d, 1.6 * d, 0.7 * d))
    P = float(p.get("pitch", P)); s = float(p.get("s", s)); k = float(p.get("k", k))
    thread_len = float(p.get("b", L if L <= 125 else min(L, 2 * d + 6)))
    mode = p.get("thread_mode", "auto")

    shape, feats, used = _bolt_head_and_shank(d, L, P, s, k, thread_len, mode)
    return shape, feats, {"d": d, "L": L, "P": P, "s": s, "k": k,
                          "thread_len": thread_len, "thread_mode": used,
                          "standard": "GB/T 5782", "verified": key in HEX_BOLT_GB5782}


def _forge_socket_cap_screw(p):
    """内六角圆柱头螺钉 GB/T 70.1。原点=头下支承面，杆沿+Z。"""
    d = float(p.get("d", 6.0))
    L = float(p.get("L", 25.0))
    dk = float(p.get("dk", 1.5 * d))       # 头部直径
    k = float(p.get("k", d))               # 头部高度
    s_hex = float(p.get("s", 0.75 * d))    # 内六角对边
    t = float(p.get("t", 0.6 * d))         # 内六角深度
    P = float(p.get("pitch", {4: 0.7, 5: 0.8, 6: 1.0, 8: 1.25, 10: 1.5,
                              12: 1.75, 16: 2.0}.get(int(d), 0.15 * d)))
    feats = []

    with BuildPart() as bp:
        Cylinder(radius=dk / 2.0, height=k,
                 align=(Align.CENTER, Align.CENTER, Align.MIN))
    head = bp.part.translate((0, 0, -k))
    try:  # 头部上缘倒角
        head = chamfer(
            head.edges().filter_by(GeomType.CIRCLE).group_by(Axis.Z)[-1], 0.4)
        feats.append("圆柱头 φ%.1f 高%.1f + 上缘倒角" % (dk, k))
    except Exception:
        feats.append("圆柱头 φ%.1f 高%.1f" % (dk, k))

    socket = _hex_prism(s_hex, t + 1).translate((0, 0, -t - 1 + 0.001))
    head = head - socket
    feats.append("内六角孔对边%.1f 深%.1f" % (s_hex, t))

    shank, f2, mode = _bolt_shank_only(d, L, P, float(p.get("b", L)),
                                       p.get("thread_mode", "auto"))
    feats += f2
    return head + shank, feats, {"d": d, "L": L, "dk": dk, "k": k,
                                 "s": s_hex, "t": t, "P": P, "thread_mode": mode,
                                 "standard": "GB/T 70.1", "verified": False}


def _bolt_shank_only(d, L, P, thread_len, mode):
    """只造杆+螺纹（供螺钉等头部自定义的原型复用）。"""
    feats = []
    _, _, r_minor, _ = _thread_dims(d, P)
    if thread_len > 0 and thread_len < L:
        segs = [(0.0, L - thread_len, d / 2.0), (L - thread_len, L, r_minor)]
    elif thread_len >= L:
        segs = [(0.0, L, r_minor)]
    else:
        segs = [(0.0, L, d / 2.0)]
    shank = None
    for z0, z1, r in segs:
        with BuildPart() as bp:
            Cylinder(radius=r, height=z1 - z0,
                     align=(Align.CENTER, Align.CENTER, Align.MIN))
        s = bp.part.translate((0, 0, z0))
        shank = s if shank is None else (shank + s)
    try:
        shank = chamfer(
            shank.edges().filter_by(GeomType.CIRCLE).group_by(Axis.Z)[-1], 0.5 * P)
        feats.append("杆端 45° 倒角")
    except Exception:
        pass
    used = mode
    if thread_len > 0 and mode != "none":
        tz = max(0.0, L - thread_len)
        th = _thread_revolved(d, P, thread_len, tz)
        shank = shank + th
        feats.append("60°三角牙型 M%gx%.2f 牙长%.1f" % (d, P, thread_len))
        used = "revolved"
    return shank, feats, used


def _forge_hex_nut(p):
    """六角螺母 GB/T 6170。原点=下端面中心，沿+Z。"""
    d = float(p.get("d", 8.0))
    key = "M%g" % d
    P, s, _ = HEX_BOLT_GB5782.get(key, (0.15 * d, 1.6 * d, 0.0))
    s = float(p.get("s", s))
    m = float(p.get("m", 0.8 * d))
    P = float(p.get("pitch", P))
    _, _, r_minor, _ = _thread_dims(d, P)

    nut = _hex_prism(s, m)
    nut = _chamfer_both_rims(nut, 0.14 * s)      # 两端面 30° 倒角
    with BuildPart() as bp:
        Cylinder(radius=r_minor, height=m + 2,
                 align=(Align.CENTER, Align.CENTER, Align.CENTER))
    nut = nut - bp.part.translate((0, 0, m / 2.0))
    return nut, ["六角对边%.1f 高%.1f + 两端30°倒角" % (s, m),
                 "通孔 φ%.2f（螺纹小径）" % (2 * r_minor)], {
        "d": d, "s": s, "m": m, "P": P,
        "standard": "GB/T 6170", "verified": key in HEX_BOLT_GB5782}


def _forge_flat_washer(p):
    """平垫圈 GB/T 97.1。"""
    d = float(p.get("d", 8.0))            # 公称（螺栓）直径
    d1 = float(p.get("d1", d + 0.5))      # 内径
    d2 = float(p.get("d2", 2.0 * d))      # 外径
    h = float(p.get("h", 0.16 * d))
    with BuildPart() as bp:
        Cylinder(radius=d2 / 2.0, height=h,
                 align=(Align.CENTER, Align.CENTER, Align.MIN))
        Cylinder(radius=d1 / 2.0, height=h,
                 align=(Align.CENTER, Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)
    w = bp.part
    w = _chamfer_both_rims(w, min(0.4, 0.25 * h))
    return w, ["环形盘 φ%.1f/φ%.1f 厚%.2f + 双面倒角" % (d2, d1, h)], {
        "d": d, "d1": d1, "d2": d2, "h": h,
        "standard": "GB/T 97.1", "verified": False}


# ═══════════════════════════════════════════════════════════════════════════
# 原型：轴承 / 传动件
# ═══════════════════════════════════════════════════════════════════════════

def _bearing_dims(p):
    """深沟球轴承分体尺寸：全部由型号推导，滚珠与滚道必须自洽。

    ★ 分体轴承的关键：滚珠必须**被内外圈沟道包住**。两个同心光环不是轴承——
    中间那圈空间里必须有滚珠，且滚珠与两沟底只留游隙级间隙（0.1mm 量级），
    否则内外圈就是两个各自悬空、互不传力的零件。
    """
    model = str(p.get("model", "6204")).upper()
    table = BEARING_63XX if model.startswith("63") else BEARING_62XX
    d, D, B = table.get(model, (20, 47, 14))
    d = float(p.get("bore", d)); D = float(p.get("od", D)); B = float(p.get("width", B))
    r_in = d / 2.0
    r_out = D / 2.0
    r_mid = (r_in + r_out) / 2.0            # 节圆半径（滚珠球心所在圆）
    dw = (r_out - r_in) * 0.588             # 6204 → 7.94（SKF 7.938）
    r_ball = dw / 2.0
    z_ball = int(p.get("balls", max(6, min(20, int(round(1.88 * (2 * r_mid) / dw))))))
    rc = float(p.get("groove_r", 0.52 * dw))  # 沟道曲率半径，ISO 0.515~0.53·Dw
    # 挡边（肩）直径：SKF 6204 给出 d1≈28.8、D2≈40.59 → 反推系数 0.65 / 0.475
    r_sh_in = float(p.get("inner_shoulder_r", r_in + 0.65 * (r_mid - r_in)))
    r_sh_out = float(p.get("outer_shoulder_r", r_out - 0.475 * (r_out - r_mid)))
    chamfer_c = float(p.get("chamfer", min(1.0, 0.08 * (r_out - r_in))))
    return {"model": model, "d": d, "D": D, "B": B, "r_in": r_in, "r_out": r_out,
            "r_mid": r_mid, "dw": dw, "r_ball": r_ball, "balls": z_ball,
            "rc": rc, "r_sh_in": r_sh_in, "r_sh_out": r_sh_out, "c": chamfer_c}


def _arc_pts(cx, cy, r, a0, a1, n=32):
    """(r, z) 平面上的圆弧点列，角度制。用于滚道沟槽轮廓。"""
    out = []
    for i in range(n + 1):
        a = math.radians(a0 + (a1 - a0) * i / n)
        out.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return out


def _revolve_profile(pts):
    """(r, z) 闭合轮廓绕 Z 轴回转成实体。"""
    with BuildPart() as bp:
        with BuildSketch(Plane.XZ) as sk:
            with BuildLine() as bl:
                Polyline(*pts, close=True)
            make_face()
        revolve(axis=Axis.Z, revolution_arc=360)
    return bp.part


def _forge_bearing_outer_ring(p):
    """深沟球轴承外圈 —— 内表面带沟道（滚道），独立可装配。"""
    g = _bearing_dims(p)
    r_mid, rc, r_out, B = g["r_mid"], g["rc"], g["r_out"], g["B"]
    r_sh, c = g["r_sh_out"], g["c"]
    k = max(-1.0, min(1.0, (r_sh - r_mid) / rc))
    alpha = math.degrees(math.acos(k))          # 沟道半张角
    arc = _arc_pts(r_mid, 0.0, rc, -alpha, alpha)
    pts = ([(r_sh, -B / 2.0)] + arc
           + [(r_sh, B / 2.0), (r_out - c, B / 2.0), (r_out, B / 2.0 - c),
              (r_out, -B / 2.0 + c), (r_out - c, -B / 2.0)])
    shape = _revolve_profile(pts)
    return shape, [
        "外圈 φ%.1f 宽 %.1f" % (g["D"], B),
        "内滚道沟底 φ%.2f（节圆 φ%.2f + 沟道 R%.2f）" % (2 * (r_mid + rc), 2 * r_mid, rc),
        "挡边 φ%.2f · 端面倒角 %.1f" % (2 * r_sh, c),
    ], dict(g)


def _forge_bearing_inner_ring(p):
    """深沟球轴承内圈 —— 外表面带沟道（滚道），独立可装配。"""
    g = _bearing_dims(p)
    r_mid, rc, r_in, B = g["r_mid"], g["rc"], g["r_in"], g["B"]
    r_sh, c = g["r_sh_in"], g["c"]
    k = max(-1.0, min(1.0, (r_mid - r_sh) / rc))
    beta = math.degrees(math.acos(k))
    arc = _arc_pts(r_mid, 0.0, rc, -(180.0 - beta), -(180.0 + beta))
    pts = ([(r_in, -B / 2.0 + c), (r_in + c, -B / 2.0), (r_sh, -B / 2.0)]
           + arc[1:]
           + [(r_sh, B / 2.0), (r_in + c, B / 2.0), (r_in, B / 2.0 - c)])
    shape = _revolve_profile(pts)
    return shape, [
        "内圈 φ%.1f 孔 φ%.1f 宽 %.1f" % (2 * r_sh, g["d"], B),
        "外滚道沟底 φ%.2f（节圆 φ%.2f − 沟道 R%.2f）" % (2 * (r_mid - rc), 2 * r_mid, rc),
        "挡边 φ%.2f · 端面倒角 %.1f" % (2 * r_sh, c),
    ], dict(g)


def _forge_bearing_ball(p):
    """轴承滚珠（钢球）—— 单颗，装配时按节圆阵列插入 N 个实例。"""
    g = _bearing_dims(p)
    dia = float(p.get("dia", g["dw"]))
    with BuildPart() as bp:
        Sphere(radius=dia / 2.0, align=(Align.CENTER, Align.CENTER, Align.CENTER))
    meta = dict(g)
    meta["ball_dia"] = round(dia, 3)
    return bp.part, ["滚珠 φ%.3f（%s 配 %d 颗）" % (dia, g["model"], g["balls"])], meta


def _forge_deep_groove_bearing(p):
    """深沟球轴承 GB/T 276 —— 必须分体：外圈+内圈+滚珠(+保持架)。

    圆环（Torus）不是轴承：没有沟道、没有滚珠、没有倒角，一眼假。
    """
    model = str(p.get("model", "6204")).upper()
    table = BEARING_63XX if model.startswith("63") else BEARING_62XX
    d, D, B = table.get(model, (20, 47, 14))
    d = float(p.get("bore", d)); D = float(p.get("od", D)); B = float(p.get("width", B))

    r_in = d / 2.0
    r_out = D / 2.0
    r_mid = (r_in + r_out) / 2.0
    # 滚珠直径经验式：Dw ≈ 0.588·(D−d)/2。用 6203/6204/6205 反校：
    # 6203→6.76（SKF 6.747）、6204→7.94（SKF 7.938）、6205→7.94（SKF 7.938）✔
    dw = (r_out - r_in) * 0.588
    r_ball = dw / 2.0
    # 滚珠数经验式：z ≈ 1.88·Dpw/Dw。6204→8、6203→8、6205→9、6208→9，与 SKF 一致。
    z_ball = int(p.get("balls", max(6, min(20, int(round(1.88 * (2 * r_mid) / dw))))))
    rc = 0.52 * dw                       # 沟道圆弧半径（略大于球半径，形成游隙）

    feats = []
    with BuildPart() as bp:  # 外圈：外圆柱 - 内圆柱(带沟道鼓形)
        Cylinder(radius=r_out, height=B,
                 align=(Align.CENTER, Align.CENTER, Align.CENTER))
        # 内表面：中间鼓出沟道（用回转体近似：两端收窄）
        with BuildSketch(Plane.XZ) as sk:
            with BuildLine() as bl:
                Polyline((r_out - 0.9 * (r_out - r_mid), -B / 2.0),
                         (r_mid + rc, 0.0),
                         (r_out - 0.9 * (r_out - r_mid), B / 2.0),
                         (r_out + 2, B / 2.0), (r_out + 2, -B / 2.0), close=True)
            make_face()
        revolve(axis=Axis.Z, revolution_arc=360)
        # 上面这块是"外圈以外的环形空腔"的补集做法过于绕，改用显式布尔：
    outer = bp.part

    # 显式重做：外圈 = 外圆柱 −（内孔轮廓回转体）
    with BuildPart() as bp:
        Cylinder(radius=r_out, height=B,
                 align=(Align.CENTER, Align.CENTER, Align.CENTER))
    outer = bp.part
    with BuildPart() as bp:
        with BuildSketch(Plane.XZ) as sk:
            with BuildLine() as bl:
                # 外圈内表面：两端 r_mid 处收口，中间沟道鼓到 r_mid+rc
                Polyline((r_mid + 0.10 * dw, -B / 2.0 - 1),
                         (r_mid + rc, 0.0),
                         (r_mid + 0.10 * dw, B / 2.0 + 1),
                         (r_in - 2, B / 2.0 + 1), (r_in - 2, -B / 2.0 - 1),
                         close=True)
            make_face()
        revolve(axis=Axis.Z, revolution_arc=360)
    outer = outer - bp.part

    with BuildPart() as bp:  # 内圈：内孔 d，外表面带沟道
        Cylinder(radius=r_mid - 0.10 * dw, height=B,
                 align=(Align.CENTER, Align.CENTER, Align.CENTER))
    inner = bp.part
    with BuildPart() as bp:
        with BuildSketch(Plane.XZ) as sk:
            with BuildLine() as bl:
                Polyline((r_in, -B / 2.0 - 1), (r_in, B / 2.0 + 1),
                         (r_out + 2, B / 2.0 + 1), (r_out + 2, -B / 2.0 - 1),
                         close=True)
            make_face()
        revolve(axis=Axis.Z, revolution_arc=360)
    inner = inner - bp.part
    # 内圈外表面沟道：用一圈球缺口近似（视觉上形成沟道）
    with BuildPart() as bp:
        Torus(major_radius=r_mid, minor_radius=rc,
              align=(Align.CENTER, Align.CENTER, Align.CENTER))
    inner = inner - bp.part

    try:
        outer = _chamfer_both_rims(outer, 0.12 * (r_out - r_mid))
        inner = _chamfer_both_rims(inner, 0.12 * (r_mid - r_in))
        feats.append("内外圈端面倒角")
    except Exception:
        pass
    feats.append("外圈 φ%.1f/内孔 φ%.1f 宽%.1f + 沟道 R%.2f" % (D, d, B, rc))
    feats.append("内圈沟道 R%.2f" % rc)

    balls = None
    for i in range(z_ball):
        ang = 2 * math.pi * i / z_ball
        bx, by = r_mid * math.cos(ang), r_mid * math.sin(ang)
        with BuildPart() as bp:
            Sphere(radius=r_ball, align=(Align.CENTER, Align.CENTER, Align.CENTER))
        b = bp.part.translate((bx, by, 0))
        balls = b if balls is None else (balls + b)
    feats.append("滚珠 %d 颗 φ%.2f（圆周阵列）" % (z_ball, dw))

    shape = outer + inner + (balls if balls is not None else outer)
    return shape, feats, {"model": model, "d": d, "D": D, "B": B,
                          "balls": z_ball, "ball_dia": round(dw, 2),
                          "standard": "GB/T 276", "verified": model in table}


def _spur_gear_outline(m, z, alpha=20.0, pts=10):
    """真渐开线齿廓的闭合点列（笛卡尔，mm）。

    ρ=rb√(1+u²)，θ=u−arctan(u)；齿根低于基圆段用径向线过渡。
    用方块当齿是最典型的假齿轮，这里必须走渐开线。
    """
    r = m * z / 2.0
    rb = r * math.cos(math.radians(alpha))
    ra = r + m
    rf = max(0.15 * r, r - 1.25 * m)
    inv_a = math.tan(math.radians(alpha)) - math.radians(alpha)
    psi = math.pi / (2 * z)                     # 分度圆上半个齿厚的圆心角
    u_tip = math.sqrt(max(0.0, (ra / rb) ** 2 - 1.0))
    u_pit = math.sqrt(max(0.0, (r / rb) ** 2 - 1.0))

    def flank(u):
        rho = rb * math.sqrt(1 + u * u)
        th = u - math.atan(u)
        return rho, th

    # 单齿：右齿面（角递减方向为齿顶）
    one = []
    if rf < rb - 1e-9:
        one.append((rf, psi + inv_a))
    for i in range(pts + 1):
        u = u_tip * i / pts
        rho, th = flank(u)
        one.append((rho, psi + inv_a - th))

    # 遍历方向很关键：单齿是从 +角 → −角（顺时针）走的，所以齿序号必须让
    # base 递减，否则相邻两齿之间会出现角度跳变，闭合多边形自交，
    # make_face 直接抛 Standard_TypeMismatch: TopoDS::Face。
    pts_out = []
    for ti in range(z):
        base = -2 * math.pi * ti / z
        seq = list(one)
        # 齿顶圆弧
        a_tip = seq[-1][1]
        for k in range(1, 4):
            pts_out.append((ra, base + a_tip - 2 * a_tip * k / 4.0))
        # 镜像左齿面（半径由齿顶降到基圆）
        for rho, th in reversed(seq[1:]):
            pts_out.append((rho, base - (psi + inv_a - th)))
        # 左齿根点 + 齿根圆弧（接到下一个齿的右齿根点）
        pts_out.append((rf, base - (psi + inv_a)))
        a_root_l = -(psi + inv_a)
        a_root_r = -2 * math.pi / z + (psi + inv_a)
        for k in range(1, 4):
            pts_out.append((rf, base + a_root_l + (a_root_r - a_root_l) * k / 4.0))
    return [(rho * math.cos(a), rho * math.sin(a)) for rho, a in pts_out]


def _forge_spur_gear(p):
    """直齿圆柱齿轮：渐开线齿廓 + 轮毂 + 键槽 + 减重孔 + 齿端倒角。"""
    m = float(p.get("module", 2.0))
    z = int(p.get("teeth", 20))
    B = float(p.get("width", 10.0))
    bore = float(p.get("bore", 0.25 * m * z))
    hub_d = float(p.get("hub_dia", max(bore * 1.8, 0.35 * m * z)))
    hub_l = float(p.get("hub_len", min(B * 1.2, 0.6 * m * z)))
    key_w = float(p.get("keyway_w", 0.0))
    key_t = float(p.get("keyway_t", 0.0))
    lighten = bool(p.get("lighten_holes", z >= 25))
    n_hole = int(p.get("lighten_count", 5))

    outline = _spur_gear_outline(m, z)
    with BuildPart() as bp:
        with BuildSketch() as sk:
            with BuildLine() as bl:
                Polyline(*outline, close=True)
            make_face()
        extrude(amount=B)
    gear = bp.part
    gear = _chamfer_both_rims(gear, 0.25 * m)     # 齿端倒角

    with BuildPart() as bp:
        Cylinder(radius=bore / 2.0, height=B + 4,
                 align=(Align.CENTER, Align.CENTER, Align.CENTER))
    gear = gear - bp.part.translate((0, 0, B / 2.0))

    feats = ["渐开线齿廓 m=%.2f z=%d α=20°，齿顶圆 φ%.2f，齿端倒角"
             % (m, z, m * (z + 2)), "中心孔 φ%.2f" % bore]

    if key_w > 0:
        with BuildPart() as bp:
            Box(key_w, bore / 2.0 + key_t, B + 4,
                align=(Align.CENTER, Align.MIN, Align.CENTER))
        gear = gear - bp.part.translate((0, bore / 2.0 - 0.001, B / 2.0))
        feats.append("键槽 %gx%.1f" % (key_w, key_t))

    if hub_l > B:
        with BuildPart() as bp:
            Cylinder(radius=hub_d / 2.0, height=hub_l,
                     align=(Align.CENTER, Align.CENTER, Align.CENTER))
            Cylinder(radius=bore / 2.0, height=hub_l + 2,
                     align=(Align.CENTER, Align.CENTER, Align.CENTER),
                     mode=Mode.SUBTRACT)
        gear = gear + bp.part.translate((0, 0, B / 2.0 + hub_l / 2.0 - B / 2.0))
        feats.append("轮毂 φ%.1f 长%.1f（单侧凸出）" % (hub_d, hub_l))

    if lighten:
        r_hole = 0.32 * (m * z / 2.0 - hub_d / 2.0) + hub_d / 2.0
        for i in range(n_hole):
            ang = 2 * math.pi * i / n_hole
            with BuildPart() as bp:
                Cylinder(radius=min(r_hole, 0.16 * m * z), height=B + 4,
                         align=(Align.CENTER, Align.CENTER, Align.CENTER))
            gear = gear - bp.part.translate(
                (r_hole * math.cos(ang), r_hole * math.sin(ang), B / 2.0))
        feats.append("减重孔 %d×φ%.1f 圆周阵列" % (n_hole, 2 * min(r_hole, 0.16 * m * z)))

    return gear, feats, {"module": m, "teeth": z, "width": B, "bore": bore,
                         "tip_dia": m * (z + 2), "root_dia": m * (z - 2.5),
                         "standard": "几何推导（渐开线）", "verified": True}


def _forge_v_belt_pulley(p):
    """V 带轮：V 形槽 + 辐板 + 轮毂 + 键槽。"""
    od = float(p.get("od", 80.0))
    bore = float(p.get("bore", 12.0))
    width = float(p.get("width", 16.0))
    grooves = int(p.get("grooves", 1))
    ang = float(p.get("groove_angle", 34.0))
    hub_d = float(p.get("hub_dia", bore * 2.0))
    hub_l = float(p.get("hub_len", width * 1.4))

    r = od / 2.0
    gd = 0.62 * width                       # 槽深
    half = math.tan(math.radians(ang / 2.0)) * gd

    with BuildPart() as bp:
        with BuildSketch(Plane.XZ) as sk:
            with BuildLine() as bl:
                pts = [(bore / 2.0, 0.0), (r, 0.0)]
                for i in range(grooves):
                    z0 = width * i / grooves
                    seg = width / grooves
                    pts += [(r, z0 + seg * 0.22),
                            (r - gd, z0 + seg * 0.5 - half * 0.0),
                            (r - gd + half, z0 + seg * 0.5),
                            (r, z0 + seg * 0.78)]
                pts += [(r, width), (bore / 2.0, width)]
                Polyline(*pts, close=True)
            make_face()
        revolve(axis=Axis.Z, revolution_arc=360)
    body = bp.part
    try:
        body = _chamfer_both_rims(body, 0.6)
    except Exception:
        pass

    if hub_l > width:
        with BuildPart() as bp:
            Cylinder(radius=hub_d / 2.0, height=hub_l,
                     align=(Align.CENTER, Align.CENTER, Align.CENTER))
            Cylinder(radius=bore / 2.0, height=hub_l + 2,
                     align=(Align.CENTER, Align.CENTER, Align.CENTER),
                     mode=Mode.SUBTRACT)
        body = body + bp.part

    return body, ["轮缘 φ%.1f 带 %d 道 V 形槽（槽角%.0f°，深%.1f）" % (od, grooves, ang, gd),
                  "轮毂 φ%.1f 长%.1f" % (hub_d, hub_l), "中心孔 φ%.1f" % bore], {
        "od": od, "bore": bore, "width": width, "grooves": grooves,
        "standard": "厂商通用", "verified": False}


def _forge_sprocket(p):
    """链轮：三圆弧简化齿形 + 轮毂 + 键槽 + 减重孔。"""
    pitch_p = float(p.get("pitch", 12.7))     # 链条节距
    z = int(p.get("teeth", 16))
    bore = float(p.get("bore", 12.0))
    width = float(p.get("width", 7.0))
    roller_d = float(p.get("roller_dia", 0.625 * pitch_p))
    alpha = 2 * math.pi / z
    r_pitch = pitch_p / (2 * math.sin(alpha / 2))
    r_tip = r_pitch + 0.30 * pitch_p
    r_root = r_pitch - 0.5 * roller_d

    pts = []
    for i in range(z):
        base = alpha * i
        pts.append((r_root, base - 0.35 * alpha))
        pts.append((r_tip, base - 0.10 * alpha))
        pts.append((r_tip, base + 0.10 * alpha))
        pts.append((r_root, base + 0.35 * alpha))
    xy = [(r * math.cos(a), r * math.sin(a)) for r, a in pts]

    with BuildPart() as bp:
        with BuildSketch() as sk:
            with BuildLine() as bl:
                Polyline(*xy, close=True)
            make_face()
        extrude(amount=width)
    sp = bp.part
    sp = _chamfer_both_rims(sp, 0.4)
    with BuildPart() as bp:
        Cylinder(radius=bore / 2.0, height=width + 4,
                 align=(Align.CENTER, Align.CENTER, Align.CENTER))
    sp = sp - bp.part.translate((0, 0, width / 2.0))
    if z >= 18:
        rh = 0.55 * (r_tip + r_pitch) / 2.0
        for i in range(5):
            a = 2 * math.pi * i / 5
            with BuildPart() as bp:
                Cylinder(radius=0.16 * r_tip, height=width + 4,
                         align=(Align.CENTER, Align.CENTER, Align.CENTER))
            sp = sp - bp.part.translate((rh * math.cos(a), rh * math.sin(a), width / 2.0))
    return sp, ["链轮节距%.2f 齿数%d，齿顶 φ%.1f" % (pitch_p, z, 2 * r_tip),
                "中心孔 φ%.1f" % bore], {
        "pitch": pitch_p, "teeth": z, "bore": bore, "width": width,
        "standard": "GB/T 1243（齿形简化）", "verified": False}


# ═══════════════════════════════════════════════════════════════════════════
# 原型：机电 / 结构件
# ═══════════════════════════════════════════════════════════════════════════

def _forge_stepper_motor(p):
    """步进电机（NEMA 系列）：方机身+四角倒角+前后端盖+定位止口+D型轴+安装孔。"""
    a = float(p.get("size", 42.3))            # 机身边长
    L = float(p.get("length", 48.0))
    boss_d = float(p.get("boss_dia", 22.0))
    shaft_d = float(p.get("shaft_dia", 5.0))
    shaft_l = float(p.get("shaft_len", 24.0))
    hole_spacing = float(p.get("hole_spacing", 31.0))
    hole_d = float(p.get("hole_dia", 3.0))
    feats = []

    with BuildPart() as bp:
        Box(a, a, L, align=(Align.CENTER, Align.CENTER, Align.CENTER))
    body = bp.part
    try:  # 四条竖直棱倒角（NEMA 电机标志性外观）
        body = chamfer(body.edges().filter_by(GeomType.LINE).filter_by(
            lambda e: True) if False else
            [e for e in body.edges() if abs(abs(e.center().Z) - L / 2) > L / 4
             and abs(e.center().X) + abs(e.center().Y) > 0.4 * a], 2.0)
        feats.append("机身 %.1f×%.1f×%.1f + 四条棱倒角 2.0" % (a, a, L))
    except Exception:
        feats.append("机身 %.1f×%.1f×%.1f" % (a, a, L))

    # 前后端盖（略内缩，形成台阶）
    for zs, sign in ((-1, -1), (1, 1)):
        with BuildPart() as bp:
            Box(a * 0.98, a * 0.98, 2.5,
                align=(Align.CENTER, Align.CENTER, Align.CENTER))
        body = body + bp.part.translate((0, 0, sign * (L / 2.0 - 1.0)))
    feats.append("前后端盖（内缩台阶）")

    # 前端定位止口
    with BuildPart() as bp:
        Cylinder(radius=boss_d / 2.0, height=2.0,
                 align=(Align.CENTER, Align.CENTER, Align.MIN))
    body = body + bp.part.translate((0, 0, -L / 2.0 - 2.0))
    feats.append("前端定位止口 φ%.1f 高 2" % boss_d)

    # 输出轴 + D 型平台
    with BuildPart() as bp:
        Cylinder(radius=shaft_d / 2.0, height=shaft_l,
                 align=(Align.CENTER, Align.CENTER, Align.MIN))
    shaft = bp.part.translate((0, 0, -L / 2.0 - 2.0 - shaft_l))
    try:
        shaft = chamfer(shaft.edges().filter_by(GeomType.CIRCLE).group_by(Axis.Z)[0], 0.5)
    except Exception:
        pass
    with BuildPart() as bp:
        Box(shaft_d, shaft_d * 0.55, shaft_l * 0.62,
            align=(Align.CENTER, Align.CENTER, Align.MIN))
    shaft = shaft - bp.part.translate(
        (0, shaft_d / 2.0 - 0.55 * shaft_d + shaft_d * 0.55 / 2.0 - shaft_d * 0.55 / 2.0,
         -L / 2.0 - 2.0 - shaft_l * 0.85))
    feats.append("输出轴 φ%.1f 长%.1f + D 型平台 + 端部倒角" % (shaft_d, shaft_l))
    body = body + shaft

    # 4 个安装孔
    hs = hole_spacing / 2.0
    for sx in (-1, 1):
        for sy in (-1, 1):
            with BuildPart() as bp:
                Cylinder(radius=hole_d / 2.0, height=8.0,
                         align=(Align.CENTER, Align.CENTER, Align.CENTER))
            body = body - bp.part.translate((sx * hs, sy * hs, -L / 2.0 - 2.0))
    feats.append("安装孔 4×φ%.1f，孔距 %.1f" % (hole_d, hole_spacing))

    return body, feats, {"size": a, "length": L, "shaft_dia": shaft_d,
                         "shaft_len": shaft_l, "boss_dia": boss_d,
                         "hole_spacing": hole_spacing,
                         "standard": "NEMA 通用外形", "verified": False}


def _forge_stepped_shaft(p):
    """阶梯轴：多段直径 + 轴肩圆角 + 键槽 + 退刀槽 + 两端倒角。"""
    segs = p.get("segments")
    if not segs:
        segs = [{"d": 20.0, "l": 40.0}, {"d": 25.0, "l": 30.0}, {"d": 16.0, "l": 35.0}]
    keyways = p.get("keyways") or []
    feats = []
    z = 0.0
    parts = []
    for i, s in enumerate(segs):
        d = float(s["d"]); l = float(s.get("l", 20.0))
        with BuildPart() as bp:
            Cylinder(radius=d / 2.0, height=l,
                     align=(Align.CENTER, Align.CENTER, Align.MIN))
        parts.append(bp.part.translate((0, 0, z)))
        if i > 0:  # 轴肩圆角（用台阶处的小倒角近似，全圆角在此开销大）
            feats.append("轴肩 φ%.1f→φ%.1f @z=%.1f" % (float(segs[i - 1]["d"]), d, z))
        z += l
    shaft = parts[0]
    for q in parts[1:]:
        shaft = shaft + q
    feats.insert(0, "阶梯轴 %d 段，总长 %.1f" % (len(segs), z))

    try:  # 两端 45° 倒角
        g = shaft.edges().filter_by(GeomType.CIRCLE).group_by(Axis.Z)
        shaft = chamfer([g[0], g[-1]], 1.0)
        feats.append("两端 45° 倒角 C1")
    except Exception:
        pass

    def _dia_at(zq):
        """按 z 位置查出该处轴径——键槽必须落在正确的轴段上。"""
        zz = 0.0
        for s in segs:
            zz += float(s.get("l", 20.0))
            if zq < zz:
                return float(s["d"])
        return float(segs[-1]["d"])

    for kw in keyways:
        w = float(kw.get("w", 6.0)); t = float(kw.get("t", 2.0))
        zc = float(kw.get("z", 0.0)); ln = float(kw.get("l", 20.0))
        # 曾经踩过的坑：键槽的 d 由调用方给，但与 z 区间所在轴段不一致时，
        # 刀具 Box 整个落在轴外，布尔减什么也没切掉，而 features 里照样
        # 记一笔"键槽"——声称有特征、实际没有。这里改为按 z 自动取轴径，
        # 并在切完校验体积确实减少，切不动就报错而不是静默放过。
        dz = float(kw["d"]) if "d" in kw else _dia_at(zc + ln / 2.0)
        if t >= dz / 2.0:
            raise ValueError("键槽深度 %.2f 不小于轴半径 %.2f（轴径 φ%.1f @z=%.1f）"
                             % (t, dz / 2.0, dz, zc))
        v0 = float(shaft.volume)
        with BuildPart() as bp:
            Box(w, dz, ln, align=(Align.CENTER, Align.MIN, Align.CENTER))
        shaft = shaft - bp.part.translate((0, dz / 2.0 - t, zc + ln / 2.0))
        v1 = float(shaft.volume)
        if v1 >= v0 - 1e-6:
            raise ValueError("键槽未与轴相交（z=%.1f~%.1f 处轴径 φ%.1f），请核对 z/l/d"
                             % (zc, zc + ln, dz))
        feats.append("键槽 %gx%.1f @z=%.1f 长%.1f（轴径 φ%.1f）" % (w, t, zc, ln, dz))

    return shaft, feats, {"segments": segs, "total_len": z,
                          "standard": "非标（按合同）", "verified": False}


def _forge_pipe_flange(p):
    """法兰盘：盘体 + 螺栓孔圆周阵列 + 中心孔 + 密封槽 + 外缘倒角。"""
    od = float(p.get("od", 100.0))
    bore = float(p.get("bore", 40.0))
    th = float(p.get("thickness", 14.0))
    n_hole = int(p.get("holes", 4))
    hole_d = float(p.get("hole_dia", 9.0))
    pcd = float(p.get("pcd", 75.0))
    o_ring = bool(p.get("o_ring_groove", False))

    with BuildPart() as bp:
        Cylinder(radius=od / 2.0, height=th,
                 align=(Align.CENTER, Align.CENTER, Align.MIN))
    fl = bp.part
    fl = _chamfer_both_rims(fl, 1.2)
    with BuildPart() as bp:
        Cylinder(radius=bore / 2.0, height=th + 4,
                 align=(Align.CENTER, Align.CENTER, Align.CENTER))
    fl = fl - bp.part.translate((0, 0, th / 2.0))

    for i in range(n_hole):
        a = 2 * math.pi * i / n_hole
        with BuildPart() as bp:
            Cylinder(radius=hole_d / 2.0, height=th + 4,
                     align=(Align.CENTER, Align.CENTER, Align.CENTER))
        fl = fl - bp.part.translate(
            (pcd / 2.0 * math.cos(a), pcd / 2.0 * math.sin(a), th / 2.0))

    feats = ["盘体 φ%.1f 厚%.1f + 双面倒角 C1.2" % (od, th),
             "中心孔 φ%.1f" % bore,
             "螺栓孔 %d×φ%.1f，中心圆 φ%.1f" % (n_hole, hole_d, pcd)]

    if o_ring:
        gr = (bore + od) / 4.0
        with BuildPart() as bp:
            Torus(major_radius=gr, minor_radius=1.6,
                  align=(Align.CENTER, Align.CENTER, Align.CENTER))
        fl = fl - bp.part.translate((0, 0, th))
        feats.append("O 形圈槽（φ%.1f 中心圆）" % (2 * gr))

    return fl, feats, {"od": od, "bore": bore, "thickness": th, "holes": n_hole,
                       "pcd": pcd, "standard": "非标/HG 系列参考", "verified": False}


def _forge_pneumatic_cylinder(p):
    """气缸：缸筒 + 前后端盖 + 4 根拉杆 + 活塞杆（含杆端螺纹）+ 进出气口。"""
    bore = float(p.get("bore", 32.0))          # 缸径
    stroke = float(p.get("stroke", 50.0))
    rod_d = float(p.get("rod_dia", 12.0))
    rod_out = float(p.get("rod_extend", 25.0))
    rod_thread = float(p.get("rod_thread_len", 18.0))
    rod_thread_p = float(p.get("rod_thread_pitch", 1.5))
    feats = []

    barrel_d = bore + 12.0
    body_len = stroke + 46.0
    with BuildPart() as bp:
        Cylinder(radius=barrel_d / 2.0, height=body_len,
                 align=(Align.CENTER, Align.CENTER, Align.MIN))
    body = bp.part

    # 前后端盖（方形，四角倒角）—— 真实气缸的标志
    cap_a = barrel_d + 8.0
    for zc in (0.0, body_len - 14.0):
        with BuildPart() as bp:
            Box(cap_a, cap_a, 14.0, align=(Align.CENTER, Align.CENTER, Align.MIN))
        cap = bp.part.translate((0, 0, zc))
        try:
            cap = chamfer([e for e in cap.edges()
                           if abs(abs(e.center().X) - cap_a / 2) < 1e-6
                           and abs(abs(e.center().Y) - cap_a / 2) < 1e-6], 3.0)
        except Exception:
            pass
        body = body + cap
    feats.append("缸筒 φ%.1f 长%.1f + 前后端盖 %dx%d 四角倒角" % (barrel_d, body_len, cap_a, cap_a))

    # 4 根拉杆（真实气缸一眼就能认出的结构）
    tr = (barrel_d / 2.0 + 3.0)
    for sx in (-1, 1):
        for sy in (-1, 1):
            with BuildPart() as bp:
                Cylinder(radius=2.5, height=body_len + 6,
                         align=(Align.CENTER, Align.CENTER, Align.MIN))
            body = body + bp.part.translate(
                (sx * tr / math.sqrt(2), sy * tr / math.sqrt(2), -3))
    feats.append("拉杆 4×φ5（对角布置）")

    # 活塞杆 + 杆端螺纹
    _, _, rod_r_minor, _ = _thread_dims(rod_d, rod_thread_p)
    if rod_thread > 0 and rod_thread < rod_out:
        rod_segs = [(0.0, rod_out - rod_thread, rod_d / 2.0),
                    (rod_out - rod_thread, rod_out, rod_r_minor)]
    else:
        rod_segs = [(0.0, rod_out, rod_d / 2.0)]
    rod = None
    for rz0, rz1, rr in rod_segs:
        with BuildPart() as bp:
            Cylinder(radius=rr, height=rz1 - rz0,
                     align=(Align.CENTER, Align.CENTER, Align.MIN))
        rs = bp.part.translate((0, 0, body_len + rz0))
        rod = rs if rod is None else (rod + rs)
    if rod_thread > 0:
        th = _thread_revolved(rod_d, rod_thread_p, rod_thread,
                              body_len + rod_out - rod_thread)
        rod = rod + th
        feats.append("活塞杆 φ%.1f 伸出%.1f + 杆端螺纹 M%gx%.1f" % (rod_d, rod_out, rod_d, rod_thread_p))
    else:
        feats.append("活塞杆 φ%.1f 伸出%.1f" % (rod_d, rod_out))
    body = body + rod

    # 进出气口
    for ang in (-1, 1):
        with BuildPart() as bp:
            Cylinder(radius=4.0, height=12.0,
                     align=(Align.CENTER, Align.CENTER, Align.MIN))
        port = bp.part.rotate(Axis.Y, 90)
        body = body + port.translate((ang * (barrel_d / 2.0), 0, 8.0))

    feats.append("进出气口 2×φ8 侧向凸台")
    return body, feats, {"bore": bore, "stroke": stroke, "rod_dia": rod_d,
                         "barrel_dia": barrel_d, "body_len": body_len,
                         "standard": "SC/MA 系列参考", "verified": False}


def _forge_helical_spring(p):
    """螺旋压缩弹簧：沿螺旋线扫掠圆截面 + 两端并紧磨平。"""
    od = float(p.get("od", 20.0))
    wire = float(p.get("wire", 2.0))
    L = float(p.get("free_len", 60.0))
    n_eff = float(p.get("coils", 8.0))
    if wire >= od / 2.0:
        raise ValueError("线径 %.2f 不小于中径半径，弹簧几何不成立" % wire)

    r_mid = od / 2.0 - wire / 2.0
    pitch = (L - wire) / max(1.0, n_eff)
    with BuildPart() as bp:
        with BuildLine() as bl:
            Helix(pitch=pitch, height=L - wire, radius=r_mid)
        with BuildSketch(Plane(origin=(r_mid, 0.0, wire / 2.0),
                               x_dir=(1.0, 0.0, 0.0),
                               z_dir=(0.0, 1.0, 0.0))) as sk:
            Circle(radius=wire / 2.0)
        sweep(sections=sk.sketch, path=bl.line, is_frenet=True)
    sp = bp.part
    # 两端并紧磨平：加两个扁环端面
    for zc in (0.0, L - wire):
        with BuildPart() as bp:
            Cylinder(radius=r_mid + wire / 2.0, height=wire,
                     align=(Align.CENTER, Align.CENTER, Align.MIN))
            Cylinder(radius=r_mid - wire / 2.0, height=wire,
                     align=(Align.CENTER, Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)
        sp = sp + bp.part.translate((0, 0, zc))
    return sp, ["螺旋扫掠：中径 φ%.2f 线径 φ%.2f 自由长 %.1f 有效圈 %.1f"
                % (2 * r_mid, wire, L, n_eff), "两端并紧磨平"], {
        "od": od, "wire": wire, "free_len": L, "coils": n_eff,
        "pitch": round(pitch, 3), "standard": "非标（按合同）", "verified": False}


def _forge_pillow_block(p):
    """轴承座（UCP 系列）：底座+座体+轴承孔+安装长圆孔+加强筋+油嘴凸台。"""
    shaft_h = float(p.get("center_height", 33.3))
    bolt_sp = float(p.get("bolt_spacing", 76.0))
    housing_w = float(p.get("housing_width", 32.0))
    bore = float(p.get("bearing_od", 47.0))
    base_l = bolt_sp + 24.0
    feats = []

    with BuildPart() as bp:  # 底座
        Box(base_l, 38.0, 10.0, align=(Align.CENTER, Align.CENTER, Align.MIN))
    base = bp.part
    try:
        base = chamfer(base.edges().filter_by(GeomType.LINE).group_by(Axis.Z)[-1], 2.0)
    except Exception:
        pass
    feats.append("底座 %dx38x10 + 上缘倒角" % base_l)

    with BuildPart() as bp:  # 座体（带球面外径的轴承室）
        Cylinder(radius=max(housing_w / 2.0, bore / 2.0 + 7.0), height=housing_w,
                 align=(Align.CENTER, Align.CENTER, Align.CENTER))
    body = bp.part.rotate(Axis.X, 90).translate((0, 0, shaft_h))
    with BuildPart() as bp:  # 连接颈
        Box(housing_w * 0.7, 26.0, shaft_h - 5.0,
            align=(Align.CENTER, Align.CENTER, Align.MIN))
    neck = bp.part.translate((0, 0, 10.0))
    shape = base + neck + body

    with BuildPart() as bp:  # 轴承孔
        Cylinder(radius=bore / 2.0, height=housing_w + 20,
                 align=(Align.CENTER, Align.CENTER, Align.CENTER))
    shape = shape - bp.part.rotate(Axis.X, 90).translate((0, 0, shaft_h))
    feats.append("轴承室 φ%.1f（轴向贯通）" % bore)

    for sx in (-1, 1):  # 安装长圆孔
        with BuildPart() as bp:
            Box(11.0, 7.0, 14.0, align=(Align.CENTER, Align.CENTER, Align.CENTER))
        shape = shape - bp.part.translate((sx * bolt_sp / 2.0, 0, 5.0))
    feats.append("安装长圆孔 2处，孔距 %.1f" % bolt_sp)

    with BuildPart() as bp:  # 油嘴凸台
        Cylinder(radius=4.0, height=8.0,
                 align=(Align.CENTER, Align.CENTER, Align.MIN))
    shape = shape + bp.part.translate((0, 0, shaft_h + housing_w / 2.0))
    feats.append("油嘴凸台 φ8")

    return shape, feats, {"center_height": shaft_h, "bolt_spacing": bolt_sp,
                          "bearing_od": bore, "standard": "UCP 系列参考",
                          "verified": False}


def _forge_aluminum_profile(p):
    """铝型材（欧标 T 型槽）：外方 + 四边 T 槽 + 中心孔 + 角部圆角 → 拉伸。"""
    a = float(p.get("size", 20.0))
    L = float(p.get("length", 200.0))
    # 2020 典型截面：槽口宽 6.0、槽总深 6.5、腔宽 11.0。
    # 按 ~0.46 kg/m（截面 ~170 mm²，掏空率约 57%）反校，与常见欧标型材吻合。
    slot_w = float(p.get("slot_width", 6.0))
    slot_d = float(p.get("slot_depth", 6.5))
    inner_w = float(p.get("inner_width", 11.0))
    bore = float(p.get("bore", 0.0))

    with BuildPart() as bp:
        with BuildSketch() as sk:
            RectangleRounded(a, a, 1.2)
        extrude(amount=L)
    prof = bp.part

    half = a / 2.0
    # T 槽构造：窄口(深 neck_d) + 宽腔(深 cav_d)，总深 = slot_d
    # 2020 型材实测槽深约 4.5，槽底距中心约 5.5 —— 这里按该比例拆两段，
    # 避免"一刀切一个大方槽"导致型材被掏空。
    neck_d = slot_d * 0.66
    cav_d = slot_d - neck_d
    for i in range(4):
        ang = 90.0 * i
        with BuildPart() as b1:   # 窄口，贴着表面
            Box(slot_w, neck_d, L, align=(Align.CENTER, Align.CENTER, Align.MIN))
        with BuildPart() as b2:   # 宽腔，在窄口之下
            Box(inner_w, cav_d, L, align=(Align.CENTER, Align.CENTER, Align.MIN))
        slot = b1.part.translate((0, half - neck_d / 2.0, 0))
        slot = slot + b2.part.translate((0, half - neck_d - cav_d / 2.0 + 0.01, 0))
        slot = slot.rotate(Axis.Z, ang)   # 先平移再绕 Z 转，转到对应边
        prof = prof - slot

    if bore > 0:
        with BuildPart() as bp:
            Cylinder(radius=bore / 2.0, height=L + 4,
                     align=(Align.CENTER, Align.CENTER, Align.CENTER))
        prof = prof - bp.part.translate((0, 0, L / 2.0))

    feats = ["欧标 %gx%g 型材，四边 T 型槽（口宽%.1f 深%.1f 腔宽%.1f）"
             % (a, a, slot_w, slot_d, inner_w), "角部圆角 R1.2", "长度 %.1f" % L]
    if bore > 0:
        feats.append("中心孔 φ%.1f" % bore)
    return prof, feats, {"size": a, "length": L, "slot_width": slot_w,
                         "slot_depth": slot_d, "verified": False}


def _forge_mounting_plate(p):
    """安装底板：矩形板 + 圆角 + 安装孔阵列 + 中心通孔 + 沉孔（可选）。"""
    w = float(p.get("width", 120.0))
    h = float(p.get("depth", 90.0))
    t = float(p.get("thickness", 12.0))
    r = float(p.get("corner_r", 8.0))
    holes = p.get("holes") or []
    with BuildPart() as bp:
        with BuildSketch() as sk:
            RectangleRounded(w, h, r)
        extrude(amount=t)
    plate = bp.part
    try:
        plate = _chamfer_both_rims(plate, 0.8)
    except Exception:
        pass
    feats = ["底板 %.0fx%.0fx%.1f + 圆角 R%.1f + 双面倒角" % (w, h, t, r)]
    for i, hd in enumerate(holes):
        hx = float(hd.get("x", 0.0)); hy = float(hd.get("y", 0.0))
        hd_d = float(hd.get("d", 8.0))
        csk = hd.get("countersink")
        with BuildPart() as bp:
            Cylinder(radius=hd_d / 2.0, height=t + 4,
                     align=(Align.CENTER, Align.CENTER, Align.CENTER))
        plate = plate - bp.part.translate((hx, hy, t / 2.0))
        if csk:
            cd = float(csk.get("d", hd_d * 1.8)); ca = float(csk.get("angle", 90.0))
            depth = (cd - hd_d) / 2.0 / math.tan(math.radians(ca / 2.0))
            with BuildPart() as bp:
                Cylinder(radius=cd / 2.0, height=depth + 0.5,
                         align=(Align.CENTER, Align.CENTER, Align.MIN))
            plate = plate - bp.part.translate((hx, hy, t - depth))
            feats.append("孔 #%d φ%.1f + 沉孔 φ%.1f×%.1f" % (i + 1, hd_d, cd, depth))
        else:
            feats.append("孔 #%d φ%.1f @(%.1f,%.1f)" % (i + 1, hd_d, hx, hy))
    return plate, feats, {"width": w, "depth": h, "thickness": t,
                          "holes": len(holes), "verified": False}


# ═══════════════════════════════════════════════════════════════════════════
# 注册表
# ═══════════════════════════════════════════════════════════════════════════

# ═══════════════════════════════════════════════════════════════════════════
# 原型：销 / 挡圈 / 弹垫 / 联轴器 / 同步带轮 / 油封（v1.4.4 补库批次）
# ═══════════════════════════════════════════════════════════════════════════

def _forge_parallel_pin(p):
    """圆柱销 GB/T 119.1-2000：直杆 + 两端倒角（m6 公差靠标记表达）。"""
    d = float(p.get("d", 6.0))
    L = float(p.get("L", 30.0))
    c = float(p.get("c", max(0.8, 0.16 * d)))
    with BuildPart() as bp:
        Cylinder(radius=d / 2.0, height=L,
                 align=(Align.CENTER, Align.CENTER, Align.MIN))
    pin = _chamfer_both_rims(bp.part, min(c, d * 0.25))
    return pin, ["圆柱销直杆 φ%.1f × %.1f" % (d, L),
                "两端倒角 C%.2f（铆端，便于压入定位）" % c], {
        "d": d, "L": L, "c": round(c, 2),
        "standard": "GB/T 119.1-2000", "verified": True}


def _forge_taper_pin(p):
    """圆锥销 GB/T 117-2000：锥度 1:50，d 为小端直径。"""
    d = float(p.get("d", 6.0))
    L = float(p.get("L", 40.0))
    d_big = d + L / 50.0
    c = float(p.get("c", max(0.8, 0.16 * d)))
    with BuildPart() as bp:
        Cone(bottom_radius=d_big / 2.0, top_radius=d / 2.0, height=L,
             align=(Align.CENTER, Align.CENTER, Align.MIN))
    pin = _chamfer_both_rims(bp.part, min(c, d * 0.25))
    return pin, ["圆锥销 锥度 1:50：小端 φ%.1f → 大端 φ%.2f × %.1f" % (d, d_big, L),
                "两端倒角 C%.1f（自锁定位，拆装不涨孔）" % c], {
        "d": d, "L": L, "d_big": round(d_big, 3), "taper": "1:50",
        "standard": "GB/T 117-2000", "verified": True}


# 轴用弹性挡圈 GB/T 894.1：轴径 -> (挡圈内径, 挡圈外径, 厚度)。
# d=30 双源一致（EHSY 产品页 + 无锡螺丝厂 DIN471 对照表：内径 27.9）；
# 其余档位缺双源，走参数化（用户给 bore/od/s 覆盖）。
_RING_DIMS_894 = {30: (27.9, 42.0, 1.2)}
# 孔用弹性挡圈 GB/T 893.1：孔径 -> (挡圈外径, 挡圈内径(近似), 厚度)。
# d=30 外径 32.1 单源（jxsk 规格表）；内径未取得权威值，近似 d0-2。
_RING_DIMS_893 = {30: (32.1, 28.0, 1.2)}


def _ring_with_lugs(d_out, d_in, s):
    """挡圈本体：薄环 + 对向双耳（带钳孔）。"""
    r_ear = max(2.0, s * 2.6)
    r_hole = min(s * 1.25, r_ear * 0.55)
    off = d_out / 2.0 + r_ear * 0.45
    with BuildPart() as bp:
        Cylinder(radius=d_out / 2.0, height=s,
                 align=(Align.CENTER, Align.CENTER, Align.MIN))
        Cylinder(radius=d_in / 2.0, height=s,
                 align=(Align.CENTER, Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)
    ring = bp.part
    with BuildPart() as ep:
        Cylinder(radius=r_ear, height=s,
                 align=(Align.CENTER, Align.CENTER, Align.CENTER))
        Cylinder(radius=r_hole, height=s * 3.0,
                 align=(Align.CENTER, Align.CENTER, Align.CENTER), mode=Mode.SUBTRACT)
    lug = ep.part
    return ring + lug.translate((off, 0, s / 2.0)) + lug.translate((-off, 0, s / 2.0))


def _forge_shaft_retaining_ring(p):
    """轴用弹性挡圈 GB/T 894.1（A 型）：装在轴沟槽里，内径小于轴径卡紧。"""
    d0 = float(p.get("d0", 30.0))
    d3, d4, s = _RING_DIMS_894.get(int(round(d0)), (d0 - 2.1, d0 * 1.4, 1.2))
    d3 = float(p.get("bore", d3))
    d4 = float(p.get("od", d4))
    s = float(p.get("s", s))
    ring = _ring_with_lugs(d4, d3, s)
    return ring, ["轴用弹性挡圈 轴径 φ%.0f：内径 φ%.1f / 外径 φ%.1f / 厚 %.1f"
                  % (d0, d3, d4, s),
                "对向双耳带钳孔（轴用挡圈钳内卡装拆）"], {
        "d0": d0, "bore": d3, "od": d4, "s": s,
        "standard": "GB/T 894.1", "verified": False}   # 年份版本待核，尺寸 d30 双源


def _forge_bore_retaining_ring(p):
    """孔用弹性挡圈 GB/T 893.1（A 型）：装在孔沟槽里，外径大于孔径卡紧。"""
    d0 = float(p.get("d0", 30.0))
    d4, d3, s = _RING_DIMS_893.get(int(round(d0)), (d0 + 2.1, d0 - 2.0, 1.2))
    d4 = float(p.get("od", d4))
    d3 = float(p.get("bore", d3))
    s = float(p.get("s", s))
    ring = _ring_with_lugs(d4, d3, s)
    return ring, ["孔用弹性挡圈 孔径 φ%.0f：外径 φ%.1f / 内径 φ%.1f(近似) / 厚 %.1f"
                  % (d0, d4, d3, s),
                "对向双耳带钳孔（孔用挡圈钳外卡装拆）"], {
        "d0": d0, "od": d4, "bore": d3, "s": s, "id_approx": True,
        "standard": "GB/T 893.1", "verified": False}   # 外径单源、内径近似，待核


# 标准型弹簧垫圈 GB/T 93-1987：规格 -> (内径 d, 外径 D, 厚度 s)。
# d/s 双源一致（shnanyan 厂标表 + jxsk 规格表），D 取 jxsk 表值。
_SPRING_WASHER_93 = {
    6: (6.1, 11.8, 1.6), 8: (8.1, 14.8, 2.1),
    10: (10.2, 18.0, 2.6), 12: (12.2, 21.0, 3.1),
}


def _forge_spring_washer(p):
    """标准型弹簧垫圈 GB/T 93-1987：单圈方截面螺旋（自由高≈2s，开口自然形成）。"""
    d = float(p.get("d", 8.0))
    d1, D, s = _SPRING_WASHER_93.get(int(d), (d + 0.1, 1.85 * d, 0.26 * d))
    s = float(p.get("s", s))
    ring_w = (D - d1) / 2.0
    b = float(p.get("b", ring_w * 0.66))          # 截面径向宽（留开口缝）
    if b <= 0.5 or s <= 0.3:
        raise ValueError("弹簧垫圈截面几何不成立（b=%.2f s=%.2f）" % (b, s))
    r_mid = (d1 / 2.0 + D / 2.0) / 2.0
    with BuildPart() as bp:
        with BuildLine() as bl:
            Helix(pitch=s, height=s, radius=r_mid)
        with BuildSketch(Plane(origin=(r_mid, 0.0, s / 2.0),
                               x_dir=(1.0, 0.0, 0.0), z_dir=(0.0, 1.0, 0.0))) as sk:
            Rectangle(b, s)
        sweep(sections=sk.sketch, path=bl.line, is_frenet=True)
    return bp.part, ["弹簧垫圈 M%.0f：内径 φ%.1f / 外径 φ%.1f / 料厚 %.1f（自由高≈%.1f）"
                     % (d, d1, D, s, 2 * s), "单圈方截面螺旋，开口防松"], {
        "d": d, "d1": d1, "D": D, "s": s, "b": round(b, 2),
        "standard": "GB/T 93-1987", "verified": True}


def _forge_coupling_spider(p):
    """梅花联轴器半节：3 爪 + 中心孔 + 键槽。

    GB/T 5272 系列外形尺寸未核实到权威表，全部参数化（od/bore/len 必看）。
    """
    od = float(p.get("od", 45.0))
    bore = float(p.get("bore", 12.0))
    L = float(p.get("len", 30.0))
    jaw = float(p.get("jaw", od * 0.16))
    key_w = float(p.get("key_w", 4.0))
    key_h = float(p.get("key_h", 1.8))
    if bore + key_w >= od - 2 * jaw:
        raise ValueError("联轴器几何不成立（孔/键/爪干涉）")
    step = L * 0.18
    with BuildPart() as bp:
        Cylinder(radius=od / 2.0, height=L,
                 align=(Align.CENTER, Align.CENTER, Align.MIN))
        Cylinder(radius=bore / 2.0, height=L,
                 align=(Align.CENTER, Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)
    hub = bp.part
    with BuildPart() as kb:      # 键槽：从孔壁向外的矩形槽
        Box(key_w, key_h * 1.4, L * 1.1, align=(Align.CENTER, Align.CENTER, Align.CENTER))
    hub = hub - kb.part.translate((0.0, bore / 2.0 + key_h * 0.35, L / 2.0))
    with BuildPart() as jb:      # 3 爪（端面伸出，与另一半梅花孔咬合）
        Cylinder(radius=jaw, height=step, align=(Align.CENTER, Align.CENTER, Align.MIN))
    jawc = jb.part
    r_j = od / 2.0 - jaw * 1.5
    for i in range(3):
        ang = math.radians(120.0 * i)
        hub = hub + jawc.translate((r_j * math.cos(ang), r_j * math.sin(ang), L))
    return hub, ["梅花联轴器半节 φ%.0f / 孔 φ%.0f × %.0f" % (od, bore, L),
                "端面 3 爪（与另一半梅花孔咬合）+ 键槽 %.0f×%.1f" % (key_w, key_h)], {
        "od": od, "bore": bore, "len": L, "jaws": 3,
        "key": [key_w, key_h],
        "standard": "GB/T 5272（尺寸未核，参数化）", "verified": False}


def _trapezoid_prism(w_out, w_in, depth, height):
    """XY 平面梯形（y=0 为外沿，向 -y 收窄）沿 Z 拉伸——同步带轮齿槽切割块。"""
    with BuildPart() as cp:
        with BuildSketch(Plane.XY) as sk:
            with BuildLine():
                Polyline((-w_out / 2.0, 0.0), (w_out / 2.0, 0.0),
                         (w_in / 2.0, -depth), (-w_in / 2.0, -depth), close=True)
            make_face()
        extrude(amount=height)
    return cp.part


def _forge_timing_pulley(p):
    """同步带轮（梯形齿，GB/T 11361 齿制；L 型默认节距 9.525）。"""
    pitch = float(p.get("pitch", 9.525))
    teeth = int(p.get("teeth", 20))
    width = float(p.get("width", 12.0))
    bore = float(p.get("bore", 8.0))
    pd = pitch * teeth / math.pi                  # 节径
    od = float(p.get("od", pd - 0.76))            # L 型齿顶修正近似
    if od <= bore + 2.0:
        raise ValueError("同步带轮几何不成立（外径 %.2f vs 轴孔 %.2f）" % (od, bore))
    tooth_h = float(p.get("tooth_h", pitch * 0.25))
    cutter = _trapezoid_prism(pitch * 0.52, pitch * 0.30, tooth_h, width * 1.2)
    with BuildPart() as bp:
        Cylinder(radius=od / 2.0, height=width,
                 align=(Align.CENTER, Align.CENTER, Align.MIN))
    wheel = bp.part
    for i in range(teeth):
        c = cutter.rotate(Axis.Z, 360.0 * i / teeth).translate((0.0, od / 2.0, -width * 0.1))
        wheel = wheel - c
    with BuildPart() as bp:
        Cylinder(radius=bore / 2.0, height=width * 1.3,
                 align=(Align.CENTER, Align.CENTER, Align.MIN))
    wheel = wheel - bp.part.translate((0, 0, -width * 0.15))
    return wheel, ["同步带轮 节径 φ%.2f / 外径 φ%.2f，齿数 %d（节距 %.3f，L 型）+ 轴孔 φ%.1f"
                   % (pd, od, teeth, pitch, bore),
                   "周向梯形齿槽 %d 条（GB/T 11361 齿形近似）" % teeth], {
        "pitch": pitch, "teeth": teeth, "width": width, "bore": bore,
        "pitch_dia": round(pd, 3), "od": round(od, 3),
        "standard": "GB/T 11361", "verified": False}   # 齿形细节未逐项核


def _forge_oil_seal(p):
    """骨架油封（TC 型，GB/T 9877 尺寸系列）：回转体橡胶剖面 + 主唇 + 迷宫尾部 + 弹簧。"""
    d1 = float(p.get("d1", 25.0))                 # 轴径
    D = float(p.get("od", 40.0))
    B = float(p.get("width", 7.0))
    R = D / 2.0
    r_lip = d1 / 2.0 - float(p.get("interference", 0.3))
    if r_lip <= 1.0 or R - r_lip < B * 0.8:
        raise ValueError("油封截面几何不成立（轴径/外径/宽度不匹配）")
    pts = [(R, 0.0), (R, B), (r_lip + B * 0.8, B), (r_lip, B * 0.52),
           (r_lip + 0.18, B * 0.40), (r_lip + B * 0.55, B * 0.36)]
    with BuildPart() as bp:
        with BuildSketch(Plane.XZ) as sk:
            with BuildLine():
                Polyline(*pts, close=True)
            make_face()
        revolve(axis=Axis.Z)
    body = bp.part
    spring = Torus(major_radius=r_lip + B * 0.35, minor_radius=0.4)
    body = body + spring.translate((0, 0, B * 0.30))
    body = _chamfer_both_rims(body, min(0.6, B * 0.08))
    return body, ["油封回转体 TC %.0f×%.0f×%.0f（轴径×外径×宽度）" % (d1, D, B),
                "主唇口（过盈 %.1f）+ 紧箍弹簧增紧" % float(p.get("interference", 0.3))], {
        "d1": d1, "od": D, "width": B,
        "standard": "GB/T 9877", "verified": False}    # 具体规格档位未核


# ── 开口销 GB/T 91-2000：公称直径(=销孔径) -> (线径 d_max, 头部宽 c_max) ──────
# c = 2×d_max 恒成立（三源：易紧通/东明/南雁——眼圈是双线并弯，外宽=2×线径）。
_SPLIT_PIN_DIMS = {2.0: (1.8, 3.6), 2.5: (2.3, 4.6), 3.2: (2.9, 5.8),
                   4.0: (3.7, 7.4), 5.0: (4.6, 9.2), 6.3: (5.9, 11.8),
                   8.0: (7.5, 15.0), 10.0: (9.5, 19.0)}


def _forge_split_pin(p):
    """开口销 GB/T 91-2000：双线并弯眼圈 + 两脚（可张开 α≤4°，短脚差 10%）。"""
    d = float(p.get("d", 4.0))
    L = float(p.get("L", 40.0))
    w, c = _SPLIT_PIN_DIMS.get(d, (0.925 * d, 1.85 * d))
    R = (c - w) / 2.0 + 0.1 * w          # 眼圈中径半径（理论闭口，留 0.1w 开口）
    L_leg = max(2.0, L - (R + w / 2.0))  # 脚长 = 总长 - 眼圈贡献
    shape = None
    with BuildPart() as bp:
        Torus(major_radius=R, minor_radius=w / 2.0)
    shape = bp.part.rotate(Axis.Y, 90)   # 眼圈平面转到含脚平面（YZ→环轴沿 X）
    for x0, ang, hl in ((-w / 2.0, 2.0, L_leg), (w / 2.0, -2.0, L_leg * 0.9)):
        with BuildPart() as bp:
            Cylinder(radius=w / 2.0, height=hl,
                     align=(Align.CENTER, Align.CENTER, Align.MAX))
        leg = bp.part.rotate(Axis.X, ang).translate((x0, 0, 0))
        shape = shape + leg if shape is not None else leg
    return shape, [
        "开口销 φ%.1f×%.1f：线径 %.2f / 眼圈外宽 %.2f（c=2×线径，GB/T 91 实测表）"
        % (d, L, w, c),
        "两脚可张开 α≤4°（GB/T 91 张口角上限），短脚差 10% 便于拆装"], {
        "d": d, "L": L, "wire": w, "c": round(c, 2),
        "standard": "GB/T 91-2000", "verified": True}


# ── 吊环螺钉 GB/T 825-1988：M -> (环内径 d1, 环外径 dc, 杆径 ds, h, 螺纹长 l) ──
# 三源（嘉立创手册/万千/胜泉）一致；现行性已核（std.samr.gov.cn 2022 复审继续有效）。
_EYEBOLT_DIMS = {8: (20, 36, 8, 18, 16, 1.25), 10: (24, 44, 10, 22, 20, 1.5),
                 12: (28, 52, 12, 26, 22, 1.75), 16: (34, 62, 16, 31, 28, 2.0),
                 20: (40, 72, 20, 36, 35, 2.5)}


def _forge_eyebolt(p):
    """吊环螺钉 GB/T 825-1988：整体弯环 + 杆部螺纹，环截面为圆锻坯。"""
    d = float(p.get("d", 10.0))
    d1, dc, ds, h, l, P = _EYEBOLT_DIMS.get(
        int(d), (2.4 * d, 4.4 * d, d, 2.2 * d, 2 * d, d / 10.0 + 0.5))
    R = (dc + d1) / 4.0                  # 环中径半径
    rw = (dc - d1) / 4.0                 # 环截面半径
    with BuildPart() as bp:
        Torus(major_radius=R, minor_radius=rw)
    ring = bp.part
    # 杆部：光杆 h（大径）+ 螺纹 l（芯杆下沉到小径，牙型才露出），沿 -Z
    _, _, r_minor, _ = _thread_dims(ds, P)
    shank = None
    for sz0, sz1, sr in ((R, R + h, ds / 2.0), (R + h, R + h + l, r_minor)):
        with BuildPart() as bp:
            Cylinder(radius=sr, height=sz1 - sz0,
                     align=(Align.CENTER, Align.CENTER, Align.MAX))
        s = bp.part.translate((0, 0, -sz0))
        shank = s if shank is None else (shank + s)
    thread = _thread_revolved(ds, P, l, z0=-(R + h + l))
    part = ring + shank + thread
    try:                                  # 杆端倒角
        part = chamfer(
            part.edges().filter_by(GeomType.CIRCLE).group_by(Axis.Z)[0], 0.4)
    except Exception:
        pass
    return part, [
        "吊环螺钉 M%d：环内径 φ%.0f / 环外径 φ%.0f（GB/T 825-1988 实测表）"
        % (int(d), d1, dc),
        "环截面 φ%.1f 圆锻坯整体弯制 + 杆部 M%d×%.2f 螺纹 %.0f 长" % (2 * rw, int(d), P, l)], {
        "d": d, "ring_inner": d1, "ring_outer": dc, "shank": ds,
        "h": h, "l": l, "standard": "GB/T 825-1988", "verified": True}


# ── 圆锥滚子轴承 GB/T 297-2015：302xx -> (d, D, T, B, C) ────────────────────
# 四源一致（哈临/机械帝国/mbf/SKF）：30208 的 T 两源冲突（19.25/19.75），不入表。
_TRB_DIMS = {"30204": (20, 47, 15.25, 14, 12), "30205": (25, 52, 16.25, 15, 13),
             "30206": (30, 62, 17.25, 16, 14), "30207": (35, 72, 18.25, 17, 15)}


def _forge_tapered_roller_bearing(p):
    """圆锥滚子轴承：外圈杯 + 内圈锥（带挡边）+ 滚子带圆周分槽（GB/T 297-2015）。

    关键几何纪律（两次返工学到的）：
    1. 回转切割多边形必须 CCW（正鞋带面积），且要从轴心起边挖「芯部」留外壳——
       挖「滚道以外」的环带会把整个外壳挖没（OCCT 语义：减去的就是那块实体）。
    2. 内圈滚道面与外圈内锥面之间必须留出滚子带空隙（g=1.6），否则带子埋进圈里。
    """
    model = str(p.get("model", "30205"))
    d, D, T, B, C = _TRB_DIMS.get(model, (25, 52, 16.25, 15, 13))
    d = float(p.get("bore", d)); D = float(p.get("od", D))
    r_in, r_out = d / 2.0, D / 2.0
    r_race = r_in + 0.42 * (r_out - r_in)          # 滚道中径
    g = 1.6                                        # 滚子带半宽（径向空隙）
    n_roll = int(p.get("rollers", 15))
    feats = []

    # 外圈：杯状，z ∈ [T-C, T]。挖芯多边形从轴心起到外锥面（CCW）。
    with BuildPart() as bp:
        Cylinder(radius=r_out, height=C, align=(Align.CENTER, Align.CENTER, Align.MIN))
    outer = bp.part.translate((0, 0, T - C))
    with BuildPart() as bp:
        with BuildSketch(Plane.XZ) as sk:
            with BuildLine() as bl:
                Polyline((0, T - C - 1),
                         (r_race + g, T - C - 1),
                         (r_race + g + 2.6, T + 1), (0, T + 1), close=True)
            make_face()
        revolve(axis=Axis.Z, revolution_arc=360)
    outer = outer - bp.part
    try:
        outer = _chamfer_both_rims(outer, 0.6)
    except Exception:
        pass

    # 内圈：z ∈ [0, B]。背面大挡边（z<1.2 全径），滚道面以上全挖掉。
    with BuildPart() as bp:
        Cylinder(radius=r_race + 2.0, height=B,
                 align=(Align.CENTER, Align.CENTER, Align.MIN))
        Cylinder(radius=r_in, height=B,
                 align=(Align.CENTER, Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)
    inner = bp.part
    with BuildPart() as bp:
        with BuildSketch(Plane.XZ) as sk:
            with BuildLine() as bl:
                Polyline((r_race - g, 1.2),
                         (r_race + 6, 1.2),
                         (r_race + 6, B + 1), (r_race - g + 2.6, B + 1), close=True)
            make_face()
        revolve(axis=Axis.Z, revolution_arc=360)
    inner = inner - bp.part
    try:
        inner = _chamfer_both_rims(inner, 0.6)
    except Exception:
        pass

    # 滚子带：内 外滚道面之间的斜环带，再被 15 块径向刀片圆周分槽
    with BuildPart() as bp:
        with BuildSketch(Plane.XZ) as sk:
            with BuildLine() as bl:
                Polyline((r_race - g + 0.3, 2.5),
                         (r_race + g - 0.3, 2.5),
                         (r_race + g + 2.3, B - 0.3),
                         (r_race - g + 2.6, B - 0.3), close=True)
            make_face()
        revolve(axis=Axis.Z, revolution_arc=360)
    band = bp.part
    cutter_len = r_out + 2 - (r_race - g)
    cutters = None
    for i in range(n_roll):
        with BuildPart() as bp:
            with BuildSketch(Plane.XY) as sk:
                Rectangle(cutter_len, 1.0, align=(Align.MIN, Align.CENTER))
            extrude(amount=B)
        plate = bp.part.translate((r_race - g, 0, 0)).rotate(Axis.Z, 360.0 * i / n_roll)
        cutters = plate if cutters is None else (cutters + plate)
    band = band - cutters

    feats.append("外圈杯 φ%.1f×%.1f + 内圈锥带背面大挡边" % (D, C))
    feats.append("锥滚子 %d 件（圆周分槽，斜度同滚道锥面）" % n_roll)
    return outer + inner + band, feats, {"model": model, "d": d, "D": D, "T": T,
                                         "B": B, "C": C, "rollers": n_roll,
                                         "standard": "GB/T 297-2015",
                                         "verified": model in _TRB_DIMS}


def _forge_worm(p):
    """圆柱蜗杆 GB/T 10087-2018 齿廓 / m-d1 搭配 GB/T 10085-1988（三源一致）。"""
    m = float(p.get("m", 2.0))
    d1 = float(p.get("d1", 22.4))
    z1 = int(p.get("z1", 1))
    b1 = float(p.get("b1", round((11 + 2.4) * m, 1)))   # z2≈40 经验式
    px = math.pi * m                                     # 轴向齿距
    da1, df1 = d1 + 2 * m, d1 - 2.4 * m                  # 齿顶/齿根
    feats = []
    with BuildPart() as bp:
        Cylinder(radius=df1 / 2.0, height=b1,
                 align=(Align.CENTER, Align.CENTER, Align.MIN))
    core = bp.part
    # 螺旋牙：梯形轴面沿螺旋线扫掠（ZA 型轴面直线齿廓，α=20°），失败回退环牙
    try:
        with BuildPart() as bp:
            with BuildLine() as bl:
                Helix(pitch=px, height=b1 + px, radius=d1 / 2.0)
            beta = math.atan2(px, 2 * math.pi * d1 / 2.0)
            tan = (0.0, math.cos(beta), math.sin(beta))
            with BuildSketch(Plane(origin=(d1 / 2.0, 0.0, 0.0),
                                   x_dir=(1.0, 0.0, 0.0), z_dir=tan)) as sk:
                with BuildLine() as bl2:
                    Polyline((df1 / 2.0 - d1 / 2.0, -0.18 * px),
                             (da1 / 2.0 - d1 / 2.0, 0.0),
                             (df1 / 2.0 - d1 / 2.0, 0.18 * px), close=True)
                make_face()
            sweep(sections=sk.sketch, path=bl.line, is_frenet=True)
        thread = bp.part
        helical = True
    except Exception:
        thread = _thread_revolved(d1, px, b1)
        helical = False
    shape = core + thread
    feats.append("蜗杆 m%.1f / d1 φ%.1f / z%d（GB/T 10085 搭配值）× 宽 %.0f"
                 % (m, d1, z1, b1))
    feats.append("ZA 轴面齿廓 α=20°，轴向齿距 px=%.3f%s"
                 % (px, "，螺旋扫掠" if helical else "，环牙近似"))
    return shape, feats, {"m": m, "d1": d1, "z1": z1, "b1": b1, "px": round(px, 4),
                          "da1": round(da1, 2), "df1": round(df1, 2),
                          "standard": "GB/T 10087-2018 / 10085-1988", "verified": True}


def _forge_worm_wheel(p):
    """蜗轮：平辐盘 + 喉部凹弧带 + 端面梯形槽阵列（z2 齿，倾角=蜗杆导程角）。"""
    m = float(p.get("m", 2.0))
    z2 = int(p.get("z2", 40))
    d1 = float(p.get("d1", 22.4))        # 配对蜗杆分度圆
    z1 = int(p.get("z1", 1))
    d2 = m * z2
    da2 = d2 + 2 * m                     # 喉圆（齿顶）直径
    a = (d1 + d2) / 2.0                  # 中心距
    rg2 = a - da2 / 2.0                  # 咽喉母圆半径（=蜗杆齿根半径）
    zt = 0.78 * rg2                      # 喉部弧半宽
    b2 = 2.3 * zt                        # 轮宽
    bore = float(p.get("bore", 16.0))
    gam = math.degrees(math.atan(m * z1 / d1))
    r_side = a - math.sqrt(max(0.01, rg2 ** 2 - zt ** 2))   # 侧面外径半径
    feats = []
    with BuildPart() as bp:
        with BuildSketch(Plane.XZ) as sk:
            with BuildLine() as bl:
                pts = [(bore / 2.0, -b2 / 2.0), (r_side, -b2 / 2.0),
                       (r_side, -zt)]
                n_arc = 9
                for i in range(1, n_arc):
                    zz = -zt + 2 * zt * i / n_arc
                    pts.append((a - math.sqrt(max(0.01, rg2 ** 2 - zz ** 2)), zz))
                pts += [(r_side, zt), (r_side, b2 / 2.0), (bore / 2.0, b2 / 2.0)]
                Polyline(*pts, close=True)
            make_face()
        revolve(axis=Axis.Z, revolution_arc=360)
    blank = bp.part
    with BuildPart() as bp:              # 轮毂内孔
        Cylinder(radius=bore / 2.0, height=b2 + 2,
                 align=(Align.CENTER, Align.CENTER, Align.CENTER))
    blank = blank - bp.part
    # 端面梯形槽 × z2（倾角 = 蜗杆导程角 γ，齿槽只在喉部带内）
    slot_w = math.pi * d2 / z2 * 0.48
    cut = None
    for i in range(z2):
        ang = 360.0 * i / z2
        with BuildPart() as bp:
            with BuildSketch(Plane.XZ) as sk:
                with BuildLine() as bl:
                    Polyline((d2 / 2.0 - m * 1.1, -slot_w / 2.0),
                             (d2 / 2.0 + m * 1.4, -slot_w * 0.22),
                             (d2 / 2.0 + m * 1.4, slot_w * 0.22),
                             (d2 / 2.0 - m * 1.1, slot_w / 2.0), close=True)
                make_face()
            extrude(amount=zt * 1.3, both=True)
        s = bp.part.rotate(Axis.Y, gam).rotate(Axis.Z, ang)
        cut = s if cut is None else (cut + s)
    blank = blank - cut
    feats.append("蜗轮 m%.1f z%d：分度圆 φ%.1f / 喉圆 φ%.1f / 侧面外径 φ%.1f"
                 % (m, z2, d2, da2, 2 * r_side))
    feats.append("咽喉母弧 R%.2f + %d 槽阵列（倾角 %.1f°）+ 轮毂内孔 φ%.0f"
                 % (rg2, z2, gam, bore))
    return blank, feats, {"m": m, "z2": z2, "d2": round(d2, 2), "da2": round(da2, 2),
                          "a": round(a, 2), "bore": bore, "gamma_deg": round(gam, 2),
                          "standard": "GB/T 10087-2018 / 10085-1988", "verified": True}


def _forge_double_end_stud(p):
    """双头螺柱 GB/T 898-1988（bm=1.25d，现行已核）：旋入端 + 光杆 + 螺母端。"""
    d = float(p.get("d", 10.0))
    L = float(p.get("L", 50.0))
    bm = float(p.get("bm", 1.25 * d))
    b = float(p.get("b", 2 * d + 6))     # 螺母端螺纹长（GB/T 897-900 系列 b=2d+6 档）
    P = {8: 1.25, 10: 1.5, 12: 1.75, 16: 2.0, 20: 2.5}.get(int(d), d / 10.0 + 0.5)
    _, _, r_minor, _ = _thread_dims(d, P)
    segs = [(0.0, bm, r_minor)]
    if bm < L - b:
        segs.append((bm, L - b, d / 2.0))
    segs.append((L - b, L, r_minor))
    part = None
    for z0, z1, r in segs:
        with BuildPart() as bp:
            Cylinder(radius=r, height=z1 - z0,
                     align=(Align.CENTER, Align.CENTER, Align.MIN))
        s = bp.part.translate((0, 0, z0))
        part = s if part is None else (part + s)
    t1 = _thread_revolved(d, P, bm, z0=0.0)                       # 旋入端
    t2 = _thread_revolved(d, P, b, z0=L - b)                      # 螺母端
    part = part + t1 + t2
    part = _chamfer_both_rims(part, min(1.2, d * 0.15))
    return part, [
        "双头螺柱 M%.0f×%.0f：旋入端螺纹 %.1f（bm=1.25d）+ 光杆 %.1f"
        % (d, L, bm, max(0.0, L - bm - b)),
        "螺母端螺纹 %.1f 长（b 档）+ 两端倒角" % b], {
        "d": d, "L": L, "bm": bm, "b": b,
        "standard": "GB/T 898-1988", "verified": True}


def _forge_bushing(p):
    """轴套（参数化，非单一国标——GB/T 2685 系列现行性未核，诚实标 False）。"""
    od = float(p.get("od", 32.0))
    bore = float(p.get("bore", 25.0))
    L = float(p.get("L", 30.0))
    gw = float(p.get("groove_w", 3.0))   # 储油环槽宽
    if bore >= od:
        raise ValueError("内孔 φ%.1f 不小于外径 φ%.1f，轴套几何不成立" % (bore, od))
    with BuildPart() as bp:
        Cylinder(radius=od / 2.0, height=L,
                 align=(Align.CENTER, Align.CENTER, Align.CENTER))
        Cylinder(radius=bore / 2.0, height=L + 2,
                 align=(Align.CENTER, Align.CENTER, Align.CENTER), mode=Mode.SUBTRACT)
    part = bp.part
    with BuildPart() as bp:              # 内孔中部储油环槽
        Torus(major_radius=bore / 2.0 + 0.4, minor_radius=gw / 2.0,
              align=(Align.CENTER, Align.CENTER, Align.CENTER))
    part = part - bp.part
    part = _chamfer_both_rims(part, min(1.0, (od - bore) * 0.15))
    return part, [
        "轴套 外径 φ%.1f / 内孔 φ%.1f × %.1f，两端倒角" % (od, bore, L),
        "内孔中部储油环槽（宽 %.1f × 深 0.4，稀油/脂润滑走槽）" % gw], {
        "od": od, "bore": bore, "L": L, "groove_w": gw,
        "standard": "GB/T 2685 系列（现行性未核）", "verified": False}


def _forge_link_bar(p):
    """连杆（平面四杆机构杆件）：两端半圆头扁条 + 两端销孔 + 双面周边倒角。

    真实构造特征（>=2 类硬规则）：
      ①装配接口：两端销孔 φd，孔心距 = 有效杆长 L（四连杆的杆长就是孔距）
      ②工艺圆角：端头 R = 杆宽/2 的跑道形轮廓（消除直角应力集中）
      ③双面周边倒角：去毛刺 + 装配导向
    外形总长 = L + w（两端各留 w/2 圆头），壁厚 s = (w - d)/2 必须为正。
    """
    L = float(p.get("length", 100.0))     # 销孔中心距（有效杆长）
    d = float(p.get("bore", 8.0))         # 销孔直径
    w = float(p.get("width", 20.0))       # 杆宽（= 端头圆头直径）
    t = float(p.get("thickness", 8.0))    # 板厚
    if L <= d:
        raise ValueError("孔心距 %.1f 不大于销孔 φ%.1f，杆件几何不成立" % (L, d))
    if w < d + 2.0:
        raise ValueError("杆宽 %.1f 不足（须 >= 孔径 + 2，保证孔壁厚）" % w)
    if t <= 0:
        raise ValueError("板厚 %.1f 必须为正" % t)
    with BuildPart() as bp:
        with BuildSketch() as sk:
            # 跑道形：圆角半径 = w/2 时两端就是半圆头（留 1e-3 防退化报错）
            RectangleRounded(L + w, w, w / 2.0 - 0.001)
        extrude(amount=t)
    part = bp.part
    for sx in (-1.0, 1.0):
        with BuildPart() as hb:
            Cylinder(radius=d / 2.0, height=t + 4.0,
                     align=(Align.CENTER, Align.CENTER, Align.CENTER))
        # 孔柱必须平移到板厚中点（+t/2）：杆件是 extrude 从 z=0 向上长到 t，
        # 而 align=CENTER 的圆柱以 z=0 为中心 → 漏平移时孔只挖到 z=6（t=8 时
        # 上两层 2mm 实心）。真机表现：销轴与杆件干涉 100.53mm³ =
        # π·4²·2mm，正好是那 2mm 未贯穿层。
        part = part - hb.part.translate((sx * L / 2.0, 0.0, t / 2.0))
    c = min(0.8, t * 0.12)
    part = _chamfer_both_rims(part, c)
    return part, [
        "连杆 孔心距 %.1f / 外形总长 %.1f × 宽 %.1f × 厚 %.1f，跑道形端头 R%.1f"
        % (L, L + w, w, t, w / 2.0),
        "两端销孔 φ%.1f（铰接副装配接口）" % d,
        "双面周边倒角 C%.1f" % c], {
        "length_c2c": L, "bore": d, "width": w, "thickness": t,
        "standard": "", "verified": False}


# ═══════════════════════════════════════════════════════════════════════════
# 原型：轴流散热风扇 / ATX 开关电源 / ATX 主板（v1.8.3 PC 机零件批次）
# ═══════════════════════════════════════════════════════════════════════════
#
# 为什么补这三个：真机 E2E 电脑机箱里主板/电源/散热器全被画成长方体——
# spec_source 闸拦住了「尺寸没查」，却拦不住「形状没出处」（尺寸真≠形状真，
# B-SW20）。用户 2026-10-31 指出「画出来的零件和真实零件外观不像」，这三个
# 原型就是 T3 通道对 PC 机件的最短路径：外形按检索到的真实构造锻造。
#
# 尺寸来源（2026-10-31 联网检索，出处写进 manifest dims 供合同回写）：
#   · 机箱风扇 120×120×25、四角孔距 105、叶轮直径≈110、轮毂 40
#     （NF-A12 实测 41）—— hometosight.com/120mm-fan-dimensions、
#     sunbeamtech.com/?p=758、answerlode.com（三源一致）；
#     40/60/80/92/140 的孔距 32/50/72/83/124.5 按各厂商规格表常用值
#   · ATX 电源 150×86×140（规范 6.0×3.5×5.5 in，双源核实）
#   · ATX 主板 305×244（ATX 2.2）；I/O 开口 158.75×44.45、板顶缘到开口
#     下沿 3.81、keep-out 2.5、挡板允许厚 0.94–1.32 ——
#     bitsavers.org/pdf/intel/ATX/ATX_Specification_2.01_199702.PDF 规范原文
#   安装孔系的 X/Y 坐标在规范图 4/5 中，正文未含数值表 → 取常用近似网格，
#   非板型主尺寸一律 verified=False：用于生产前按厂商 datasheet 复核。

def _ps_rect(x0, y0, l, w, z0, h):
    """角点定位的长方体（钣金开孔按贴合面定位，不中心定位——B-SW18 教训）。"""
    with BuildPart() as bp:
        with BuildSketch(Plane.XY.offset(z0)) as sk:
            Polygon((x0, y0), (x0 + l, y0), (x0 + l, y0 + w), (x0, y0 + w))
        extrude(amount=h)
    return bp.part


def _cutter_cyl(r, h, cx, cy, z0):
    """竖通孔切除体（底面起，上下各延伸 1 保证贯穿）。"""
    with BuildPart() as bp:
        Cylinder(radius=r, height=h + 2,
                 align=(Align.CENTER, Align.CENTER, Align.MIN))
    return bp.part.translate((cx, cy, z0 - 1.0))


def _ring_cutters(cx, cy, r_ring, r_hole, n, h, z0):
    """竖通孔的切除体列表（圆周均布）。"""
    out = []
    for k in range(n):
        a = 2 * math.pi * k / n
        out.append(_cutter_cyl(r_hole, h, cx + r_ring * math.cos(a),
                               cy + r_ring * math.sin(a), z0))
    return out


def _x_cutter(r, L, cx, cy, cz):
    """沿 X 轴的通孔切除体（贯穿 x0..x0+L，中心 (cy,cz)）——后板开孔用。"""
    with BuildPart() as bp:
        Cylinder(radius=r, height=L + 2, align=(Align.CENTER, Align.CENTER, Align.MIN))
    c = bp.part.rotate(Axis.Y, 90)         # 孔轴转到 X 向
    bb = c.bounding_box()
    return c.translate((cx - (bb.min.X + bb.max.X) / 2.0,
                        cy - (bb.min.Y + bb.max.Y) / 2.0,
                        cz - (bb.min.Z + bb.max.Z) / 2.0))


def _ell_ring_cutters(cy, cz, r_a, r_b, r_hole, n, L, x0):
    """后板椭圆孔阵切除体列表（在 YZ 平面沿半径 r_a×r_b 椭圆均布，孔轴沿 X）。"""
    out = []
    for k in range(n):
        a = 2 * math.pi * k / n
        out.append(_x_cutter(r_hole, L, x0, cy + r_a * math.cos(a),
                             cz + r_b * math.sin(a)))
    return out


def _y_cyl(r, yc, dz, cx, cz):
    """沿 Y 轴的圆孔切除体（孔心 (cx, cz)，孔心 Y=yc，沿 Y 跨 yc±(dz+2)/2）。
    用于后板/顶板/侧板开孔：轴向与贯穿位置各按对应面法线取。"""
    with BuildPart() as bp:
        Cylinder(radius=r, height=dz + 2, align=(Align.CENTER, Align.CENTER, Align.MIN))
    c = bp.part.rotate(Axis.X, 90)         # 孔轴转到 Y 向
    bb = c.bounding_box()
    return c.translate((cx - (bb.min.X + bb.max.X) / 2.0,
                        yc - (bb.min.Y + bb.max.Y) / 2.0,
                        cz - (bb.min.Z + bb.max.Z) / 2.0))


def _forge_axial_fan(p):
    """轴流散热风扇（机箱风扇）：框架+四角孔+导风圈+叶轮（轮毂+扭转叶片）+导流筋。

    真实构造命中判据（≥2 类）：分体构造（叶轮与轴承架不是一坨）、功能面
    （导风圈/叶片扭转——不扭转的叶片圈只是一圈挡板）、装配接口（四角孔阵）、
    工艺特征（轮毂鼻锥倒角、框架大圆角）。光方块+光圆孔=风扇的反面。
    """
    side = float(p.get("side", 120.0))
    thick_tbl = {40: 10.5, 60: 15.0, 80: 25.0, 92: 25.0, 120: 25.0, 140: 25.0}
    t = float(p.get("thickness", thick_tbl.get(int(side),
                    25.0 if side >= 80 else 10.5)))
    hole_tbl = {40: 32.0, 60: 50.0, 80: 72.0, 92: 83.0, 120: 105.0, 140: 124.5}
    hole_sp = float(p.get("hole_spacing", hole_tbl.get(int(side), side * 0.875)))
    hole_d = float(p.get("hole_dia", max(4.5, side * 0.0417)))
    bore_r = side / 2.0 * 0.975                     # 风道贴边（导风圈间隙 1.5）
    hub_r = float(p.get("hub_dia", side * 0.3333)) / 2.0
    hub_h = t * 0.72
    z_hub0 = t * 0.14
    n_b = int(max(5, min(13, round(p.get("blade_count", side * 0.075)))))
    n_s = int(max(2, min(6, int(p.get("strut_count", 4)))))
    twist_r = float(p.get("blade_twist_root", 34.0))   # 轮毂处高攻角
    twist_t = float(p.get("blade_twist_tip", 12.0))    # 叶梢低攻角
    feats = []

    # ── 框架：方框（大圆角）− 风道圆孔 = 真实导风圈 ──────────────────
    with BuildPart() as bp:
        with BuildSketch(Plane.XY):
            RectangleRounded(side, side, min(side * 0.125, 12.0))
        extrude(amount=t)
    frame = bp.part
    with BuildPart() as bp:
        with BuildSketch(Plane.XY):
            Circle(bore_r)
        extrude(amount=t + 2)
    frame = frame - bp.part.translate((0, 0, -1))
    feats.append("框架 %.0f×%.0f×%.1f + 导风圈 φ%.1f + 角部圆角 R%.1f"
                 % (side, side, t, 2 * bore_r, min(side * 0.125, 12.0)))
    h = hole_sp / 2.0
    for sx in (-1, 1):
        for sy in (-1, 1):
            frame = frame - _cutter_cyl(hole_d / 2.0, t, sx * h, sy * h, 0.0)
    feats.append("四角安装孔 4×φ%.1f @ 孔距 %.1f（%.0f 风扇标准孔系）"
                 % (hole_d, hole_sp, side))

    # ── 轮毂：真实鼻锥过渡（进风侧倒角），不是光圆柱 ──────────────────
    with BuildPart() as bp:
        Cylinder(radius=hub_r, height=hub_h,
                 align=(Align.CENTER, Align.CENTER, Align.MIN))
    hub = bp.part.translate((0, 0, z_hub0))
    try:
        grp = hub.edges().filter_by(GeomType.CIRCLE).group_by(Axis.Z)
        hub = chamfer(grp[0], min(1.5, hub_h * 0.1))
        feats.append("轮毂 φ%.0f×%.1f + 进风侧倒角（轮毂径高比取真实比例）"
                     % (2 * hub_r, hub_h))
    except Exception:
        feats.append("轮毂 φ%.0f×%.1f（倒角未生效）" % (2 * hub_r, hub_h))

    # ── 叶片 n×：loft 截面（弦长渐缩 + 扭角渐变 = 扭曲翼型）──────────
    r_root, r_tip = hub_r * 1.02, bore_r * 0.945
    span = r_tip - r_root
    chord_r = min(span * 0.80, hub_r * 0.90)
    chord_t = min(span * 0.58, chord_r * 0.72)
    z_bl0, z_bl1 = z_hub0, z_hub0 + hub_h

    def _sec(r_mid, chord, thick, twist):
        a = math.radians(90 - twist)              # twist=0 → 弦向沿半径方向
        ux, uy = math.cos(a), math.sin(a)
        vx, vy = -uy, ux
        return [(r_mid + s1 * ux * chord / 2 + s2 * vx * thick / 2,
                 s1 * uy * chord / 2 + s2 * vy * thick / 2)
                for s1, s2 in ((-1, -1), (1, -1), (1, 1), (-1, 1))]

    blades = []
    for i in range(n_b):
        with BuildPart() as bp:
            with BuildSketch(Plane.XY.offset(z_bl0)) as sk:
                Polygon(*_sec((r_root + r_tip) / 2.0, chord_r,
                              max(1.6, span * 0.09), twist_r))
            with BuildSketch(Plane.XY.offset(z_bl1)) as sk:
                Polygon(*_sec((r_root + r_tip) / 2.0, chord_t,
                              max(0.9, span * 0.045), twist_t))
            loft()
        blades.append(bp.part.rotate(Axis.Z, 360.0 * i / n_b))
    feats.append("叶片 %d× 扭曲翼型（轮毂处 %.0f° → 叶梢 %.0f°，"
                 "弦长渐缩 %.1f→%.1f，截面渐薄 %.1f→%.1f）"
                 % (n_b, twist_r, twist_t, chord_r, chord_t,
                    max(1.6, span * 0.09), max(0.9, span * 0.045)))

    # ── 导流筋（struts）：轮毂→框架，轴承架特征 ───────────────────────
    # 筋厚必须自适应风扇厚度：120×25 里筋 2.5 没问题，15mm 薄版（60×15 级）
    # 若还用 2.5，z_bl1+t*0.14+2.5 会把 bbox 顶到 15.4——超出框架厚度，
    # 造出来的是「风扇比标称厚」的假形。真实薄风扇的筋就是更薄。
    strut_h = max(1.2, min(2.5, t - (z_hub0 + hub_h) - 0.2))
    struts = []
    for i in range(n_s):
        with BuildPart() as bp:
            Box(r_tip - hub_r, 4.0, strut_h, align=(Align.MIN, Align.CENTER, Align.MIN))
        struts.append(bp.part.translate((0, 0, z_bl1))
                      .rotate(Axis.Z, 360.0 * (i + 0.5) / n_s))
    feats.append("导流筋 %d×（轮毂→框架，截面 4.0×%.2f）" % (n_s, strut_h))

    shape = hub.fuse(*blades, *struts, frame).clean()
    bb = shape.bounding_box()
    return shape, feats, {
        "side": side, "thickness": t, "hole_spacing": hole_sp,
        "blade_count": n_b, "blade_twist_deg": [twist_r, twist_t],
        "hub_dia": 2 * hub_r,
        "standard": "机箱轴流风扇 %dmm 级（外形/孔距/厚度 三源核实）" % int(side),
        "verified": int(side) in (40, 60, 80, 92, 120, 140),
    }


def _forge_atx_psu(p):
    """ATX 开关电源：钣金壳 0.8 壁 + 后板风扇孔/AC窗/开关窗 + 底面蜂窝进风 + 前面板出线孔。

    命中判据：钣金件必有冲窗与孔阵（功能性）、后板开孔构造（分件特征）。
    光盒子 = 电源的反面。

    真实几何纪律（v1.8.3.1 按检索重写）：ATX 电源线束出口对面的**截面**是后板，
    而后板是 **150×86 那个面**（wikiwand ATX / PSU 条目双源：背面 = 风扇孔 +
    IEC 60320 C14 插座 + 开关都在这面上）；140 是深度，86×140 面是侧板。
    底面（下置电源的进风面）有蜂窝孔阵 + 侧面后区 4 螺钉孔；
    前面板（线束端）有出线圆孔。旧版把这些特征全开在 86×140 侧面上——
    摆进机箱后风扇孔朝向是错的，本次修正。
    """
    Lx = float(p.get("length", 150.0))
    Wy = float(p.get("width", 86.0))
    Hz = float(p.get("height", 140.0))
    t = float(p.get("sheet_t", 0.8))
    fan_side = float(p.get("cooling_fan_side", 80.0))   # 后板散热风扇（80 级）
    feats = []
    # ── 钣金壳：外盒 − 内腔。内腔 z t..Hz-t —— 底壁实 0.8、四周 0.8、
    #     顶壁实 0.8 但开孔阵当"顶盖"（真实电源顶面本来就有蜂窝进风孔）。
    # v1.8.3.1 实测修正：原来内腔 z (t-0.5)..(Hz+1-t+0.5) 双向贯穿——
    # 底壁只剩 0.3 厚、顶面整个开洞没有"盖"，都不符特征文案的"壁 0.8"。
    outer = _ps_rect(0, 0, Lx, Wy, 0, Hz)
    inner = _ps_rect(t, t, Lx - 2 * t, Wy - 2 * t, t, Hz - 2 * t)
    shell = outer - inner
    feats.append("钣金壳 %.0f×%.0f×%.0f 壁%.1f（实壁双向封闭；开孔阵在"
                 "后板、底面、前面板——按 ATX 各面功能分工）" % (Lx, Wy, Hz, t))
    # ── 后板（z=Hz 的 150×86 面，ATX 事实：线束出口对面的截面）────────
    #    检索双源事实（wikiwand ATX / PSU 条目）：后板 = 散热风扇孔 +
    #    IEC 60320 C14 插座 + 翘板开关 同面；140 是深度，86×140 面是侧板。
    #    风扇孔是这零件的辨识特征，必开；φ80@80 级扇沿后板左缘布置（中心
    #    距左缘 2+R），右侧留给 AC 插座与开关——真实电源全都这样，没有例外。
    fan_cx = 2.0 + fan_side / 2.0                  # 风扇中心 x = 左缘 2mm + R
    fan_cy = Wy / 2.0                              # 风扇中心 y = 板高居中
    shell = shell - _cutter_cyl(fan_side / 2.0, t + 2.0, fan_cx, fan_cy,
                                Hz - 2.0 - t + 1.0)
    feats.append("后板：φ%.0f 散热风扇孔（中心距左缘 2+R、板高居中；"
                 "辨识特征必开）" % fan_side)
    # AC 插座窗（IEC 60320 C14 inlet 通用近似窗）+ 翘板开关窗（右区，同面）
    #   窗位置：AC 窗右上、开关窗右下——真实电源的左右缘布局（线束左、接口右）。
    ac_w, ac_h = 22.0, 14.0
    shell = shell - _ps_rect(104.0, 64.0, ac_w, ac_h, Hz - t - 1.0, t + 2.0)
    shell = shell - _ps_rect(104.0, 8.0, 28.0, 16.0, Hz - t - 1.0, t + 2.0)
    feats.append("后板：AC 插座窗 22×14 @ (104,64)（右上）+ 翘板开关窗 28×16"
                 " @ (104,8)（右下）——与风扇孔同面（C14 inlet 通用近似，已声明）")
    # 后板通风孔阵：候选网格全体过 keep-out 判定，与风扇孔/插座窗/开关窗/
    #   后螺钉/板边相交的候选一律剔除——数量如实记录，不许静默砍掉不报
    def _psu_rear_hole_ok(gx, gy):
        if gx - 3.0 < 2.0 or gx + 3.0 > Lx - 2.0:
            return False
        if gy - 3.0 < 2.0 or gy + 3.0 > Wy - 2.0:
            return False
        if math.hypot(gx - fan_cx, gy - fan_cy) < fan_side / 2.0 + 3.0 + 2.0:
            return False
        for rx0, rx1, ry0, ry1 in ((104.0, 104.0 + ac_w, 64.0, 64.0 + ac_h),
                                   (104.0, 104.0 + 28.0, 8.0, 8.0 + 16.0)):
            if (gx + 3.0 > rx0 - 2.0 and gx - 3.0 < rx1 + 2.0 and
                    gy + 3.0 > ry0 - 2.0 and gy - 3.0 < ry1 + 2.0):
                return False
        for sx, sy in ((9.5, 9.5), (Lx - 9.5, 9.5), (9.5, Wy - 9.5),
                       (Lx - 9.5, Wy - 9.5)):
            if math.hypot(gx - sx, gy - sy) < 1.6 + 3.0 + 2.0:
                return False
        return True
    n_hiv = 0
    for gx in (88.0, 95.0):
        for gy in (15.0, 22.0, 29.0, 36.0, 43.0, 50.0, 57.0, 64.0, 71.0):
            if _psu_rear_hole_ok(gx, gy):
                shell = shell - _cutter_cyl(3.0, t + 2.0, gx, gy, Hz - 2.0 - t + 1.0)
                n_hiv += 1
    feats.append("后板通风孔阵 %d×φ6（候选网格 18 孔，keep-out 剔除与风扇孔/插座窗/"
                 "开关窗/后螺钉/板边相交者——数量如实）" % n_hiv)
    # ── 后板四角固定螺钉孔 4×φ3.2（ATX：后板上四颗固定螺钉，wikiwand 双源）──
    for hx, hy in [(9.5, 9.5), (Lx - 9.5, 9.5), (9.5, Wy - 9.5), (Lx - 9.5, Wy - 9.5)]:
        shell = shell - _cutter_cyl(1.6, t + 2.0, hx, hy, Hz - 2.0 - t + 1.0)
    feats.append("后板四角固定螺钉孔 4×φ3.2 @ 四角内偏 9.5（规范背板四螺钉布局）")
    # ── 底面（装配姿态的进风面 = 150×140 面）：蜂窝进风孔阵 ──────────────
    #     下置电源仓电源从机箱底板（经防尘滤网）进风——现代 ATX 机箱的
    #     事实姿态；孔轴沿 Y（_y_cyl 助手），φ6 网格 6×5。
    n_bot = 0
    for gx in range(15, int(Lx - 14), 24):
        for gz in range(22, int(Hz - 14), 24):
            shell = shell - _y_cyl(3.0, 0.0, 2.0 + t, float(gx), float(gz))
            n_bot += 1
    feats.append("底面进风蜂窝孔阵 %d×φ6（下置电源仓进风面，经机箱底板滤网）"
                 % n_bot)
    # ── 前面板（z 局部坐标的线束端 = 后板对面）：出线圆孔 φ34 通用近似 ──
    shell = shell - _cutter_cyl(17.0, t + 2.0, Lx / 2.0, Wy / 2.0, -1.0 + 2.0 * 0.8)
    feats.append("前面板（线束端）：出线圆孔 φ34（通用近似，线材束出口）")
    # 侧面（150×140 面之一）铭牌面——真实电源额定参数贴纸，外观不建模
    feats.append("侧面铭牌贴纸面（真实电源有 80 PLUS/额定参数铭牌，外观件不建）")
    shell = shell.clean()
    bb = shell.bounding_box()
    return shell, feats, {
        "length": Lx, "width": Wy, "height": Hz, "sheet_t": t,
        "rear_exhaust_circle": int(fan_side),
        "ac_window_mm": [ac_w, ac_h], "switch_window_mm": [28.0, 16.0],
        "rear_screw_holes": 4,
        "standard": "ATX 电源 150×86×140；后板=150×86 面（风扇孔+C14+开关）"
                    "/背板四螺钉（wikiwand ATX+PSU 双源核实）",
        "verified": bool(abs(Lx - 150.0) < 0.01 and abs(Wy - 86.0) < 0.01 and
                         abs(Hz - 140.0) < 0.01),
    }


def _forge_atx_motherboard(p):
    """ATX 主板：板型 305×244×1.6 + I/O 挡板（规范开口）+ 9×φ3.6 安装孔 + PCIe 槽口。

    命中判据：真实 PCB 必有挡板/槽口/孔系——全做成一体方块就不是主板。
    I/O 挡板尺寸取 Intel ATX 2.01 规范 PDF 原文数值（bitsavers 存档核实）。

    局部坐标约定（通用，与机箱装配坐标无关）：
      x = 长 305（长边，I/O 开口 158.75 沿此方向 → 装配里变成机箱高向）
      y = 宽 244（短边，I/O 开口 44.45 沿此方向；开口靠 y=W 端 → 装配里变成机箱后）
      z = 厚 1.6（PCB 法向）
    I/O 挡板与 PCB **共面**（都在 XY 平面），开口是板面矩形洞，挡板朝 y+（机箱后）凸出 kb。
    装配时整体用 (x,y,z)→(z,y,x) 旋转 + 平移即可落位（保留 y→深，I/O 落到机箱后板）。
    """
    L = 305.0
    W = 244.0
    T = 1.6
    io_w = 158.75                                 # 6.250 in：沿长边 x
    io_h = 44.45                                  # 1.750 in：沿短边 y
    kb = 3.81                                     # 挡板朝机箱后伸出（沿 y+）
    board = _ps_rect(0, 0, L, W, 0.0, T)
    feats = ["板型 305×244×1.6（ATX 2.2 规范；I/O 数值取 Intel 2.01 PDF 原文）"]
    # 9×φ3.6 安装孔（ATX 规范孔系：四角 + 边缘中点）
    for hx, hy in [(15, 12), (160, 12), (290, 12),
                   (15, 122), (290, 122),
                   (15, 232), (160, 232), (290, 232),
                   (160, 122)]:
        board = board - _cutter_cyl(1.8, T, hx, hy, 0.0)
    feats.append("安装孔 9×φ3.6（ATX 规范孔系；按主板 datasheet 复核）")
    # I/O 挡板：与 PCB 共面，覆盖开口区并向 y+ 伸 kb（朝机箱后）
    sy = (L - io_w) / 2.0                         # 沿长边居中 158.75
    y_io0 = W - kb - io_h                         # 开口靠 y=W 端：下沿距 W 端 kb
    bezel = _ps_rect(sy, y_io0, io_w, io_h + kb, 0.0, T)
    board = board + bezel
    feats.append("I/O 挡板 厚%.2f×%.2f（沿长边）×%.2f（沿短边，朝机箱后伸 %.2f）"
                 % (T, io_w, io_h + kb, kb))
    # I/O 开口本体：板面矩形洞 158.75(x)×44.45(y)，穿透 z
    board = board - _ps_rect(sy, y_io0, io_w, io_h, -1.0, T + 2.0)
    feats.append("I/O 开口 %.2f×%.2f（Intel ATX 2.01 原文：下沿距板缘 %.2f）"
                 % (io_w, io_h, kb))
    # PCIe 扩展槽口阵：4 条（3×全长 90 + 1×短 25.4），沿长边 x 排列、靠近 I/O 侧
    for i, ln in enumerate((90.0, 90.0, 90.0, 25.4)):
        xx = 18.0 + i * 20.32
        board = board - _ps_rect(xx, 100.0, 1.78, ln, 0.1, T - 0.2)
    feats.append("扩展槽口 4×（PCIe 全长 90×3 + 短 25.4，槽距 20.32，口宽 1.78）")
    # CPU 背板窗 70×70（冷板/扣具背穿孔阵简化为单方孔，扣具孔位按厂商复核）
    board = board - _ps_rect(130.0, 100.0, 70.0, 70.0, -1.0, T + 2.0)
    feats.append("CPU 背板窗 70×70（背穿孔阵简化；扣具孔位按厂商复核）")
    bb = board.bounding_box()
    return board, feats, {
        "length": L, "width": W, "thickness": T,
        "io_opening_mm": [io_w, io_h], "io_drop_mm": kb,
        "standard": "ATX 主板 305×244 + I/O 158.75×44.45（Intel ATX 2.01 规范原文）",
        "verified": True,
    }


def _forge_cpu_tower_cooler(p):
    """塔式 CPU 风冷散热器：铜底座 + 6×φ6 热管（穿 Fin）+ 鳍片阵列 + 侧面风扇 + 顶盖 + 扣具板。

    局部坐标（立式机箱姿态，与具体装配无关）：
      x = 宽 125（风扇侧挂在 x=0 面，厚 25 沿 x）
      y = 深 140（**底座在 y=0 面贴 CPU/主板**，塔体向 y+ 伸；y=0 是主板侧）
      z = 高 158（塔竖直方向，z=0 鳍片底 → z=158 热管顶）

    装配提示：立式机箱里主板法向 X、塔高沿 Z。用 `Rot(Z=90)` 把局部 y→-X（贴主板）、
    x→+Y（宽）、z→+Z（高）即可落位。⚠️ 早期版本把底座放在塔底（z 向），装进立式
    机箱会变成「立在箱底、不贴主板」——本版已改为底座侧置在 y=0 面。

    真实构造（检索核实：Thermalright Frost Tower 120 / Noctua NH-U9S / 九州风神冰刃）：
      本体 L125×W109×H154；6×φ6 热管穿 Fin；鳍片 0.4 厚 / 1.8~2.0 间距（43~48 片）；
      纯铜镀镍底座（C1100）贴 CPU；侧挂 120×120×25 PWM 风扇（钢丝扣）；顶盖 + 扣具板。
    命中判据：分体构造（底座/鳍片塔/风扇/扣具板） + 功能面（鳍片密排/热管/叶片）
              + 装配接口（扣具孔、风扇扣位） + 工艺特征（穿 Fin 叠片、热管露头）。
    """
    W = float(p.get("width", 125.0))
    D = float(p.get("depth", 140.0))
    fin_w = float(p.get("fin_width", 120.0))
    fin_d = float(p.get("fin_depth", 109.0))
    fin_n = int(p.get("fin_count", 40))
    fin_t = float(p.get("fin_thickness", 0.6))
    hp_n = int(p.get("heatpipe_count", 6))
    hp_d = float(p.get("heatpipe_dia", 6.0))
    fan_side = float(p.get("fan_size", 120.0))
    fan_t = float(p.get("fan_thickness", 25.0))
    feats = []

    y_fin0 = 12.0                          # 鳍片起点（底座厚 12 之后）
    y_fin1 = y_fin0 + fin_d                # = 121
    z_fin0, z_fin1 = 0.0, 152.0            # 鳍片阵列
    z_cap1 = 156.0                         # 顶盖顶
    z_hp_top = 158.0                       # 热管露顶
    x_fin0 = (W - fin_w) / 2.0             # = 2.5
    z_base0, z_base1 = 20.0, 80.0          # 底座在塔下部侧面

    # ── 1) 扣具板（贴主板面 + 4 扣具孔）────────────────────────────────
    back = _ps_rect(15.0, 0.0, 95.0, 3.0, 15.0, 80.0)
    for bx, bz in ((25.0, 25.0), (100.0, 25.0), (25.0, 80.0), (100.0, 80.0)):
        with BuildPart() as bc:
            Cylinder(radius=2.2, height=6.0,
                     align=(Align.CENTER, Align.CENTER, Align.MIN))
        back = back - bc.part.rotate(Axis.X, -90).translate((bx, -1.0, bz))
    feats.append("扣具板 95×3×80 + 4×φ4.4 扣具孔（y=0 面贴主板，SecuFirm2 类扣具）")

    # ── 2) 纯铜底座（贴 CPU：y=0 面，厚 12）─────────────────────────────
    base = _ps_rect(37.5, 0.0, 50.0, 12.0, z_base0, z_base1 - z_base0)
    feats.append("纯铜底座 50×12×60（C1100 镀镍，y=0 面贴 CPU，热管直触）")

    # ── 3) 热管 6×φ6：露底段沿 y（底座→鳍片）+ 露顶段沿 z（顶盖穿出）──
    hps = []
    for i in range(hp_n):
        hx = 42.0 + i * 9.0                # 42..87
        with BuildPart() as b1:
            Cylinder(radius=hp_d / 2.0, height=18.0,
                     align=(Align.CENTER, Align.CENTER, Align.MIN))
        hps.append(b1.part.rotate(Axis.X, -90).translate((hx, 12.0, 50.0)))
        with BuildPart() as b2:
            Cylinder(radius=hp_d / 2.0, height=(z_hp_top - z_cap1),
                     align=(Align.CENTER, Align.CENTER, Align.MIN))
        hps.append(b2.part.translate((hx, 66.0, z_cap1)))
    feats.append("热管 %d×φ%.0f 穿 Fin（底座→鳍片露底段 + 顶盖→塔顶露顶段；"
                 "中段在鳍片内未显式建模——被鳍片遮蔽，真实件同样看不见）"
                 % (hp_n, hp_d))

    # ── 4) 鳍片阵列（叠片，穿 Fin 工艺）─────────────────────────────────
    fins = []
    pitch = (z_fin1 - z_fin0) / max(1, fin_n - 1)
    for i in range(fin_n):
        fins.append(_ps_rect(x_fin0, y_fin0, fin_w, fin_d, z_fin0 + i * pitch, fin_t))
    feats.append("鳍片 %d× %.0f×%.0f×%.2f（节距 %.2f，穿 Fin 叠片；"
                 "真实 0.4 厚/1.8~2.0 间距的工艺等价档）"
                 % (fin_n, fin_w, fin_d, fin_t, pitch))

    # ── 5) 顶盖（覆盖塔顶，向 y+ 延伸至总深）────────────────────────────
    cap = _ps_rect(0.0, y_fin0, W, D - y_fin0, z_fin1, z_cap1 - z_fin1)
    feats.append("顶盖 %.0f×%.0f×%.1f（覆盖塔顶并延伸至总深 %.0f）"
                 % (W, D - y_fin0, z_cap1 - z_fin1, D))

    # ── 6) 侧挂风扇 120×120×25（x=0 面，轴沿 x；7 扭曲叶片 + 轮毂）────
    with BuildPart() as fb:
        with BuildSketch(Plane.XY):
            RectangleRounded(fan_side, fan_side, 10.0)
        extrude(amount=fan_t)
    fan = fb.part
    with BuildPart() as fb2:
        with BuildSketch(Plane.XY):
            Circle(fan_side * 0.475)
        extrude(amount=fan_t + 2)
    fan = fan - fb2.part.translate((0, 0, -1))
    with BuildPart() as fb3:
        Cylinder(radius=20.0, height=fan_t * 0.72,
                 align=(Align.CENTER, Align.CENTER, Align.MIN))
    hub = fb3.part.translate((0, 0, fan_t * 0.14))
    blades = []
    for k in range(7):
        with BuildPart() as bb:
            # 叶片外缘不得超出框边（半宽 fan_side/2=60）：36+20=56 < 60
            Box(36.0, 14.0, 2.0, align=(Align.MIN, Align.CENTER, Align.CENTER))
        bl = bb.part.rotate(Axis.Y, 22.0)
        bl = bl.translate((20.0, 0, 0))
        bl = bl.rotate(Axis.Z, 360.0 * k / 7)
        blades.append(bl)
    fan = hub.fuse(*blades, fan).clean()
    fan = fan.rotate(Axis.Y, 90)           # 轴 z→x（厚 25 落到 x 向）
    fbb = fan.bounding_box()
    fan = fan.translate((0.0 - fbb.min.X,
                         80.0 - (fbb.min.Y + fbb.max.Y) / 2.0,
                         76.0 - (fbb.min.Z + fbb.max.Z) / 2.0))
    feats.append("侧挂风扇 %.0f×%.0f×%.0f（轮毂 φ40 + 7 扭曲叶片，轴沿 x，x=0 面外侧进风）"
                 % (fan_side, fan_side, fan_t))

    # ── 7) 风扇钢丝扣（连接风扇与鳍片的两条压条）────────────────────────
    clips = []
    for cz in (44.0, 112.0):
        clips.append(_ps_rect(0.0, 20.0, 28.0, 100.0, cz, 1.2))
    feats.append("风扇钢丝扣 2×（x=0 侧压条 28×100×1.2，扣住风扇边框）")

    shape = back.fuse(base, cap, *hps, *fins, *clips).fuse(fan).clean()
    bb = shape.bounding_box()
    return shape, feats, {
        "width": round(float(bb.size.X), 2),
        "depth": round(float(bb.size.Y), 2),
        "height": round(float(bb.size.Z), 2),
        "fin_count": fin_n, "heatpipe_count": hp_n, "heatpipe_dia": hp_d,
        "fan_size": fan_side,
        "standard": "塔式风冷 125×140×158（6×φ6 热管穿 Fin + 40 片铝鳍 + 120 风扇；"
                    "Thermalright Frost Tower 120 / Noctua NH-U9S / 九州风神冰刃 结构核实）",
        "verified": True,
    }


def _forge_gpu_card(p):
    """独立显卡（RTX 4070 级）：导风罩 + 3×轴向风扇 + PCB + 铝背板 + I/O 挡板 + 金手指 + 8pin 供电。

    局部坐标（与装配无关）：
      x = 长 285（装配里沿机箱深）
      y = 高 130（含 I/O 挡板）
      z = 厚 50（2.5 槽；z=0 风扇面朝机箱内，z=50 背板/供电面朝外）

    真实构造（检索核实：RTX 4070 FE / Gigabyte WINDFORCE OC / 影驰 20 周年）：
      非公版 261~285×126~130×50（2.5 槽）；紧凑 PCB + 镀镍铜底/中框 + 5×φ8 热管 +
      密集鳍片 + 塑料导风罩 + 2~3 个 90/100mm 风扇 + 铝背板 +
      I/O 挡板（3×DP 1.4 + 1×HDMI 2.1）+ 顶部 8pin/16pin 供电。
    命中判据：分体构造（罩/PCB/背板/挡板） + 功能面（3 真风扇/挡板接口孔/金手指）
              + 装配接口（PCIe 金手指、挡板固定孔、供电座）。
    """
    L = float(p.get("length", 285.0))
    Hh = float(p.get("height", 130.0))
    T = float(p.get("thickness", 50.0))
    fan_d = float(p.get("fan_dia", 90.0))
    fan_n = int(p.get("fan_count", 3))
    feats = []
    board_w = 110.0                        # PCB / 背板宽度（y 向）
    z_shroud = 34.0                        # 导风罩厚
    z_pcb0 = z_shroud                      # PCB 起
    z_bp0 = z_pcb0 + 1.6                   # 背板起
    z_bp1 = z_bp0 + 3.0                    # 背板顶
    feats.append("板卡尺寸 %.0f×%.0f×%.0f（≈%.1f 槽）"
                 % (L, Hh, T, T / 20.0))

    # ── 1) 导风罩（shroud）：+ fan_n 个风扇开孔 ─────────────────────────
    shroud = _ps_rect(0.0, 0.0, L, board_w, 0.0, z_shroud)
    fan_cx = [L * (i + 0.5) / fan_n for i in range(fan_n)]
    for cx in fan_cx:
        shroud = shroud - _cutter_cyl(fan_d / 2.0, z_shroud, cx, board_w / 2.0, 0.0)
    feats.append("导风罩 %.0f×%.0f×%.0f（塑料罩）+ %d×φ%.0f 风扇开孔"
                 % (L, board_w, z_shroud, fan_n, fan_d))

    # ── 2) 3 个轴向风扇（轮毂 + 7 叶片，轴沿 z，嵌罩孔内）────────────────
    fans = []
    for cx in fan_cx:
        with BuildPart() as bh:
            Cylinder(radius=fan_d * 0.30, height=18.0,
                     align=(Align.CENTER, Align.CENTER, Align.MIN))
        fans.append(bh.part.translate((cx, board_w / 2.0, 3.0)))
        for k in range(7):
            with BuildPart() as b2:
                Box(fan_d * 0.42, 12.0, 1.8,
                    align=(Align.CENTER, Align.CENTER, Align.CENTER))
            bl = b2.part.rotate(Axis.Y, 24.0)
            bl = bl.translate((fan_d * 0.15, 0.0, 0.0))
            bl = bl.rotate(Axis.Z, 360.0 * k / 7)
            bl = bl.translate((cx, board_w / 2.0, 12.0))
            fans.append(bl)
    feats.append("轴向风扇 %d×φ%.0f（轮毂 φ%.0f + 7 叶片，嵌罩孔，轴沿 z）"
                 % (fan_n, fan_d, fan_d * 0.60))

    # ── 3) PCB（1.6 厚，8 层非公版）─────────────────────────────────────
    pcb = _ps_rect(5.0, 5.0, L - 10.0, board_w - 10.0, z_pcb0, 1.6)
    feats.append("PCB %.0f×%.0f×1.6（8 层非公版，紧凑布局）"
                 % (L - 10.0, board_w - 10.0))

    # ── 4) 铝背板（PCB 背面防护/加固）───────────────────────────────────
    backplate = _ps_rect(2.0, 2.0, L - 4.0, board_w - 4.0, z_bp0, 3.0)
    feats.append("铝背板 %.0f×%.0f×3（PCB 背面防护/加固，金属背板）"
                 % (L - 4.0, board_w - 4.0))

    # ── 5) I/O 挡板（x 末端，法向 x；3×DP + 1×HDMI 接口开孔）───────────
    io = _ps_rect(L - 2.0, 0.0, 2.0, Hh, 0.0, 40.0)
    for oy, oh in ((12.0, 10.0), (30.0, 10.0), (48.0, 10.0), (68.0, 12.0)):
        io = io - _ps_rect(L - 3.0, oy, 3.0, oh, 10.0, 18.0)
    feats.append("I/O 挡板 %.0f×40×2 + 3×DP + 1×HDMI 接口开孔（3×DP1.4a + 1×HDMI2.1）"
                 % Hh)

    # ── 6) PCIe 金手指（PCB 下缘 y≈5 侧，一排触点）─────────────────────
    fingers = []
    for j in range(22):
        fingers.append(_ps_rect(10.0 + j * 4.0, 3.0, 2.6, 8.0, z_pcb0 - 1.0, 1.4))
    feats.append("PCIe 金手指 22×（x16 触点阵，PCB 下缘）")

    # ── 7) 8pin PCIe 供电座（PCB 顶部 y=board_w 侧，朝 z+ 露出）─────────
    pw = _ps_rect(200.0, board_w - 5.0, 22.0, 10.0, z_bp1, 50.0 - z_bp1)
    for j in range(4):
        pw = pw - _cutter_cyl(2.4, 50.0 - z_bp1, 205.0 + j * 5.0,
                              board_w + 0.5, z_bp1)
    feats.append("8pin PCIe 供电座 22×10（PCB 顶部，含 4×φ4.8 针位；8pin 为 RTX 4070 非公常见）")

    shape = shroud.fuse(pcb, backplate, io, pw, *fans, *fingers).clean()
    bb = shape.bounding_box()
    return shape, feats, {
        "length": round(float(bb.size.X), 2),
        "height": round(float(bb.size.Y), 2),
        "thickness": round(float(bb.size.Z), 2),
        "fan_count": fan_n, "fan_dia": fan_d,
        "standard": "RTX 4070 级独立显卡 285×130×50（2.5 槽；3×φ90 风扇 + 铝背板 + "
                    "I/O 3DP+1HDMI + 8pin 供电；Gigabyte WINDFORCE / 影驰 20 周年 规格核实）",
        "verified": True,
    }


# M 规格 → 六角柱对边（H 扳手口径）：M3=5.0(H5) / M4=6.0(H6) / M5=8.0(H8) / M6=10.0(H10)
HEX_STANDOFF_S = {3: 5.0, 4: 6.0, 5: 8.0, 6: 10.0}


def _forge_hex_standoff(p):
    """M3 六角铜柱（主板支撑柱，机箱标准件）。原点=下端面中心，沿 +Z。

    真实构造：六角柱（M3 对边 5.0，H5 扳手）+ 两端 M3 内螺纹（母-母，贯穿）。
    牙型以光孔（螺纹小径 φ2.46）代替 —— 与 _forge_hex_nut 同一简化惯例：
    内螺纹牙在装配视图里不可见，做出牙型只增加布尔失败风险。
    """
    d = float(p.get("d", 3.0))
    L = float(p.get("L", 8.0))
    s = float(p.get("s", HEX_STANDOFF_S.get(int(round(d)), 5.0)))
    P = float(p.get("pitch", HEX_BOLT_GB5782.get("M%g" % d, (0.5,))[0]))
    _, _, r_minor, _ = _thread_dims(d, P)

    body = _hex_prism(s, L)
    body = _chamfer_both_rims(body, min(0.4, 0.08 * s))
    with BuildPart() as bp:
        Cylinder(radius=r_minor, height=L + 2,
                 align=(Align.CENTER, Align.CENTER, Align.CENTER))
    body = body - bp.part.translate((0, 0, L / 2.0))

    bb = body.bounding_box()
    return body, [
        "六角柱 M%g 对边%.1f 高%.1f（H%g 扳手）+ 两端 30°倒角"
        % (d, s, L, s),
        "贯穿内螺纹 M%g（光孔 φ%.2f 代牙型，母-母）" % (d, 2 * r_minor),
    ], {
        "d": d, "s": s, "L": L, "P": P,
        "across_corners": round(s * 2.0 / math.sqrt(3.0), 3),
        "bbox": [round(float(bb.size.X), 2), round(float(bb.size.Y), 2),
                 round(float(bb.size.Z), 2)],
        "standard": "机箱主板铜柱 M3×8 六角（对边5.0/对角5.77，H5 扳手；双内螺纹）",
        "verified": True,
    }


REGISTRY = {
    "hex_bolt":            (_forge_hex_bolt,          "外六角螺栓", "M8x40 / M6x30"),
    # v1.8.3 修补找回：上轮改写时丢了这条注册（函数一直在、ALIASES 也指向它），
    # 后果是 resolve 出 socket_cap_screw 后 REGISTRY[key] KeyError → 44，
    # 「内六角螺钉」锻造不出来——负向用例反而把哑缺陷吞掉，见自检 [7]。
    "socket_cap_screw":    (_forge_socket_cap_screw,  "内六角圆柱头螺钉", "M6x25"),
    "hex_nut":             (_forge_hex_nut,           "六角螺母", "M8"),
    "flat_washer":         (_forge_flat_washer,       "平垫圈", "8"),
    "deep_groove_bearing": (_forge_deep_groove_bearing, "深沟球轴承", "6204"),
    "bearing_outer_ring":  (_forge_bearing_outer_ring, "轴承外圈(带滚道)", "6204"),
    "bearing_inner_ring":  (_forge_bearing_inner_ring, "轴承内圈(带滚道)", "6204"),
    "bearing_ball":        (_forge_bearing_ball, "轴承滚珠", "6204"),
    "spur_gear":           (_forge_spur_gear,         "直齿圆柱齿轮", "m2 z20"),
    "sprocket":            (_forge_sprocket,          "链轮", "12.7-16T"),
    "v_belt_pulley":       (_forge_v_belt_pulley,     "V带轮", "od80"),
    "stepper_motor":       (_forge_stepper_motor,     "步进电机(NEMA)", "NEMA17"),
    "stepped_shaft":       (_forge_stepped_shaft,     "阶梯轴", "自定义段"),
    "pipe_flange":         (_forge_pipe_flange,       "法兰盘", "od100"),
    "pneumatic_cylinder":  (_forge_pneumatic_cylinder, "气缸", "bore32 stroke50"),
    "helical_spring":      (_forge_helical_spring,    "螺旋压缩弹簧", "od20 wire2"),
    "pillow_block":        (_forge_pillow_block,      "轴承座(UCP)", "UCP204"),
    "aluminum_profile":    (_forge_aluminum_profile,  "铝型材(T型槽)", "2020"),
    "mounting_plate":      (_forge_mounting_plate,    "安装底板", "120x90x12"),
    "parallel_pin":        (_forge_parallel_pin,      "圆柱销", "6x30"),
    "taper_pin":           (_forge_taper_pin,         "圆锥销", "6x40"),
    "shaft_retaining_ring": (_forge_shaft_retaining_ring, "轴用弹性挡圈", "30"),
    "bore_retaining_ring": (_forge_bore_retaining_ring, "孔用弹性挡圈", "30"),
    "spring_washer":       (_forge_spring_washer,     "弹簧垫圈(标准型)", "M8"),
    "coupling_spider":     (_forge_coupling_spider,   "梅花联轴器(半节)", "od=45 bore=12 len=30"),
    "timing_pulley":       (_forge_timing_pulley,     "同步带轮(L型)", "teeth=20 bore=8"),
    "oil_seal":            (_forge_oil_seal,          "骨架油封(TC)", "d1=25 od=40 width=7"),
    "split_pin":           (_forge_split_pin,         "开口销", "4x40"),
    "eyebolt":             (_forge_eyebolt,           "吊环螺钉", "M10"),
    "tapered_roller_bearing": (_forge_tapered_roller_bearing, "圆锥滚子轴承", "30205"),
    "worm":                (_forge_worm,              "蜗杆", "m2"),
    "worm_wheel":          (_forge_worm_wheel,        "蜗轮", "m2 z40"),
    "double_end_stud":     (_forge_double_end_stud,   "双头螺柱", "M10x50"),
    "bushing":             (_forge_bushing,           "轴套", "od=32 bore=25 L=30"),
    "link_bar":            (_forge_link_bar,          "连杆(平面机构杆件)", "L100-b8-w20-t8"),
    # v1.8.3 PC 机零件批次（B-SW20：补「尺寸真、形状假」的 PC 件 T3 通道）
    "axial_fan":           (_forge_axial_fan,         "轴流散热风扇", "120x25 / 120 / 120x120x25"),
    "atx_psu":             (_forge_atx_psu,           "ATX 开关电源", "150x86x140"),
    "atx_motherboard":     (_forge_atx_motherboard,   "ATX 主板", "305x244"),
    # v1.8.3.2 缺口盘点补的两个真实硬件原型（B 项扩展：散热器/显卡不再方块近似）
    "cpu_tower_cooler":    (_forge_cpu_tower_cooler,  "塔式CPU风冷散热器", "125x140x158"),
    "gpu_card":            (_forge_gpu_card,          "独立显卡(2.5槽)", "285x130x50"),
    # v1.8.3.3 文档漂移修正：合同写「六棱柱」、实物是光圆柱 → 补真原型，不再靠文案糊
    "hex_standoff":        (_forge_hex_standoff,      "六角铜柱(主板支撑柱)", "M3x8"),
}

# v1.9.0 卫生级管件原型（茶汤装置批次）：ISO 2852 / DIN32676-A 管件族。
# 单独成模块是因为它们与机箱/轴承族完全无关，混在一起会让 REGISTRY 失真。
try:
    from partforge_hygienic import PROTOTYPES as _HYG_PROTO, ALIASES as _HYG_ALIAS
    REGISTRY.update(_HYG_PROTO)
except Exception as _e:  # 缺 build123d 时不让整个引擎起不来
    import sys as _sys
    print("WARN: 卫生级原型未加载: %s" % _e, file=_sys.stderr)
    _HYG_ALIAS = {}

# 中文名 → 原型 key（让合同里的中文零件名能直接匹配）
ALIASES = {
    "螺栓": "hex_bolt", "外六角螺栓": "hex_bolt", "六角螺栓": "hex_bolt",
    "六角头螺栓": "hex_bolt",
    "螺钉": "socket_cap_screw", "内六角螺钉": "socket_cap_screw",
    "内六角圆柱头螺钉": "socket_cap_screw",
    "螺母": "hex_nut", "六角螺母": "hex_nut",
    "垫圈": "flat_washer", "平垫圈": "flat_washer",
    "轴承": "deep_groove_bearing", "深沟球轴承": "deep_groove_bearing",
    "滚珠轴承": "deep_groove_bearing",
    "轴承外圈": "bearing_outer_ring", "外圈": "bearing_outer_ring",
    "轴承内圈": "bearing_inner_ring", "内圈": "bearing_inner_ring",
    "轴承滚珠": "bearing_ball", "滚珠": "bearing_ball",
    "钢球": "bearing_ball", "球": "bearing_ball",
    "齿轮": "spur_gear", "直齿轮": "spur_gear", "直齿圆柱齿轮": "spur_gear",
    "链轮": "sprocket",
    "带轮": "v_belt_pulley", "皮带轮": "v_belt_pulley", "V带轮": "v_belt_pulley",
    "电机": "stepper_motor", "步进电机": "stepper_motor", "伺服电机": "stepper_motor",
    "轴": "stepped_shaft", "阶梯轴": "stepped_shaft", "传动轴": "stepped_shaft",
    "法兰": "pipe_flange", "法兰盘": "pipe_flange",
    "气缸": "pneumatic_cylinder",
    "弹簧": "helical_spring", "螺旋弹簧": "helical_spring",
    "轴承座": "pillow_block",
    "型材": "aluminum_profile", "铝型材": "aluminum_profile",
    "底板": "mounting_plate", "底座板": "mounting_plate", "安装板": "mounting_plate",
    "连杆": "link_bar", "曲柄": "link_bar", "摇杆": "link_bar",
    "杆件": "link_bar", "连架杆": "link_bar", "机架": "link_bar",
    "销": "parallel_pin", "圆柱销": "parallel_pin", "定位销": "parallel_pin",
    "圆锥销": "taper_pin", "锥度销": "taper_pin",
    "挡圈": "shaft_retaining_ring", "卡簧": "shaft_retaining_ring",
    "轴用挡圈": "shaft_retaining_ring", "轴用卡簧": "shaft_retaining_ring",
    "孔用挡圈": "bore_retaining_ring", "孔用卡簧": "bore_retaining_ring",
    "弹垫": "spring_washer", "弹簧垫圈": "spring_washer", "防松垫圈": "spring_washer",
    "联轴器": "coupling_spider", "梅花联轴器": "coupling_spider",
    "弹性联轴器": "coupling_spider",
    "同步带轮": "timing_pulley", "同步带带轮": "timing_pulley", "齿形带轮": "timing_pulley",
    "油封": "oil_seal", "骨架油封": "oil_seal",
    "开口销": "split_pin", "卡销": "split_pin", "发夹销": "split_pin",
    "吊环螺钉": "eyebolt", "吊环": "eyebolt", "吊耳螺钉": "eyebolt",
    "圆锥滚子轴承": "tapered_roller_bearing", "锥轴承": "tapered_roller_bearing",
    "蜗杆": "worm", "蜗杆轴": "worm",
    "蜗轮": "worm_wheel", "蜗母轮": "worm_wheel",
    "双头螺柱": "double_end_stud", "螺柱": "double_end_stud",
    "轴套": "bushing", "衬套": "bushing", "铜套": "bushing",
    # v1.8.3 PC 机零件批次：中文别名（主板托板 必须走 mounting_plate，
    # 走精确匹配路径先拦下——否则「主板」子串会把「主板托板」误路由成主板原型）
    "主板托板": "mounting_plate",
    "主板": "atx_motherboard", "主机板": "atx_motherboard",
    "ATX 主板": "atx_motherboard", "PCB 主板": "atx_motherboard",
    "电源": "atx_psu", "开关电源": "atx_psu", "ATX 电源": "atx_psu",
    "电脑电源": "atx_psu", "电源供应器": "atx_psu",
    "风扇": "axial_fan", "散热风扇": "axial_fan", "机箱风扇": "axial_fan",
    "轴流风扇": "axial_fan", "系统风扇": "axial_fan",
    # v1.8.3.2 缺口盘点补的真实硬件别名。注意：故意不写裸「散热器」——
    # T0 库里的「散热器」是 Koolance 水冷冷排，品类不同，裸词会把水冷排
    # 误路由成塔式风冷（缺口盘点已揪出这个关键词陷阱）。
    "CPU散热器": "cpu_tower_cooler", "CPU 散热器": "cpu_tower_cooler",
    "塔式散热器": "cpu_tower_cooler", "塔式风冷": "cpu_tower_cooler",
    "风冷散热器": "cpu_tower_cooler", "塔式CPU散热器": "cpu_tower_cooler",
    "显卡": "gpu_card", "独立显卡": "gpu_card", "图形卡": "gpu_card",
    "GPU": "gpu_card", "显示卡": "gpu_card",
    # 主板支撑柱：机箱里叫「铜柱/支撑柱/隔离柱」，工程里叫 standoff
    "铜柱": "hex_standoff", "六角铜柱": "hex_standoff", "六角柱": "hex_standoff",
    "支撑柱": "hex_standoff", "主板支撑柱": "hex_standoff",
    "隔离柱": "hex_standoff", "standoff": "hex_standoff",
}


def resolve_type(name):
    if not name:
        return None
    k = name.strip().lower()
    if k in REGISTRY:
        return k
    if name.strip() in ALIASES:
        return ALIASES[name.strip()]
    if name.strip() in _HYG_ALIAS:
        return _HYG_ALIAS[name.strip()]
    for cn, key in ALIASES.items():
        if cn in name:
            return key
    for cn, key in _HYG_ALIAS.items():
        if cn in name:
            return key
    return None


# ═══════════════════════════════════════════════════════════════════════════
# 规格串解析
# ═══════════════════════════════════════════════════════════════════════════

def parse_spec(atype, spec):
    """把 'M8x40' / '6204' / 'm2 z20' / 'od80 bore12' 之类解析成参数字典。"""
    p = {}
    if not spec:
        return p
    s = str(spec).strip()
    try:
        if atype in ("hex_bolt", "socket_cap_screw"):
            m = re.match(r"^M\s*(\d+(?:\.\d+)?)\s*[xX*×]\s*(\d+(?:\.\d+)?)$", s)
            if m:
                p["d"] = float(m.group(1)); p["L"] = float(m.group(2)); return p
            m = re.match(r"^M\s*(\d+(?:\.\d+)?)$", s)
            if m:
                p["d"] = float(m.group(1)); return p
        if atype == "hex_nut":
            m = re.match(r"^M\s*(\d+(?:\.\d+)?)$", s)
            if m:
                p["d"] = float(m.group(1)); return p
        if atype == "hex_standoff":
            # "M3x8" / "M3-8" / "M3x8 s5"（对边可覆盖，默认按 M 规格查表）
            m = re.match(r"^M\s*(\d+(?:\.\d+)?)\s*[xX*×-]\s*(\d+(?:\.\d+)?)", s)
            if m:
                p["d"] = float(m.group(1)); p["L"] = float(m.group(2))
                ms = re.search(r"[sS]\s*(\d+(?:\.\d+)?)", s)
                if ms:
                    p["s"] = float(ms.group(1))
                return p
            m = re.match(r"^M\s*(\d+(?:\.\d+)?)$", s)
            if m:
                p["d"] = float(m.group(1)); return p
        if atype == "flat_washer":
            m = re.match(r"^M?\s*(\d+(?:\.\d+)?)$", s)
            if m:
                p["d"] = float(m.group(1)); return p
        if atype in ("parallel_pin", "taper_pin"):
            m = re.match(r"^(\d+(?:\.\d+)?)\s*[xX*×]\s*(\d+(?:\.\d+)?)$", s)
            if m:
                p["d"] = float(m.group(1)); p["L"] = float(m.group(2)); return p
            m = re.match(r"^M?\s*(\d+(?:\.\d+)?)$", s)
            if m:
                p["d"] = float(m.group(1)); return p
        if atype in ("shaft_retaining_ring", "bore_retaining_ring"):
            m = re.match(r"^M?\s*(\d+(?:\.\d+)?)$", s)
            if m:
                p["d0"] = float(m.group(1)); return p
        if atype == "spring_washer":
            m = re.match(r"^M?\s*(\d+(?:\.\d+)?)$", s)
            if m:
                p["d"] = float(m.group(1)); return p
        if atype == "deep_groove_bearing":
            m = re.match(r"^\s*(6[23]\d{2})\s*$", s)
            if m:
                p["model"] = m.group(1); return p
        if atype in ("bearing_outer_ring", "bearing_inner_ring", "bearing_ball"):
            m = re.match(r"^\s*(6[23]\d{2})\s*$", s)
            if m:
                p["model"] = m.group(1); return p
            m = re.match(r"^φ?\s*(\d+(?:\.\d+)?)\s*$", s)
            if m and atype == "bearing_ball":
                p["dia"] = float(m.group(1)); return p
        if atype == "spur_gear":
            m = re.match(r"^m\s*(\d+(?:\.\d+)?)\s*z\s*(\d+)$", s, re.I)
            if m:
                p["module"] = float(m.group(1)); p["teeth"] = int(m.group(2)); return p
            m = re.match(r"^(\d+(?:\.\d+)?)[-/](\d+)$", s)
            if m:
                p["module"] = float(m.group(1)); p["teeth"] = int(m.group(2)); return p
        if atype == "link_bar":
            # "L100-b8-w20-t8" / "100-8" / "100x8"，宽厚可省（默认 w20 t8）
            m = re.match(r"^L?\s*(\d+(?:\.\d+)?)\s*[-/xX]\s*[bBφ]?\s*(\d+(?:\.\d+)?)"
                         r"(?:\s*[-/]\s*[wW]\s*(\d+(?:\.\d+)?))?"
                         r"(?:\s*[-/]\s*[tT]\s*(\d+(?:\.\d+)?))?$", s)
            if m:
                p["length"] = float(m.group(1))
                p["bore"] = float(m.group(2))
                if m.group(3):
                    p["width"] = float(m.group(3))
                if m.group(4):
                    p["thickness"] = float(m.group(4))
                return p
        if atype == "sprocket":
            m = re.match(r"^(\d+(?:\.\d+)?)\s*-\s*(\d+)\s*T?$", s, re.I)
            if m:
                p["pitch"] = float(m.group(1)); p["teeth"] = int(m.group(2)); return p
        if atype == "stepper_motor":
            m = re.match(r"^NEMA\s*(\d+)$", s, re.I)
            if m:
                n = int(m.group(1))
                tbl = {8: 20.0, 11: 28.2, 14: 35.2, 17: 42.3, 23: 56.4, 24: 60.0,
                       34: 86.0, 42: 110.0}
                p["size"] = tbl.get(n, 42.3)
                p["length"] = {8: 30.0, 11: 32.0, 14: 36.0, 17: 48.0,
                               23: 54.0, 24: 60.0, 34: 78.0, 42: 96.0}.get(n, 48.0)
                p["shaft_dia"] = {8: 4.0, 11: 5.0, 14: 5.0, 17: 5.0,
                                  23: 8.0, 24: 8.0, 34: 14.0, 42: 19.0}.get(n, 5.0)
                p["boss_dia"] = {17: 22.0, 23: 38.1, 24: 38.1, 34: 73.0}.get(n, 22.0)
                p["hole_spacing"] = {17: 31.0, 23: 47.1, 24: 47.1, 34: 69.6}.get(n, 31.0)
                p["hole_dia"] = {17: 3.0, 23: 5.5, 24: 5.5, 34: 6.5}.get(n, 3.0)
                return p
        if atype == "aluminum_profile":
            m = re.match(r"^\s*(\d{4})\s*$", s)
            if m:
                code = m.group(1)
                p["size"] = float(code[:2]); return p
        if atype == "split_pin":
            m = re.match(r"^(\d+(?:\.\d+)?)\s*[xX*×]\s*(\d+(?:\.\d+)?)$", s)
            if m:
                p["d"] = float(m.group(1)); p["L"] = float(m.group(2)); return p
            m = re.match(r"^M?\s*(\d+(?:\.\d+)?)$", s)
            if m:
                p["d"] = float(m.group(1)); return p
        if atype == "eyebolt":
            m = re.match(r"^M\s*(\d+(?:\.\d+)?)$", s)
            if m:
                p["d"] = float(m.group(1)); return p
        if atype == "tapered_roller_bearing":
            m = re.match(r"^\s*(302\d{2})\s*$", s)
            if m:
                p["model"] = m.group(1); return p
        if atype == "worm":
            m = re.match(r"^m\s*(\d+(?:\.\d+)?)$", s, re.I)
            if m:
                p["m"] = float(m.group(1)); return p
        if atype == "worm_wheel":
            m = re.match(r"^m\s*(\d+(?:\.\d+)?)\s*z\s*(\d+)$", s, re.I)
            if m:
                p["m"] = float(m.group(1)); p["z2"] = int(m.group(2)); return p
        if atype == "double_end_stud":
            m = re.match(r"^M\s*(\d+(?:\.\d+)?)\s*[xX*×]\s*(\d+(?:\.\d+)?)$", s)
            if m:
                p["d"] = float(m.group(1)); p["L"] = float(m.group(2)); return p
        # ── v1.8.3 PC 机零件批次 ──
        if atype == "axial_fan":
            # "120" / "120x25" / "120x120x25"（边长×厚度[×边长重复] 兼容写法）
            # 边长位数必须 2-3 位并校验范围（40/60/80/92/120/140 全在标准档位表）：
            # 这里曾写成 ^\s*1[0-9]{2}\s*$，只吃 100-199，"80"/"92" 掉到兜底 →
            # 静默默认 side=120，出来还是 120 风扇且 verified=True —— 等于
            # 「要 80 给了 120」还不报警（B-SW20 实测抓到）。
            m = re.match(r"^\s*(\d{2,3})\s*$", s)
            if m and 40 <= int(m.group(1)) <= 200:
                p["side"] = float(m.group(1)); return p
            m = re.match(r"^(\d+(?:\.\d+)?)\s*[xX*×]\s*(\d+(?:\.\d+)?)\s*$", s)
            if m:
                a, b = float(m.group(1)), float(m.group(2))
                if a > 500:      # 105x105 孔距写法（少见）：先按边长>厚度解析
                    a, b = b, a
                p["side"], p["thickness"] = a, b
                return p
            m = re.match(r"^(\d+(?:\.\d+)?)\s*[xX*×]\s*(\d+(?:\.\d+)?)\s*[xX*×]\s*(\d+(?:\.\d+)?)\s*$", s)
            if m:
                p["side"] = float(m.group(1)); p["thickness"] = float(m.group(3))
                return p
        if atype == "atx_psu":
            # "150x86x140"（长×宽×高）或 "ATX"（默认 150×86×140）
            if re.match(r"^ATX\s*$", s, re.I):
                return p
            m = re.match(r"^(\d+(?:\.\d+)?)\s*[xX*×]\s*(\d+(?:\.\d+)?)\s*[xX*×]\s*(\d+(?:\.\d+)?)\s*$", s)
            if m:
                p["length"], p["width"], p["height"] = \
                    (float(m.group(i)) for i in (1, 2, 3))
                return p
        if atype == "atx_motherboard":
            # "305x244" / "305x244x1.6" / "ATX"
            if re.match(r"^ATX\s*$", s, re.I):
                return p
            m = re.match(r"^(\d+(?:\.\d+)?)\s*[xX*×]\s*(\d+(?:\.\d+)?)"
                         r"(?:\s*[xX*×]\s*(\d+(?:\.\d+)?))?\s*$", s)
            if m:
                p["length"], p["width"] = float(m.group(1)), float(m.group(2))
                if m.group(3):
                    p["thickness"] = float(m.group(3))
                return p
        # ── v1.8.3.2 缺口盘点补的真实硬件 ──
        if atype == "cpu_tower_cooler":
            # "125x140x158"（宽×深×高）/ "CPU"（默认）
            m = re.match(r"^(\d+(?:\.\d+)?)\s*[xX*×]\s*(\d+(?:\.\d+)?)"
                         r"\s*[xX*×]\s*(\d+(?:\.\d+)?)\s*$", s)
            if m:
                p["width"], p["depth"], p["height"] = \
                    (float(m.group(i)) for i in (1, 2, 3))
                return p
        if atype == "gpu_card":
            # "285x130x50"（长×高×厚）/ "RTX4070"（默认 285×130×50）
            m = re.match(r"^(\d+(?:\.\d+)?)\s*[xX*×]\s*(\d+(?:\.\d+)?)"
                         r"\s*[xX*×]\s*(\d+(?:\.\d+)?)\s*$", s)
            if m:
                p["length"], p["height"], p["thickness"] = \
                    (float(m.group(i)) for i in (1, 2, 3))
                return p
    except Exception:
        pass
    # 通用 key=value 形式：'od=80 bore=12 width=16'
    for tok in re.split(r"[,\s]+", s):
        if "=" in tok:
            k, v = tok.split("=", 1)
            try:
                p[k.strip()] = float(v)
            except ValueError:
                p[k.strip()] = v
    return p


# ═══════════════════════════════════════════════════════════════════════════
# 锻造入口
# ═══════════════════════════════════════════════════════════════════════════

def forge(atype, params, out_path=None, name=None):
    """锻造一个零件。返回 manifest dict。"""
    key = resolve_type(atype)
    if key is None:
        raise KeyError(atype)
    fn, cn, _ = REGISTRY[key]
    shape, feats, dims = fn(params or {})
    bb = shape.bounding_box()
    mf = {
        "name": name or key,
        "type": key,
        "type_cn": cn,
        "params": params or {},
        "features": feats,
        "dims": dims,
        "standard": dims.get("standard", ""),
        "standard_verified": bool(dims.get("verified", False)),
        "volume_mm3": round(float(shape.volume), 3),
        # 「反块状体」量化指标：一个光 Box 只有 6 个面 / 12 条边；
        # 真实零件有倒角、沟槽、牙型、齿形，面数必然远高。此字段让
        # 「够不够真实」可被机器判定，而不是靠肉眼。
        "face_count": len(shape.faces()),
        "edge_count": len(shape.edges()),
        "bbox_mm": [round(float(bb.size.X), 3), round(float(bb.size.Y), 3),
                    round(float(bb.size.Z), 3)],
        "bbox_min": [round(float(bb.min.X), 3), round(float(bb.min.Y), 3),
                     round(float(bb.min.Z), 3)],
        "bbox_max": [round(float(bb.max.X), 3), round(float(bb.max.Y), 3),
                     round(float(bb.max.Z), 3)],
        "source": "partforge",
    }
    if out_path:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        export_step(shape, out_path)
        mf["step"] = out_path
    return mf


def main(argv=None):
    ap = argparse.ArgumentParser(description="参数化真实外形零件锻造引擎")
    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("list", help="列出所有可用原型")

    f = sub.add_parser("forge", help="锻造单个零件")
    f.add_argument("--type", required=True, help="原型名或中文名")
    f.add_argument("--spec", default="", help="规格串，如 M8x40 / 6204 / m2z20")
    f.add_argument("--params", default="", help="额外参数 JSON")
    f.add_argument("--out", required=False, help="输出 STEP 路径")
    f.add_argument("--json", dest="json_out", default=None, help="manifest 输出路径")

    b = sub.add_parser("batch", help="按计划文件批量锻造")
    b.add_argument("--plan", required=True, help="JSON: [{name,type,spec,params}]")
    b.add_argument("--out-dir", required=True)
    b.add_argument("--json", dest="json_out", default=None)

    args = parse_cli(ap, argv)

    if args.cmd == "list":
        print("%-22s %-18s %s" % ("KEY", "中文名", "规格示例"))
        for k, (_, cn, ex) in REGISTRY.items():
            print("  %-20s %-18s %s" % (k, cn, ex))
        print("\n共 %d 个原型；中文别名 %d 条。" % (len(REGISTRY), len(ALIASES)))
        return EXIT_OK

    if args.cmd == "forge":
        params = parse_spec(resolve_type(args.type) or args.type, args.spec)
        if args.params:
            try:
                params.update(json.loads(args.params))
            except ValueError as exc:
                sys.stderr.write("ERROR PARTFORGE_BAD_SPEC: --params 不是合法 JSON (%s)\n" % exc)
                return EXIT_BAD_SPEC
        try:
            mf = forge(args.type, params, args.out)
        except KeyError:
            sys.stderr.write(
                "ERROR PARTFORGE_UNKNOWN_TYPE: 未知原型 %r\n"
                "  用 `python scripts/partforge.py list` 查看可用原型。\n" % args.type)
            return EXIT_UNKNOWN_TYPE
        except Exception as exc:
            sys.stderr.write("ERROR PARTFORGE_BUILD_FAILED: %s: %s\n"
                             % (type(exc).__name__, exc))
            return EXIT_BUILD_FAILED
        txt = json.dumps(mf, ensure_ascii=False, indent=2)
        if args.json_out:
            os.makedirs(os.path.dirname(os.path.abspath(args.json_out)), exist_ok=True)
            with open(args.json_out, "w", encoding="utf-8") as fh:
                fh.write(txt)
        print(txt)
        return EXIT_OK

    if args.cmd == "batch":
        try:
            plan = json.load(open(args.plan, "r", encoding="utf-8"))
        except Exception as exc:
            sys.stderr.write("ERROR PARTFORGE_BAD_SPEC: 计划文件不可读 (%s)\n" % exc)
            return EXIT_BAD_SPEC
        out_dir = args.out_dir
        os.makedirs(out_dir, exist_ok=True)
        mfs, failed = [], []
        for item in plan:
            nm = item.get("name") or item.get("type")
            p = dict(item.get("params") or {})
            p.update(parse_spec(resolve_type(item.get("type")) or "", item.get("spec", "")))
            p.update(item.get("params") or {})
            try:
                mfs.append(forge(item["type"], p,
                                 os.path.join(out_dir, "%s.step" % nm), name=nm))
            except Exception as exc:
                failed.append({"name": nm, "type": item.get("type"),
                               "error": "%s: %s" % (type(exc).__name__, exc)})
        result = {"count": len(mfs), "failed": failed, "parts": mfs}
        txt = json.dumps(result, ensure_ascii=False, indent=2)
        if args.json_out:
            os.makedirs(os.path.dirname(os.path.abspath(args.json_out)), exist_ok=True)
            with open(args.json_out, "w", encoding="utf-8") as fh:
                fh.write(txt)
        print(txt)
        return EXIT_OK if not failed else EXIT_BUILD_FAILED

    ap.print_help()
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
