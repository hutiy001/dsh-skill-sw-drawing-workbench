#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
check_hole_alignment.py — W5 门禁「孔对齐」（v1.19.0，2026-11-04）

## 教材依据

清华社《SolidWorks 2021》5.1.4 第三种检测：
  「孔对齐」检查所选零部件之间的**孔是否未对齐**，设置「孔中心误差」后
  自动计算整个装配体中是否存在孔中心误差。

本工作台原来完全没有这道检查。真实事故依据：
  · 阀装配实测有 **120 个 phi5 螺栓孔**（占 165 个圆柱面的 73%）
  · 普旭真空泵 STEP 有 **1350 个 phi5 孔**
  螺栓孔对不齐，实物就装不上；而同心配合会「假装」对齐（求解器把零件
  拉到孔心重合，掩盖了几何本身错位）。

## 判据

合同声明孔组：

    acceptance:
      hole_alignment:
        max_offset_mm: 0.2
        groups:
          - name: 钳口板固定
            holes:
              - {component: 钳口板, center: [0, 0, 0], dia: 8.0}
              - {component: 活动钳口, center: [0, 0, 3], dia: 8.0}
            expect_aligned: true

每个组里，同径孔两两比较**孔心距离**（减去轴向间距后，看径向偏差）：
  · 偏差 > max_offset_mm → HOLE_MISALIGNED
  · 孔数 < 2 或直径不一致 → 标记 INVALID_GROUP（不静默通过）

若证据来自 `probe_geometry.py --from-sw`，也可用实测孔自动分组
（同径 + 轴心方向一致 + 孔心接近），但**推荐显式声明 groups**：
显式声明才是「预设关系」，自动分组只是兜底。

用法:
    python scripts/check_hole_alignment.py <cad_job.yaml> [--evidence <json>]
                                           [--report <json>]
    python scripts/check_hole_alignment.py --selftest

退出码:
    0   HOLE_ALIGNMENT_OK
    185 HOLE_MISALIGNED
    186 HOLE_ALIGNMENT_UNDECLARED（合同没声明 groups）
    187 HOLE_ALIGNMENT_INVALID
"""

from __future__ import annotations

import json
import math
import os
import sys

EXIT_OK = 0
EXIT_MISALIGNED = 185
EXIT_UNDECLARED = 186
EXIT_INVALID = 187


def _yaml(path):
    import yaml
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _dist(a, b):
    if not isinstance(a, (list, tuple)) or not isinstance(b, (list, tuple)) \
            or len(a) < 3 or len(b) < 3:
        return None
    return math.sqrt(sum((float(a[i]) - float(b[i])) ** 2 for i in range(3)))


def run(contract: dict, evidence: dict = None) -> dict:
    acc = contract.get("acceptance") or {}
    cfg = acc.get("hole_alignment") or {}
    groups = cfg.get("groups") or []
    max_off = float(cfg.get("max_offset_mm", 0.2))

    # ★ groups 显式写成空列表是合法声明：「本项目无螺栓孔」。
    #   必须区分「没声明段」(UNDECLARED) 与「声明了空组」(NO_HOLES)。
    #   茶汤装置全部卡箍连接、无螺栓孔阵列，就该写 groups: [] + 理由。
    #   2026-11-04 真实项目实测抓出：第一版把 [] 也判 UNDECLARED，
    #   逼着无孔项目去编造假孔组——那是又一轮「为了过闸而造假」。
    if cfg.get("groups") is None:
        return {"status": "UNDECLARED", "max_offset_mm": max_off,
                "groups": [], "violations": [],
                "reason": "acceptance.hole_alignment 段缺失（未声明是否有孔）"}
    if not groups:
        return {"status": "NO_HOLES", "max_offset_mm": max_off,
                "groups": [], "violations": [], "n_groups": 0,
                "reason": "显式声明无螺栓孔组（如全卡箍连接）"}

    results = []
    violations = []
    for g in groups:
        name = str(g.get("name") or "?")
        holes = g.get("holes") or []
        rec = {"name": name, "n_holes": len(holes)}
        if len(holes) < 2:
            rec["status"] = "INVALID_GROUP"
            rec["reason"] = "孔数 < 2，无法判定对齐"
            results.append(rec)
            violations.append(rec)
            continue
        dias = [h.get("dia") for h in holes if isinstance(h, dict)]
        if any(d is None for d in dias):
            rec["status"] = "INVALID_GROUP"
            rec["reason"] = "有孔没写 dia"
            results.append(rec)
            violations.append(rec)
            continue
        if max(dias) - min(dias) > 0.05:
            rec["status"] = "INVALID_GROUP"
            rec["reason"] = "同组孔径不一致：%s" % [round(float(d), 2) for d in dias]
            results.append(rec)
            violations.append(rec)
            continue

        # 两两比较孔心距离
        worst = 0.0
        worst_pair = None
        for i in range(len(holes)):
            for j in range(i + 1, len(holes)):
                d = _dist(holes[i].get("center"), holes[j].get("center"))
                if d is None:
                    rec["status"] = "INVALID_GROUP"
                    rec["reason"] = "孔心坐标非法"
                    break
                if d > worst:
                    worst, worst_pair = d, (i, j)
            if rec.get("status") == "INVALID_GROUP":
                break
        if rec.get("status") == "INVALID_GROUP":
            results.append(rec)
            violations.append(rec)
            continue
        rec["max_center_distance_mm"] = round(worst, 4)
        rec["worst_pair"] = list(worst_pair) if worst_pair else None
        # 孔心距里包含「轴向间距」（两零件叠起来的厚度）。
        # ★ 必须用勾股分解求径向偏差，不能线性相减：
        #   d² = 径向偏移² + 轴向间距²
        #   第一版写 max(0, d - axial)，把 0.5mm 径向偏 + 3mm 轴向
        #   算成 0.041mm（应为 0.5mm），自检抓出（2026-11-04）。
        axial = float(g.get("axial_separation_mm", 0.0) or 0.0)
        if worst >= axial:
            radial_off = math.sqrt(max(0.0, worst ** 2 - axial ** 2))
        else:
            # 实测孔心距小于声明的轴向间距：声明本身可疑，按全距判
            radial_off = worst
        rec["axial_separation_mm"] = axial
        rec["radial_offset_mm"] = round(radial_off, 4)
        if g.get("expect_aligned", True) and radial_off > max_off:
            rec["status"] = "MISALIGNED"
            violations.append(rec)
        else:
            rec["status"] = "OK"
        results.append(rec)

    return {"status": "FAILED" if violations else "PASSED",
            "max_offset_mm": max_off,
            "groups": results, "violations": violations,
            "n_groups": len(results)}


def selftest() -> int:
    ok = True

    def c(groups, mm=0.2):
        return {"acceptance": {"hole_alignment": {
            "max_offset_mm": mm, "groups": groups}}}

    # 反例 1：两孔孔心 X 偏 3mm（>0.2）→ 必须报 MISALIGNED
    c1 = c([{"name": "固定孔", "expect_aligned": True,
             "holes": [
                 {"component": "A", "center": [0, 0, 0], "dia": 8.0},
                 {"component": "B", "center": [3, 0, 0], "dia": 8.0}]}])
    r = run(c1)
    if r["status"] != "FAILED" or not r["violations"]:
        sys.stderr.write("  selftest 反例1失败：3mm 孔偏没被检出\n")
        ok = False

    # 反例 2：轴向间距 3mm 但 X 也偏 0.5mm → 扣除轴向后仍超差
    c2 = c([{"name": "叠层孔", "expect_aligned": True,
             "axial_separation_mm": 3.0,
             "holes": [
                 {"component": "A", "center": [0, 0, 0], "dia": 8.0},
                 {"component": "B", "center": [0.5, 0, 3], "dia": 8.0}]}])
    r2 = run(c2)
    if r2["status"] != "FAILED":
        sys.stderr.write("  selftest 反例2失败：扣轴向后仍偏 0.5mm 没被检出\n")
        ok = False

    # 正例 1：纯轴向间距 3mm、无径向偏差 → 通过
    c3 = c([{"name": "叠层孔", "expect_aligned": True,
             "axial_separation_mm": 3.0,
             "holes": [
                 {"component": "A", "center": [0, 0, 0], "dia": 8.0},
                 {"component": "B", "center": [0, 0, 3], "dia": 8.0}]}])
    r3 = run(c3)
    if r3["status"] != "PASSED":
        sys.stderr.write("  selftest 正例1失败：纯轴向间距被误报 %s\n"
                         % r3["status"])
        ok = False

    # 正例 2：0.1mm 小偏差在容差内
    c4 = c([{"name": "微偏", "expect_aligned": True,
             "holes": [
                 {"component": "A", "center": [0, 0, 0], "dia": 8.0},
                 {"component": "B", "center": [0.1, 0, 0], "dia": 8.0}]}])
    if run(c4)["status"] != "PASSED":
        sys.stderr.write("  selftest 正例2失败：0.1mm 容差内偏差被误报\n")
        ok = False

    # 反例 3：组里只有 1 个孔 → INVALID_GROUP（不静默通过）
    c5 = c([{"name": "单孔", "holes": [
        {"component": "A", "center": [0, 0, 0], "dia": 8.0}]}])
    if run(c5)["status"] != "FAILED":
        sys.stderr.write("  selftest 反例3失败：单孔组没被检出\n")
        ok = False

    # 反例 4：合同完全没声明 hole_alignment 段 → UNDECLARED
    if run({"acceptance": {}})["status"] != "UNDECLARED":
        sys.stderr.write("  selftest 反例4失败：未声明孔组段却放行\n")
        ok = False

    # 正例 3：显式 groups: [] = 「本项目无螺栓孔」→ NO_HOLES（放行）
    c7 = {"acceptance": {"hole_alignment": {
        "max_offset_mm": 0.2, "groups": [],
        "note": "全卡箍连接，无螺栓孔"}}}
    if run(c7)["status"] != "NO_HOLES":
        sys.stderr.write("  selftest 正例3失败：显式空孔组被误判\n")
        ok = False

    if ok:
        sys.stdout.write("HOLE_ALIGNMENT_SELFTEST_OK (3 正例 + 4 反例)\n")
        return EXIT_OK
    sys.stdout.write("HOLE_ALIGNMENT_SELFTEST_FAILED\n")
    return 1


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        return selftest()
    contract_p = report = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--report" and i + 1 < len(argv):
            report = argv[i + 1]; i += 2
        elif a == "--evidence" and i + 1 < len(argv):
            i += 2                      # 预留：实测孔自动分组（当前用合同声明）
        elif a.startswith("--"):
            sys.stderr.write("未知参数: %s\n" % a); return EXIT_INVALID
        else:
            contract_p = a; i += 1
    if not contract_p or not os.path.isfile(contract_p):
        sys.stderr.write(__doc__ or ""); return EXIT_INVALID
    res = run(_yaml(contract_p))
    if report:
        os.makedirs(os.path.dirname(os.path.abspath(report)) or ".", exist_ok=True)
        with open(report, "w", encoding="utf-8") as fh:
            json.dump(res, fh, ensure_ascii=False, indent=2)
    for v in res["violations"]:
        sys.stderr.write("  - 孔组 %r: %s（偏移 %smm）\n"
                         % (v["name"], v["status"],
                            v.get("radial_offset_mm", v.get("reason"))))
    if res["status"] == "PASSED":
        sys.stdout.write("HOLE_ALIGNMENT_OK groups=%d\n" % res["n_groups"])
        return EXIT_OK
    if res["status"] == "NO_HOLES":
        sys.stdout.write("HOLE_ALIGNMENT_OK 显式声明无螺栓孔组（%s）\n"
                         % res.get("reason", ""))
        return EXIT_OK
    if res["status"] == "UNDECLARED":
        sys.stderr.write(
            "ERROR HOLE_ALIGNMENT_UNDECLARED: 合同没声明 "
            "acceptance.hole_alignment.groups。教材 5.1.4 要求查孔对齐；"
            "纯结构件（无螺栓孔）请显式写 groups: [] 并说明理由。\n")
        return EXIT_UNDECLARED
    sys.stderr.write("ERROR HOLE_MISALIGNED: %d 组孔不对齐\n"
                     % len(res["violations"]))
    return EXIT_MISALIGNED


if __name__ == "__main__":
    sys.exit(main())
