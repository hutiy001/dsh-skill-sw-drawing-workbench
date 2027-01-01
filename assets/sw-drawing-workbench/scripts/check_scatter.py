#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
check_scatter.py — W5 门禁「装配散落检测」（v1.24.0，2026-12-01）

## 为什么需要它

真机事故（用户原话，2026-12-01）：「装配零件时，总是零零散散，东一块西一块，
错误很多」。七道门禁全是**数值/结构判据**——身份数个数、mesh 查水密、干涉查重叠、
配合构型对孔心、能动性看转动、结构取证对清单、目视靠人工签认。
**没有一道闸检查「整体布局是否紧凑成组」**：

  · check_clearance.py 只查合同声明的 flow_path 传力链，非传力组件不管；
    且第一版"全量扫描所有组件对"被 26 个连通体 × 325 对的误报教训否决过，
    退化成"不声明就不查"（NO_PAIRS）；
  · check_envelope.py 查 min_bbox **下限**（整机别太小），没有 max **上限**
    （整机别太散太宽）——max_bbox_mm 字段在 validate_contract.py 里
    曾被注释为"写了没人读"的哑字段；
  · 干涉闸天然偏爱散开摆放：互不接触 = 零干涉 = 通过。

于是"每个零件都对，但装配体东一块西一块"能一路绿到交付。

## 判据（确定性，零模型依赖）

  1. **配合链连通**：组件 bbox 间隙图（间隙 ≤ link_gap_mm 连边）的
     连通分量数必须 == 1。散落 = 出现 ≥ 2 个互不接触的簇。
  2. **包络上限**：装配体总 bbox ≤ 合同 envelope.max_bbox_mm
     （只有声明了才查，不声明不强制——让这个哑字段重新被读）。
  3. 单组件装配天然连通（跳过判据 1）。

阈值 `link_gap_mm` 取自 acceptance.scatter.link_gap_mm，默认 20mm：
正常装配相邻件要么接触要么留装配级间隙，60mm 量级以上出现"该连不连"
就是散落。取 20 而非 5 是留出长导杆/拉杆类正常间隙的容错。

用法:
    python scripts/check_scatter.py <cad_job.yaml> --evidence <geometry_evidence.json>
                                   [--report <json>]
    python scripts/check_scatter.py --selftest

退出码:
    0   SCATTER_OK（紧凑成组）
    192 SCATTER_VIOLATION（散落成多簇 / 超出包络上限）
    193 SCATTER_EVIDENCE_MISSING（没有组件 bbox 可判）
    194 SCATTER_INVALID（参数/输入非法）
"""

from __future__ import annotations

import json
import os
import sys

EXIT_OK = 0
EXIT_VIOLATION = 192
EXIT_MISSING = 193
EXIT_INVALID = 194


def _yaml(path):
    import yaml
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _gaps(b1, b2):
    """两包围盒的三轴间距（mm）。负值=重叠，0=相接，正值=间隙。"""
    if not b1 or not b2 or len(b1) < 6 or len(b2) < 6:
        return None
    return [max(b1[i] - b2[i + 3], b2[i] - b1[i + 3]) for i in range(3)]


def _union_find(n):
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    return find, union


def run(contract: dict, evidence: dict) -> dict:
    acc = contract.get("acceptance") or {}
    sc = acc.get("scatter") or {}
    link_gap = float(sc.get("link_gap_mm", 20.0))
    if link_gap < 0:
        return {"status": "INVALID", "reason": "link_gap_mm 不能为负"}

    env = contract.get("envelope") or {}
    max_bbox = env.get("max_bbox_mm")

    comps = evidence.get("components") or []
    if not comps:
        return {"status": "MISSING", "reason": "证据里没有组件",
                "clusters": [], "bbox_violation": None}

    names, boxes = [], []
    for c in comps:
        nm = str(c.get("name") or "")
        if nm and c.get("bbox_mm"):
            names.append(nm)
            boxes.append([float(v) for v in c["bbox_mm"]])
    if len(names) < 2:
        # 单组件（甚至零组件带 bbox）：无散落可言，只查包络上限
        single = len(names) == 1
        violations = []
        if max_bbox is not None and single:
            mb = [float(v) for v in max_bbox]
            whole = boxes[0]
            over = [max(whole[i + 3] - whole[i]) - max(mb[i], 0.0) > 1e-6
                    for i in range(3)]
            if any(over):
                violations.append({
                    "kind": "max_bbox", "actual_mm": [round(
                        max(whole[i + 3] - whole[i]), 3) for i in range(3)],
                    "limit_mm": mb})
        status = "VIOLATION" if violations else "SCATTER_OK"
        return {"status": status, "clusters": [[n] for n in names],
                "cluster_count": len(names), "link_gap_mm": link_gap,
                "bbox_violation": violations[0] if violations else None,
                "checked_chain": False}

    # --- 判据 1：间隙图连通分量 ---
    find, union = _union_find(len(names))
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            g = _gaps(boxes[i], boxes[j])
            if g is None:
                continue
            if max(g) <= link_gap:
                union(i, j)

    groups = {}
    for i in range(len(names)):
        groups.setdefault(find(i), []).append(names[i])
    clusters = list(groups.values())

    # --- 判据 2：装配体总 bbox ≤ envelope.max_bbox_mm ---
    whole = [min(b[i] for b in boxes) for i in range(3)]
    whole_hi = [max(b[i + 3] for b in boxes) for i in range(3)]
    whole_size = [round(whole_hi[i] - whole[i], 3) for i in range(3)]
    bbox_violation = None
    if max_bbox is not None:
        mb = [float(v) for v in max_bbox]
        over = [whole_size[i] > mb[i] + 1e-6 for i in range(3)]
        if any(over):
            bbox_violation = {
                "kind": "max_bbox", "actual_mm": whole_size, "limit_mm": mb}

    scattered = len(clusters) > 1
    status = "VIOLATION" if (scattered or bbox_violation) else "SCATTER_OK"
    return {
        "status": status,
        "clusters": clusters,
        "cluster_count": len(clusters),
        "link_gap_mm": link_gap,
        "max_bbox_mm": max_bbox,
        "overall_bbox_mm": whole_size,
        "bbox_violation": bbox_violation,
        "checked_chain": True,
        "reason": None if status == "SCATTER_OK" else
        ("组件散落成 %d 个互不接触的簇（判散落的阈值 link_gap_mm=%.1f）"
         % (len(clusters), link_gap)) if scattered else
        ("装配体总 bbox %s 超出合同 envelope.max_bbox_mm %s"
         % (whole_size, max_bbox)),
    }


def selftest() -> int:
    ok = True

    def ev(boxes):
        return {"components": [
            {"name": n, "bbox_mm": b} for n, b in boxes.items()]}

    base = {"acceptance": {"scatter": {}},
            "envelope": {}}

    # 正例 1：链式相接，A-B-C 一条链 → 单簇
    e1 = ev({"A": [0, 0, 0, 100, 20, 20],
             "B": [100, 0, 0, 200, 20, 20],
             "C": [200, 0, 0, 300, 20, 20]})
    r = run(base, e1)
    if r["status"] != "SCATTER_OK" or r["cluster_count"] != 1:
        sys.stderr.write("  selftest 正例1失败：相接链被判散落 %s\n" % r["status"])
        ok = False

    # 反例 1：A-B 相接，但 C 孤零零在 500mm 之外 → 2 簇
    e2 = ev({"A": [0, 0, 0, 100, 20, 20],
             "B": [100, 0, 0, 200, 20, 20],
             "C": [700, 0, 0, 800, 20, 20]})
    r = run(base, e2)
    if r["status"] != "VIOLATION" or r["cluster_count"] != 2:
        sys.stderr.write("  selftest 反例1失败：500mm 外孤件没被判散落 %s\n"
                         % r["status"])
        ok = False

    # 反例 2：两簇各成一体（东一块西一块的典型形状）
    e3 = ev({"A": [0, 0, 0, 100, 100, 100],
             "B": [90, 0, 0, 190, 100, 100],
             "C": [1000, 0, 0, 1100, 100, 100],
             "D": [1090, 0, 0, 1190, 100, 100]})
    r = run(base, e3)
    if r["status"] != "VIOLATION" or r["cluster_count"] != 2:
        sys.stderr.write("  selftest 反例2失败：双簇没被判散落 %s\n" % r["status"])
        ok = False

    # 正例 2：小装配间隙（8mm 装配间隙在 link_gap 内）→ 单簇
    e4 = ev({"A": [0, 0, 0, 100, 20, 20],
             "B": [108, 0, 0, 208, 20, 20]})
    r = run(base, e4)
    if r["status"] != "SCATTER_OK":
        sys.stderr.write("  selftest 正例2失败：8mm 装配间隙被误判散落\n")
        ok = False

    # 反例 3：总 bbox 超出 envelope.max_bbox_mm（哑字段被读）
    # 两件同尺寸组件总尺寸 150mm，上限给 100mm → 只应触发包络上限、不该触发散落
    c5 = {"acceptance": {"scatter": {}},
          "envelope": {"max_bbox_mm": [100, 100, 100]}}
    e5 = ev({"A": [0, 0, 0, 150, 150, 150],
             "B": [0, 0, 0, 150, 150, 150]})
    r = run(c5, e5)
    if r["status"] != "VIOLATION" or not r["bbox_violation"]:
        sys.stderr.write("  selftest 反例3失败：超出 max_bbox_mm 没被拦 %s\n"
                         % r["status"])
        ok = False
    if r.get("cluster_count") != 1:
        sys.stderr.write("  selftest 反例3失败：同尺寸组件被误判成多簇\n")
        ok = False

    # 正例 3：总 bbox 在 max_bbox_mm 内 → OK
    c6 = {"acceptance": {"scatter": {}},
          "envelope": {"max_bbox_mm": [300, 300, 300]}}
    e6 = ev({"A": [0, 0, 0, 150, 150, 150],
             "B": [0, 0, 0, 150, 150, 150]})
    r = run(c6, e6)
    if r["status"] != "SCATTER_OK":
        sys.stderr.write("  selftest 正例3失败：max_bbox 合规被判违规\n")
        ok = False

    # 反例 4：证据没有组件 → MISSING
    r = run(base, {"components": []})
    if r["status"] != "MISSING":
        sys.stderr.write("  selftest 反例4失败：空证据没被检出\n")
        ok = False

    # 用例 1：自定义 link_gap_mm（链条中间 25mm 缝，阈值 30 → 连通）
    c7 = {"acceptance": {"scatter": {"link_gap_mm": 30.0}}}
    e7 = ev({"A": [0, 0, 0, 100, 20, 20],
             "B": [125, 0, 0, 225, 20, 20]})
    r = run(c7, e7)
    if r["status"] != "SCATTER_OK" or r["cluster_count"] != 1:
        sys.stderr.write("  selftest 用例1失败：link_gap 配置没生效\n")
        ok = False

    if ok:
        sys.stdout.write("SCATTER_SELFTEST_OK (3 正例 + 4 反例)\n")
        return EXIT_OK
    sys.stdout.write("SCATTER_SELFTEST_FAILED\n")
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
        sys.stderr.write("ERROR SCATTER_EVIDENCE_MISSING: %s\n" % ev_p)
        return EXIT_MISSING
    with open(ev_p, "r", encoding="utf-8") as fh:
        evidence = json.load(fh)
    res = run(_yaml(contract_p), evidence)
    if not report:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import logio
        report = logio.review_report_path(contract_p, logio.EVIDENCE_SCATTER)
    if report:
        os.makedirs(os.path.dirname(os.path.abspath(report)) or ".", exist_ok=True)
        with open(report, "w", encoding="utf-8") as fh:
            json.dump(res, fh, ensure_ascii=False, indent=2)
    if res["status"] == "SCATTER_OK":
        sys.stdout.write("SCATTER_OK clusters=1 max_bbox=%s\n"
                         % (res.get("max_bbox_mm") or "未声明"))
        return EXIT_OK
    if res["status"] == "MISSING":
        sys.stderr.write("ERROR SCATTER_EVIDENCE_MISSING %s\n" % res["reason"])
        return EXIT_MISSING
    for cl in res.get("clusters", []):
        if len(res["clusters"]) > 1:
            sys.stderr.write("  - 簇[%s]：%s\n" % (",".join(cl[:6]),
                                                  "、".join(cl[:6])))
    bv = res.get("bbox_violation")
    if bv:
        sys.stderr.write("  - 装配体总 bbox %s 超出上限 %s\n"
                         % (bv["actual_mm"], bv["limit_mm"]))
    sys.stderr.write("ERROR SCATTER_VIOLATION: %s\n" % res.get("reason"))
    return EXIT_VIOLATION


if __name__ == "__main__":
    sys.exit(main())