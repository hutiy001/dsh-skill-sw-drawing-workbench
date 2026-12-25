#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""webshape.py —— 网络取形：从真实零件图片提取「形貌指纹」

## 分工（重要）

**搜索由 Agent 做，取形由本脚本做。**
本技能是纯 Python 脚本，无法调用 WorkBuddy 的 WebSearch 工具；因此联网检索
真实零件图片这一步写在 SKILL.md 步骤 2.5 里由 Agent 用 WebSearch 完成，
本脚本负责：① 下载图片（带重试/协议校验）② 从图片提取可量化的形貌特征。

## 为什么需要它

原型库（partforge.py）解决"这类零件有哪些构造特征"，
但解决不了"这个具体型号长什么样、比例是多少"。
例如同样是步进电机，NEMA17 与 NEMA23 的长径比不同；
同样是带轮，槽数、槽深各不相同。这些要靠真实图片校准。

## 用法

    # 1) 下载（Agent 先用 WebSearch 找到图片 URL）
    python scripts/webshape.py fetch --url https://.../a.jpg --out-dir C:/cad/run/j1/ref
    python scripts/webshape.py fetch --urls-file urls.txt --out-dir DIR

    # 2) 取形
    python scripts/webshape.py profile --image a.jpg --json shape_profile.json

    # 3) 用形貌校准原型参数
    python scripts/webshape.py calibrate --profile shape_profile.json --type spur_gear

## 退出码（专用号段 47-49）

    47 WEBSHAPE_DEP_MISSING   opencv 未安装
    48 WEBSHAPE_BAD_IMAGE     图片不可读/无有效轮廓
    49 WEBSHAPE_FETCH_FAILED  下载失败
"""
import argparse
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request

from logio import parse_cli

EXIT_OK = 0
EXIT_DEP_MISSING = 47
EXIT_BAD_IMAGE = 48
EXIT_FETCH_FAILED = 49

try:
    import cv2
    import numpy as np
except ImportError as exc:
    sys.stderr.write(
        "ERROR WEBSHAPE_DEP_MISSING: opencv-python / numpy 未安装（%s）\n"
        "  请先执行：python -m pip install opencv-python numpy\n" % exc)
    sys.exit(EXIT_DEP_MISSING)

IMG_EXT = (".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


# ─────────────────────────── 下载 ───────────────────────────

def download(url, out_dir, max_retries=3, timeout=30):
    """下载一张图片。带协议校验 / 重试 / 重定向跟随 / 最小体积检查。"""
    if not re.match(r"^https?://", url or "", re.I):
        return {"url": url, "ok": False, "error": "非 http(s) 协议，拒绝下载"}
    os.makedirs(out_dir, exist_ok=True)
    name = os.path.basename(urllib.parse.urlparse(url).path) or "ref.jpg"
    if not name.lower().endswith(IMG_EXT):
        name += ".jpg"
    dst = os.path.join(out_dir, name)
    stem, ext = os.path.splitext(dst)
    i = 1
    while os.path.exists(dst):
        dst = "%s_%d%s" % (stem, i, ext)
        i += 1

    last = "unknown"
    for attempt in range(max_retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                final = resp.geturl()
                data = resp.read()
            if len(data) < 1024:
                last = "响应过小(%d 字节)，可能不是图片" % len(data)
                time.sleep(2 ** attempt)
                continue
            with open(dst, "wb") as fh:
                fh.write(data)
            return {"url": url, "final_url": final, "path": dst,
                    "bytes": len(data), "ok": True}
        except Exception as exc:
            last = "%s: %s" % (type(exc).__name__, exc)
            time.sleep(2 ** attempt)
    return {"url": url, "ok": False, "error": last}


def cmd_fetch(args):
    urls = []
    if args.url:
        urls.append(args.url)
    if args.urls_file:
        with open(args.urls_file, "r", encoding="utf-8") as fh:
            urls += [l.strip() for l in fh if l.strip() and not l.startswith("#")]
    if not urls:
        sys.stderr.write("ERROR WEBSHAPE_FETCH_FAILED: 未给出 --url / --urls-file\n")
        return EXIT_FETCH_FAILED
    out = [download(u, args.out_dir) for u in urls]
    ok = sum(1 for r in out if r["ok"])
    print(json.dumps({"requested": len(out), "ok": ok, "results": out},
                     ensure_ascii=False, indent=2))
    return EXIT_OK if ok else EXIT_FETCH_FAILED


# ─────────────────────────── 取形 ───────────────────────────

def _largest_contours(gray):
    """返回 (所有轮廓, 层级)。用 RETR_TREE 以便识别内孔。"""
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    edges = cv2.Canny(blur, 50, 150)
    edges = cv2.dilate(edges, np.ones((3, 3), np.uint8), iterations=1)
    edges = cv2.erode(edges, np.ones((3, 3), np.uint8), iterations=1)
    cnts, hier = cv2.findContours(edges, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
    return cnts, hier


def _classify(cnt):
    """顶点数 + 圆形度分类。"""
    area = cv2.contourArea(cnt)
    peri = cv2.arcLength(cnt, True)
    if peri <= 0 or area <= 0:
        return "unknown", 0, 0.0
    circ = 4.0 * math.pi * area / (peri * peri)
    eps = 0.02 * peri
    approx = cv2.approxPolyDP(cnt, eps, True)
    n = len(approx)
    if circ > 0.82:
        cls = "circle"
    elif n == 3:
        cls = "triangle"
    elif n == 4:
        (_, _), (w, h), _ = cv2.minAreaRect(cnt)
        cls = "square" if 0.85 <= (w / max(h, 1e-6)) <= 1.18 else "rectangle"
    elif n == 6:
        cls = "hexagon"
    elif n == 5:
        cls = "pentagon"
    elif n >= 8:
        cls = "polygon%d" % n
    else:
        cls = "unknown"
    return cls, n, round(circ, 4)


def _radius_profile(cnt, samples=64):
    """把轮廓按角度分箱，取每箱最大半径 —— 得到「侧影半径曲线」。

    对回转体（螺栓/轴/带轮/电机）这条曲线就是轴向剖面轮廓的一半，
    可直接用来校准原型。对齿轮/链轮，曲线的周期性波动反映齿数。
    """
    pts = cnt.reshape(-1, 2).astype(np.float64)
    m = cv2.moments(cnt)
    if abs(m["m00"]) < 1e-9:
        return []
    cx = m["m10"] / m["m00"]
    cy = m["m01"] / m["m00"]
    ang = np.arctan2(pts[:, 1] - cy, pts[:, 0] - cx)
    rad = np.hypot(pts[:, 0] - cx, pts[:, 1] - cy)
    bins = np.linspace(-math.pi, math.pi, samples + 1)
    prof = []
    for i in range(samples):
        sel = (ang >= bins[i]) & (ang < bins[i + 1])
        prof.append(float(rad[sel].max()) if sel.any() else float(rad.max()))
    rmax = max(prof) or 1.0
    return [round(v / rmax, 4) for v in prof]


def _periodicity(prof):
    """检测半径曲线的周期性波动 —— 用于判定齿数/槽数。"""
    if len(prof) < 16:
        return {"periodic": False, "amplitude": 0.0, "estimated_teeth": None}
    a = np.asarray(prof, dtype=np.float64)
    a = a - a.mean()
    if a.std() < 1e-6:
        return {"periodic": False, "amplitude": 0.0, "estimated_teeth": None}
    spec = np.abs(np.fft.rfft(a))
    spec[0] = 0.0
    k = int(np.argmax(spec))
    amp = float(spec[k] / max(1.0, len(a)))
    # 波动幅度：峰峰值 / 2
    ptp = float((a.max() - a.min()))
    return {"periodic": bool(amp > 0.35 * max(ptp, 1e-6) and 2 <= k <= len(prof) // 2),
            "amplitude": round(ptp, 4),
            "estimated_teeth": int(k) if 2 <= k <= len(prof) // 2 else None}


def cmd_profile(args):
    img = cv2.imread(args.image)
    if img is None:
        sys.stderr.write("ERROR WEBSHAPE_BAD_IMAGE: 无法读取 %s\n" % args.image)
        return EXIT_BAD_IMAGE
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    cnts, hier = _largest_contours(gray)
    if not cnts:
        sys.stderr.write("ERROR WEBSHAPE_BAD_IMAGE: %s 未检出任何轮廓\n" % args.image)
        return EXIT_BAD_IMAGE

    order = sorted(range(len(cnts)), key=lambda i: cv2.contourArea(cnts[i]), reverse=True)
    main = cnts[order[0]]
    cls, nvert, circ = _classify(main)

    # 内孔：层级里有父轮廓指向主轮廓的子轮廓
    inner = 0
    if hier is not None and len(hier) > 0:
        for i, h in enumerate(hier[0]):
            if h[3] == order[0]:
                inner += 1

    prof = _radius_profile(main, args.samples)
    per = _periodicity(prof)
    (x, y, w, h) = cv2.boundingRect(main)
    mmpp = args.mm_per_px
    out = {
        "image": os.path.abspath(args.image),
        "width_px": int(img.shape[1]), "height_px": int(img.shape[0]),
        "main_contour": {
            "bbox_px": [int(w), int(h)],
            "aspect_ratio": round(float(w) / max(h, 1), 4),
            "area_px": round(float(cv2.contourArea(main)), 1),
            "shape_class": cls, "vertex_count": nvert, "circularity": circ,
        },
        "inner_holes": inner,
        "has_inner_hole": inner > 0,
        "radius_profile": prof,
        "radius_profile_samples": args.samples,
        "periodicity": per,
        "mm_per_px": mmpp,
        "confidence": "high" if cls != "unknown" and circ > 0.2 else "low",
        "note": ("轮廓分类与半径剖面基于 2D 侧影，仅可用于校准比例与特征数量，"
                 "不能直接当尺寸使用；真实尺寸仍以标准表/样本为准。"),
    }
    if mmpp and mmpp > 0:
        out["main_contour"]["bbox_mm"] = [round(w * mmpp, 2), round(h * mmpp, 2)]
    txt = json.dumps(out, ensure_ascii=False, indent=2)
    if args.json:
        os.makedirs(os.path.dirname(os.path.abspath(args.json)), exist_ok=True)
        with open(args.json, "w", encoding="utf-8") as fh:
            fh.write(txt)
    print(txt)
    return EXIT_OK


# ─────────────────────────── 校准 ───────────────────────────

def calibrate(profile, atype, spec_params=None):
    """把形貌指纹映射成 partforge 的参数覆盖建议。

    只做**有把握**的映射；拿不准的一律不给值（宁可让用户填，不可编造）。
    """
    mc = profile.get("main_contour") or {}
    prof = profile.get("radius_profile") or []
    per = profile.get("periodicity") or {}
    cls = mc.get("shape_class")
    ar = mc.get("aspect_ratio") or 1.0
    mmpp = profile.get("mm_per_px")
    out = {"type": atype, "applied": {}, "hints": [], "refused": []}

    def px2mm(v):
        return round(v * mmpp, 2) if mmpp else None

    bbox_mm = mc.get("bbox_mm")

    if atype in ("deep_groove_bearing",):
        if bbox_mm and len(bbox_mm) == 2:
            # 轴承正视图：宽=外径，高=外径（近似正方），厚度不可从图得到
            out["applied"]["od"] = max(bbox_mm)
            out["refused"].append("厚度 B 无法从单张侧影得到，需查型号表")
        else:
            out["refused"].append("未提供 mm_per_px，外径无法换算")

    elif atype == "spur_gear":
        if per.get("estimated_teeth"):
            out["applied"]["teeth"] = int(per["estimated_teeth"])
            out["hints"].append("齿数由半径曲线周期性波动估算，请与铭牌/样本核对")
        else:
            out["refused"].append("未检出明显齿形周期，齿数需人工给出")
        if bbox_mm:
            out["applied"]["tip_dia"] = max(bbox_mm)
            out["hints"].append("tip_dia 为齿顶圆，module = tip_dia/(teeth+2)")

    elif atype == "sprocket":
        if per.get("estimated_teeth"):
            out["applied"]["teeth"] = int(per["estimated_teeth"])

    elif atype == "v_belt_pulley":
        if bbox_mm:
            out["applied"]["od"] = max(bbox_mm)
        # 槽数：从半径曲线的局部极小值个数估
        if len(prof) >= 16:
            a = np.asarray(prof, dtype=np.float64)
            mins = sum(1 for i in range(1, len(a) - 1)
                       if a[i] < a[i - 1] and a[i] < a[i + 1])
            out["hints"].append("半径曲线局部极小 %d 处，疑似槽/台阶数，请核对" % mins)
        out["refused"].append("槽深/槽角需查样本，2D 侧影不可靠")

    elif atype == "stepper_motor":
        # 侧视图：aspect = 长度/边长
        if cls in ("square", "rectangle", None):
            out["applied"]["length_to_size_ratio"] = round(ar, 3)
            out["hints"].append("机身长径比 %.2f（长度/边长），默认 NEMA17 为 1.13" % ar)
        out["refused"].append("绝对尺寸请按 NEMA 型号给，图片比例仅供参考")

    elif atype == "hex_bolt":
        out["hints"].append("螺栓尺寸以螺纹规格为准（GB/T 5782 表），图片不提供额外信息")
        if cls == "hexagon":
            out["hints"].append("检出六角轮廓，与外六角螺栓一致 ✔")

    elif atype == "stepped_shaft":
        if len(prof) >= 16 and bbox_mm:
            a = np.asarray(prof, dtype=np.float64)
            out["hints"].append("侧影半径沿轴变化，最大/最小半径比 %.2f"
                                % (a.max() / max(a.min(), 1e-6)))
        out["refused"].append("阶梯轴分段尺寸必须来自合同，不得由图片推断")

    elif atype == "aluminum_profile":
        out["refused"].append("型材截面需查厂商样本图，侧影无法还原 T 槽尺寸")

    else:
        out["hints"].append("该原型暂无自动校准规则，形貌指纹仅作人工参考")

    if not out["applied"] and not out["refused"]:
        out["hints"].append("无可校准项")
    return out


def cmd_calibrate(args):
    profile = json.load(open(args.profile, "r", encoding="utf-8"))
    sp = json.loads(args.params) if args.params else None
    res = calibrate(profile, args.type, sp)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return EXIT_OK


def main(argv=None):
    ap = argparse.ArgumentParser(description="网络取形：真实零件图片 → 形貌指纹")
    sub = ap.add_subparsers(dest="cmd")

    f = sub.add_parser("fetch", help="下载参考图片")
    f.add_argument("--url", default=None)
    f.add_argument("--urls-file", default=None)
    f.add_argument("--out-dir", required=True)
    f.set_defaults(func=cmd_fetch)

    p = sub.add_parser("profile", help="提取形貌指纹")
    p.add_argument("--image", required=True)
    p.add_argument("--json", default=None)
    p.add_argument("--samples", type=int, default=64)
    p.add_argument("--mm-per-px", type=float, default=None,
                   help="已知比例时给出，用于把像素换算成 mm")
    p.set_defaults(func=cmd_profile)

    c = sub.add_parser("calibrate", help="用形貌指纹校准原型参数")
    c.add_argument("--profile", required=True)
    c.add_argument("--type", required=True)
    c.add_argument("--params", default=None)
    c.set_defaults(func=cmd_calibrate)

    args = parse_cli(ap, argv)
    if not getattr(args, "func", None):
        ap.print_help()
        return EXIT_OK
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
