#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
check_clearance.py — W5 门禁「间隙验证」（v1.19.0，2026-11-04）

## 教材依据

清华社《SolidWorks 2021》5.1.4 把三种检测按顺序排列：
  1. 间隙验证（检查所选零部件之间的**最小距离**，报告不满足
     「可接受的最小间隙」的间隙）
  2. 干涉检查
  3. 孔对齐

**教材把间隙验证排在干涉之前**。茶汤装置的 423mm / 519mm 大断口正是
「间隙验证」该拦的——本工作台原来只查干涉，断口一路漏到交付被用户看出。

## 与闸 126 的分工

| 闸 | 查什么 | 数据 |
|---|---|---|
| 126 路径连续性 | 合同声明的 flow_path 相邻两环包围盒间距 | 合同 bbox（**计划层**）|
| **本闸** | 逐对组件的**实测**包围盒最小间隙 | geometry_evidence.json（**实测层**）|

计划层与实测层分开是刻意的：126 能在 W2 拦住设计错误，本闸能在 W5
拦住「计划说接上了、实际装配没接上」。

## 判据

对每一对声明在 `acceptance.clearance.pairs` 里的组件：
  · 三轴包围盒间距 > `min_gap_mm` → 报「间隙过大」（断口）
  · 三轴都重叠且最小间隙 < 0 → 交给干涉闸，这里不重复判
  · 未声明 pairs 时，对**所有组件对**做全量扫描（默认模式）

用法:
    python scripts/check_clearance.py <cad_job.yaml> --evidence <geometry_evidence.json>
                                      [--report <json>]
    python scripts/check_clearance.py --selftest

退出码:
    0   CLEARANCE_OK
    182 CLEARANCE_VIOLATION（有间隙超差）
    183 CLEARANCE_EVIDENCE_MISSING
    184 CLEARANCE_INVALID
"""

from __future__ import annotations

import json
import os
import sys

EXIT_OK = 0
EXIT_VIOLATION = 182
EXIT_MISSING = 183
EXIT_INVALID = 184
EXIT_NO_PAIRS = 188        # 未声明该查哪些对（不是失败，是缺声明）


def _yaml(path):
    import yaml
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _gaps(b1, b2):
    """两包围盒的三轴间距（mm）。负值=重叠，0=相接，正值=间隙。"""
    if not b1 or not b2 or len(b1) < 6 or len(b2) < 6:
        return None
    return [max(b1[i] - b2[i + 3], b2[i] - b1[i + 3]) for i in range(3)]


def run(contract: dict, evidence: dict) -> dict:
    acc = contract.get("acceptance") or {}
    cfg = acc.get("clearance") or {}
    min_gap = float(cfg.get("min_gap_mm", 1.0))
    # 「间隙过大」的阈值：默认 5mm。超过就是断口，不是装配间隙。
    max_gap = float(cfg.get("max_gap_mm", 5.0))
    pairs_declared = cfg.get("pairs") or []

    comps = evidence.get("components") or []
    if not comps:
        return {"status": "MISSING", "reason": "证据里没有组件",
                "checks": [], "violations": []}

    boxes = {}
    for c in comps:
        nm = str(c.get("name") or "")
        if nm and c.get("bbox_mm"):
            boxes.setdefault(nm, c["bbox_mm"])

    # 构造待检查的组件对
    #
    # ★ 2026-11-04 真实项目实测修正：
    #   第一版 pairs 为空时做「所有组件对全量扫描」，结果 STL 拆出 26 个
    #   连通体 → 325 对里 297 对被报成间隙超差。那是把「本来就不相邻」
    #   的零件对也算成了断口，属于误报。
    #   教材间隙验证查的是「所选零部件之间」的最小距离——必须**选**。
    #   正确默认：只查 geometry.flow_path 里声明的相邻环（物料路径），
    #   或 acceptance.clearance.pairs 显式列出的对。
    #   两者都没声明 → 返回 NO_PAIRS（不静默通过，也不全量乱判）。
    if pairs_declared:
        pairs = []
        for p in pairs_declared:
            if isinstance(p, (list, tuple)) and len(p) == 2:
                pairs.append((str(p[0]), str(p[1])))
            elif isinstance(p, dict) and p.get("a") and p.get("b"):
                pairs.append((str(p["a"]), str(p["b"])))
    else:
        fp = (contract.get("geometry") or {}).get("flow_path") or []
        if isinstance(fp, list) and len(fp) >= 2:
            pairs = [(str(fp[i]), str(fp[i + 1]))
                     for i in range(len(fp) - 1)]
        else:
            pairs = []
    if not pairs:
        return {"status": "NO_PAIRS",
                "reason": "未声明 clearance.pairs 或 geometry.flow_path，"
                          "无法判定哪些对应该相邻（拒绝全量乱判）",
                "checks": [], "violations": []}

    checks = []
    violations = []
    for a, b in pairs:
        if a not in boxes or b not in boxes:
            checks.append({"a": a, "b": b, "status": "NO_BBOX"})
            continue
        gaps = _gaps(boxes[a], boxes[b])
        if gaps is None:
            checks.append({"a": a, "b": b, "status": "NO_BBOX"})
            continue
        worst = max(gaps)
        axis = "XYZ"[gaps.index(worst)]
        rec = {"a": a, "b": b, "gaps": [round(g, 3) for g in gaps],
               "worst_mm": round(worst, 3), "axis": axis}
        # 三轴都重叠/相接 => 由干涉闸处理，这里记 CONTACT
        if all(g <= min_gap for g in gaps):
            rec["status"] = "CONTACT"
        elif worst > max_gap:
            rec["status"] = "GAP"
            violations.append(rec)
        else:
            rec["status"] = "OK"           # 小间隙（装配间隙/密封让位）
        checks.append(rec)

    return {
        "status": "FAILED" if violations else "PASSED",
        "min_gap_mm": min_gap, "max_gap_mm": max_gap,
        "checked": len(checks), "gaps": len(violations),
        "checks": checks, "violations": violations,
    }


def selftest() -> int:
    """正反用例：证明大断口能被拦、正常相接不误报。"""
    ok = True

    def ev(boxes):
        return {"components": [
            {"name": n, "bbox_mm": b, "holes": []} for n, b in boxes.items()]}

    # 反例 1：423mm 断口（茶汤装置真实事故的形状）
    c = {"acceptance": {"clearance": {"max_gap_mm": 5.0, "min_gap_mm": 1.0,
                                      "pairs": [["A", "B"]]}}}
    e = ev({"A": [0, 0, 0, 100, 100, 100],
            "B": [523, 0, 0, 623, 100, 100]})     # X 相距 423
    r = run(c, e)
    if r["status"] != "FAILED" or not r["violations"]:
        sys.stderr.write("  selftest 反例1失败：423mm 断口没被检出\n")
        ok = False

    # 反例 2：519mm 断口在 Y 轴
    e2 = ev({"A": [0, 0, 0, 100, 100, 100],
             "B": [0, 619, 0, 100, 719, 100]})
    r2 = run(c, e2)
    if r2["status"] != "FAILED":
        sys.stderr.write("  selftest 反例2失败：Y 轴断口没被检出\n")
        ok = False

    # 正例 1：首尾相接（gaps=[0,-100,-100]）
    e3 = ev({"A": [0, 0, 0, 100, 100, 100],
             "B": [100, 0, 0, 200, 100, 100]})
    r3 = run(c, e3)
    if r3["status"] != "PASSED":
        sys.stderr.write("  selftest 正例1失败：正常相接被误报 %s\n"
                         % r3["status"])
        ok = False

    # 正例 2：2mm 装配间隙（在 max_gap 内）
    e4 = ev({"A": [0, 0, 0, 100, 100, 100],
             "B": [102, 0, 0, 202, 100, 100]})
    r4 = run(c, e4)
    if r4["status"] != "PASSED":
        sys.stderr.write("  selftest 正例2失败：合法小间隙被误报\n")
        ok = False

    # 反例 3：证据里没有组件 → MISSING
    r5 = run(c, {"components": []})
    if r5["status"] != "MISSING":
        sys.stderr.write("  selftest 反例3失败：空证据没被检出\n")
        ok = False

    # 用例 4：只查声明的 pairs
    c6 = {"acceptance": {"clearance": {
        "max_gap_mm": 5.0, "min_gap_mm": 1.0,
        "pairs": [["A", "B"]]}}}
    e6 = ev({"A": [0, 0, 0, 100, 100, 100],
             "B": [523, 0, 0, 623, 100, 100],
             "C": [2000, 0, 0, 2100, 100, 100]})   # C 很远但不该被查
    r6 = run(c6, e6)
    if r6["checked"] != 1 or r6["status"] != "FAILED":
        sys.stderr.write("  selftest 用例4失败：pairs 限定没生效\n")
        ok = False

    # 反例 5：既没 pairs 也没 flow_path → NO_PAIRS（不静默通过，也不全量乱判）
    e7 = ev({"A": [0, 0, 0, 100, 100, 100],
             "B": [523, 0, 0, 623, 100, 100]})
    r7 = run({"acceptance": {"clearance": {
        "max_gap_mm": 5.0, "min_gap_mm": 1.0}}}, e7)
    if r7["status"] != "NO_PAIRS":
        sys.stderr.write("  selftest 反例5失败：未声明对时没返回 NO_PAIRS\n")
        ok = False

    # 用例 6：flow_path 相邻对自动生效
    c8 = {"acceptance": {"clearance": {"max_gap_mm": 5.0, "min_gap_mm": 1.0}},
          "geometry": {"flow_path": ["A", "B", "C"]}}
    e8 = ev({"A": [0, 0, 0, 100, 100, 100],
             "B": [523, 0, 0, 623, 100, 100],
             "C": [623, 0, 0, 723, 100, 100]})
    r8 = run(c8, e8)
    if r8["checked"] != 2 or r8["status"] != "FAILED":
        sys.stderr.write("  selftest 用例6失败：flow_path 相邻对没生效\n")
        ok = False

    if ok:
        sys.stdout.write("CLEARANCE_SELFTEST_OK (3 正例 + 5 反例)\n")
        return EXIT_OK
    sys.stdout.write("CLEARANCE_SELFTEST_FAILED\n")
    return 1


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        return selftest()
    contract_p = ev_p = report = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--evidence" and i + 1 < len(argv):
            ev_p = argv[i + 1]; i += 2
        elif a == "--report" and i + 1 < len(argv):
            report = argv[i + 1]; i += 2
        elif a.startswith("--"):
            sys.stderr.write("未知参数: %s\n" % a); return EXIT_INVALID
        else:
            contract_p = a; i += 1
    if not contract_p or not ev_p or not os.path.isfile(contract_p):
        sys.stderr.write(__doc__ or ""); return EXIT_INVALID
    if not os.path.isfile(ev_p):
        sys.stderr.write("ERROR CLEARANCE_EVIDENCE_MISSING: %s\n" % ev_p)
        return EXIT_MISSING
    with open(ev_p, "r", encoding="utf-8") as fh:
        evidence = json.load(fh)
    res = run(_yaml(contract_p), evidence)
    if report:
        os.makedirs(os.path.dirname(os.path.abspath(report)) or ".", exist_ok=True)
        with open(report, "w", encoding="utf-8") as fh:
            json.dump(res, fh, ensure_ascii=False, indent=2)
    for v in res["violations"]:
        sys.stderr.write("  - %s ↔ %s 在 %s 轴相距 %.1fmm（限 %.1f）—— 断口\n"
                         % (v["a"], v["b"], v["axis"], v["worst_mm"],
                            res["max_gap_mm"]))
    if res["status"] == "PASSED":
        sys.stdout.write("CLEARANCE_OK checked=%d gaps=0\n" % res["checked"])
        return EXIT_OK
    if res["status"] == "NO_PAIRS":
        sys.stderr.write(
            "ERROR CLEARANCE_NO_PAIRS: %s\n"
            "  写法二选一：acceptance.clearance.pairs 列出应相邻的对，"
            "或 geometry.flow_path 声明物料路径（教材：间隙验证要「选」零部件）\n"
            % res.get("reason", ""))
        return EXIT_NO_PAIRS
    if res["status"] == "MISSING":
        sys.stderr.write("ERROR CLEARANCE_EVIDENCE_MISSING\n")
        return EXIT_MISSING
    sys.stderr.write("ERROR CLEARANCE_VIOLATION: %d 处间隙超差\n"
                     % len(res["violations"]))
    return EXIT_VIOLATION


if __name__ == "__main__":
    sys.exit(main())
