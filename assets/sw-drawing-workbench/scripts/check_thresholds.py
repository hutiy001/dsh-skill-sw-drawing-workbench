#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
check_thresholds.py — 判据常量审计：阈值是通则，还是某个用例的尺寸

为什么需要这道闸
----------------
判定层出过三类故障，形状完全一样：**把某一个成功用例反推出来的数值
写成了通用判据**。换个工况它就变成假失败。

1. `holes_mm(hole_dia=8.5, dia_tol=0.8)` —— 8.5 是四连杆销孔的尺寸。
   φ26/φ38 的轴承内圈一律「未取到孔面」。
2. `integer_z_tol=0.05`（孔心 z 必须落在整数层高）—— 四连杆三层杆件叠在
   z=0/8/16，于是"整层"成了孔面判据。轴承没有层高概念，直接落空。
3. `judge_motion` 只算平移 —— 四连杆靠平移传递运动，于是"响应=位移"。
   轴承内环绕自身轴线转，平移恒为 0 → 判「驱动无响应」。

共同点：**这些数值/规则在一个用例上是对的，作者没意识到它只对那个用例成立。**
本脚本不判断数值对错（做不到），只做一件事：
把判定脚本里的数值默认值和"尺寸泄漏"文本**集中列出来逼人复查**，
并要求每一条都在白名单里写明"为什么它是通则"。

检测两类信号
------------
A. 判定脚本里带数值默认值的参数（优先扫 *_tol* / *dia* / *limit* 等）
B. 帮助文本/注释里的**具体零件尺寸泄漏**（`d=8.5`、`φ8.5`、`主孔`、`倒角环`）
   —— 这是"用例泄漏"最明显的指纹：通则不该拿某个零件的尺寸当解释。

用法
----
    python scripts/check_thresholds.py
    python scripts/check_thresholds.py --show-all   # 已登记常量也列出

退出码（20-23 号段）
    0  THRESHOLDS_OK
    20 THRESHOLD_UNREGISTERED  (出现未登记的阈值常量)
"""

from __future__ import annotations

import argparse
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

EXIT_OK = 0
EXIT_UNREGISTERED = 20

# 判定/门禁脚本——只有它们里的数值才构成"判据"。原型库里一堆尺寸是正常的。
JUDGE_SCRIPTS = (
    "validate_mesh.py", "validate_interference.py", "validate_assembly_tree.py",
    "verify_mate_geometry.py", "check_dof.py", "dof_judge.py",
    "verify_structure.py", "render_preview.py", "sw_com.py", "sw_native.py",
    "assemble_report.py",
)

# 已审查通过的常量。key = "脚本::参数名"，value = 为什么它是**通则**。
# 新增阈值必须在这里登记并写理由；没有理由的条目等于没审。
REGISTRY = {
    "sw_com.py::hole_dia": "默认 None = 不预设孔径，收集全部圆柱面；"
                           "调用方按合同期望值筛。曾硬编码 8.5（四连杆销孔）。",
    "sw_com.py::dia_tol": "圆柱面 XY 尺寸一致性容差，几何通则，非某零件尺寸。",
    "sw_com.py::integer_z_tol": "默认 None = 关闭层高启发式。"
                                "曾默认 0.05（四连杆叠层），对无层高零件落空。",
    "sw_com.py::tol": "内部 check() 的浮点比较容差 0.01mm，数值比较通则。",
    "sw_native.py::tol": "同上，原生路径的浮点比较容差。",
    "verify_mate_geometry.py::tol": "孔心 XY 容差，用户可调（--tol），非隐含常量。",
    "verify_mate_geometry.py::z_tol": "孔心 Z 容差，用户可调（--z-tol）。",
    "verify_mate_geometry.py::dia_tol": "孔径容差，用户可调（--dia-tol）。",
    "dof_judge.py::tol": "驱动响应平移判据，由合同 dof_probe.tol_mm 传入。",
    "dof_judge.py::tol_deg": "驱动响应转动判据，由合同 dof_probe.tol_deg 传入；"
                             "新增因为纯转动零件平移恒为 0。",
    "verify_structure.py::DIM_ABS_TOL_MM":
        "尺寸兑现的绝对容差下限。STL 把圆柱离散成多边形，实测外径恒略小于名义值；"
        "容差小于弦高误差，就会把画对的件判成错的。",
    "verify_structure.py::DIM_REL_TOL":
        "尺寸兑现的相对容差 2%，与 mesh 断言的 volume_tolerance_pct 同量级；"
        "只在相对值大于绝对下限时生效。",
    "check_envelope.py::PROPORTION_WARN_RATIO":
        "组件最大边 ÷ 整机最大边 的软性预警阈值 0.7。只拦'整机几乎不比某件大'的"
        "硬性比例崩坏；取 0.7 而非 0.5，是因为塔箱中正常长显卡(~285/470≈0.6)会被"
        "0.5 误报，而真机教训（风扇显大实为整机过小）已由 min_bbox 硬闸覆盖。",
}

# "用例尺寸泄漏"指纹：通则的说明文本里不该出现某个具体零件的尺寸。
# 注意「倒角/沉孔环」不在内 —— 那是任何孔都可能有的**通用几何现象**，
# 不是某一个用例专属。误把它当泄漏会让审计本身变成噪音。
LEAK_PATTERNS = (
    re.compile(r"\bd\s*=\s*\d+(\.\d+)?"),          # d=8.5
    re.compile(r"[φØ]\s*\d+(\.\d+)?"),             # φ8.5
    re.compile(r"主孔|三层|层高"),                   # 用例专属名词
)

SKIP_COMMENT_MARKER = "threshold-audit: ok"


def scan_defaults(fn: str, text: str):
    """函数签名里带数值默认值的参数。"""
    out = []
    # 匹配  name=数字  且 name 带 tol/dia/limit/threshold/epsilon 语义
    for m in re.finditer(
            r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?P<val>-?\d+(?:\.\d+)?)",
            text):
        name, val = m.group("name"), m.group("val")
        low = name.lower()
        if not any(k in low for k in ("tol", "dia", "limit", "threshold",
                                      "epsilon", "eps", "margin", "slack")):
            continue
        out.append((name, val, text[:m.start()].count("\n") + 1))
    return out


def scan_leaks(fn: str, text: str):
    """找"用例尺寸泄漏"文本。

    事故复盘注释会**引用**被修掉的错误尺寸（"曾写 d=8.5…"），那是假阳性。
    允许在本行或**下一行**加标记跳过——标记单独成行更好读。
    """
    lines = text.splitlines()
    out = []
    for i, line in enumerate(lines):
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if SKIP_COMMENT_MARKER in line or SKIP_COMMENT_MARKER in nxt:
            continue
        for pat in LEAK_PATTERNS:
            if pat.search(line):
                out.append((i + 1, line.strip()[:100]))
                break
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--show-all", action="store_true",
                    help="已登记的常量也列出来")
    args = ap.parse_args()

    unregistered, leaks = [], []
    registered = []
    for fn in JUDGE_SCRIPTS:
        path = os.path.join(HERE, fn)
        if not os.path.isfile(path):
            continue
        text = open(path, "r", encoding="utf-8").read()
        for name, val, line in scan_defaults(fn, text):
            key = "%s::%s" % (fn, name)
            if key in REGISTRY:
                registered.append((key, val, line))
            else:
                unregistered.append((key, val, line))
        for line, snippet in scan_leaks(fn, text):
            leaks.append((fn, line, snippet))

    print("判据常量审计")
    print("=" * 78)
    print("阈值常量：已登记 %d，未登记 %d；尺寸泄漏文本 %d 处"
          % (len(registered), len(unregistered), len(leaks)))
    if args.show_all and registered:
        print("-" * 78)
        for key, val, line in registered:
            print("  ✓ %-38s = %-8s (L%d)" % (key, val, line))
            print("      %s" % REGISTRY[key])
    if unregistered:
        print("-" * 78)
        print("未登记阈值（判定脚本里带数值默认值，却没说明它为什么是通则）：")
        for key, val, line in unregistered:
            # 只取文件名那一段。原先写 *key.split("::") 把 5 个参数塞进 4 个
            # 占位符，%d 吃到字符串直接 TypeError —— 审计脚本自己崩了，
            # 而"未登记阈值"正是它最该报出来的情况。
            print("  ✗ %-38s = %-8s (%s L%d)"
                  % (key, val, key.split("::")[0], line))
        print("\n  请判断：它是**通则**，还是某一个用例反推出来的数？")
        print("  是通则 → 登记进 REGISTRY 并写明理由；是用例尺寸 → 改成参数传入。")
    if leaks:
        print("-" * 78)
        print("尺寸泄漏文本（通用判据的说明里出现某个具体零件的尺寸）：")
        for fn, line, snippet in leaks:
            print("  ? %s:%d  %s" % (fn, line, snippet))
        print("\n  通则不该拿某个用例的尺寸当解释——换个零件这条说明就错了。")
        print("  确属必要举例时，在该行加注释 %r 跳过。" % SKIP_COMMENT_MARKER)
    print("=" * 78)
    rc = EXIT_OK if not unregistered else EXIT_UNREGISTERED
    print("-> %s" % ("THRESHOLDS_OK" if rc == EXIT_OK else "THRESHOLD_UNREGISTERED"))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
