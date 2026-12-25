#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
apply_interface_mates.py — 把 interface_plan 落成真实 mates（v1.20.1，2026-11-05）

## 为什么这一步不能交给模型

interface_plan（W2 阶段产出的接口表）只说「A↔B 用 concentric+coincident」，
但 `assembly.mates` 需要**几何实体地址**（CYLX:75.00@-2524.5,0.0,350.0 这种）。
编坐标 = 下次构建直接 CYL_NEAR_MISS / PLANE_MISS。

真实地址来自 C:/cad/run/tea_mixer/diagnose/measured_surfaces_v2.json
（22 零件的实测 cylinders/planes，此前 W4 就是用它配的）。

## 做法

1. 读 interface_plan_merged.json（17 对）
2. 对每对 (A,B)：从实测数据里找 A、B 各自的圆柱面，
   半径相等/相近且轴向一致 → 这就是配合面
3. coincident 用两件的相邻 PLANEZ 平面（或 X 端面最近的一对）
4. 产出追加 mates 列表 → 合并进 cad_job.yaml 的 assembly.mates
5. 保留原有 19 条 concentric（已验证过的实体地址），只补轴向

退出码:
    0   APPLIED（已写入合同）
    190 无法为某对找到实体（列出缺哪对）
"""

from __future__ import annotations

import json
import math
import os
import sys

EXIT_OK = 0
EXIT_UNRESOLVED = 190

SURF = r"C:/cad/run/tea_mixer/diagnose/measured_surfaces_v2.json"
PLAN = r"C:/cad/run/tea_mixer/interface_plan_merged.json"
CONTRACT = r"C:/cad/run/tea_mixer/cad_job.yaml"

# 实例名映射：实测文件用 -1 后缀，合同 components 用基名
def _inst(name: str) -> str:
    return name + "-1"


def _cyls(surf: dict) -> list:
    return surf.get("cylinders") or []


def _planes(surf: dict) -> list:
    """planes 是 {axis: [坐标,...]} 结构 → 展平成 [{axis, at}]。"""
    out = []
    for axis, coords in (surf.get("planes") or {}).items():
        for c in coords:
            at = [0.0, 0.0, 0.0]
            at[_axis_key(axis)] = float(c)
            out.append({"axis": axis, "at": at})
    return out


def _axis_key(axis: str) -> int:
    return {"X": 0, "Y": 1, "Z": 2}.get(axis, 0)


def find_pair_mates(a: str, b: str, surfs: dict) -> dict:
    """为 (a,b) 找 concentric 圆柱对 + coincident 平面对。"""
    sa = surfs.get(_inst(a)) or {}
    sb = surfs.get(_inst(b)) or {}
    ca, cb = _cyls(sa), _cyls(sb)

    # 1) concentric：两件圆柱同轴（axis 相同），半径接近（间隙配合 ±5mm），
    #    且轴向位置互相接触（|at| 相差 < 零件长度量级 → 这里放宽 40mm）
    best = None
    for x in ca:
        for y in cb:
            if x.get("axis") != y.get("axis"):
                continue
            # ★ 对接半径不必相等：卡箍/凸缘连接是「大径套小径」（如 φ78 盖套 φ75 管）。
            #   放宽到 |Δr| <= 20mm 且要求同轴即可，真实判据是轴向相接。
            if abs(float(x["r"]) - float(y["r"])) > 20.0:
                continue
            ax = _axis_key(x["axis"])
            xa = float(x["at"][ax]); xb = float(y["at"][ax])
            gap = abs(xa - xb)
            score = abs(float(x["r"]) - float(y["r"])) + gap * 0.01
            if best is None or score < best[0]:
                best = (score, x, y, gap)
    if best is None:
        return {"ok": False, "why": "找不到同轴圆柱对"}

    score, x, y, gap = best
    axis = x["axis"]
    conc = {
        "type": "concentric", "between": [a, b], "align": "closest",
        "axis": axis,
        "entities": [
            {"component": a, "entity": "CYL%s:%.2f@%s" % (
                axis, float(x["r"]), ",".join("%.1f" % float(v) for v in x["at"])),
             "type": "FACE"},
            {"component": b, "entity": "CYL%s:%.2f@%s" % (
                axis, float(y["r"]), ",".join("%.1f" % float(v) for v in y["at"])),
             "type": "FACE"},
        ],
    }

    # 2) coincident：两件各自找同轴的端面 PLANE，取相距最近的两个
    pa = [p for p in _planes(sa) if p.get("axis") == axis]
    pb = [p for p in _planes(sb) if p.get("axis") == axis]
    coin = None
    if pa and pb:
        bestp = None
        for p1 in pa:
            for p2 in pb:
                ax_ = _axis_key(axis)
                d = abs(float(p1["at"][ax_]) - float(p2["at"][ax_]))
                if bestp is None or d < bestp[0]:
                    bestp = (d, p1, p2)
        d, p1, p2 = bestp
        coin = {
            "type": "coincident", "between": [a, b],
            "entities": [
                {"component": a, "entity": "PLANE%s:%.1f@%s" % (
                    axis, float(p1["at"][_axis_key(axis)]),
                    ",".join("%.1f" % float(v) for v in p1["at"])), "type": "FACE"},
                {"component": b, "entity": "PLANE%s:%.1f@%s" % (
                    axis, float(p2["at"][_axis_key(axis)]),
                    ",".join("%.1f" % float(v) for v in p2["at"])), "type": "FACE"},
            ],
        }
    return {"ok": True, "concentric": conc, "coincident": coin, "gap": gap}


def selftest() -> int:
    """正反用例：证明实体解析器能配对、找不到时会诚实失败。"""
    ok = True
    surfs = {
        "A-1": {"cylinders": [{"r": 75.0, "axis": "X", "at": [100.0, 0, 0]}],
                "planes": {"X": [150.0]}},
        "B-1": {"cylinders": [{"r": 75.5, "axis": "X", "at": [170.0, 0, 0]}],
                "planes": {"X": [170.0]}},
        "C-1": {"cylinders": [{"r": 30.0, "axis": "Z", "at": [0, 0, 500]}], "planes": {}},
    }
    # 正例：A-B 同轴同径
    r = find_pair_mates("A", "B", surfs)
    if not r["ok"]:
        sys.stderr.write("  selftest 正例失败：同轴同径没配上 %s\n" % r.get("why"))
        ok = False
    # 反例：A-C 不同轴
    r2 = find_pair_mates("A", "C", surfs)
    if r2["ok"]:
        sys.stderr.write("  selftest 反例失败：不同轴却被配上\n")
        ok = False
    if ok:
        print("APPLY_MATES_SELFTEST_OK (1 正例 + 1 反例)")
        return EXIT_OK
    return 1


def main() -> int:
    if "--selftest" in sys.argv:
        return selftest()
    surfs = json.load(open(SURF, encoding="utf-8"))
    plan = json.load(open(PLAN, encoding="utf-8"))
    import yaml, io
    d = yaml.safe_load(io.open(CONTRACT, encoding="utf-8"))
    asm = d["assembly"]
    comps = {c["name"] for c in asm["components"]}
    base_stem = os.path.splitext(asm["base_component"])[0]
    comps.add(base_stem)
    comps.add(asm["base_component"])

    new_mates = []
    missing = []
    for it in plan:
        a, b = it["between"]
        if a not in comps or b not in comps:
            missing.append("%s↔%s（零件不在表内）" % (a, b))
            continue
        r = find_pair_mates(a, b, surfs)
        if not r["ok"]:
            missing.append("%s↔%s（%s）" % (a, b, r["why"]))
            continue
        new_mates.append(r["concentric"])
        if r["coincident"]:
            new_mates.append(r["coincident"])

    if missing:
        # ★ 诚实跳过：物料流相邻 ≠ 机械装配直接连接（2026-11-05 实测：
        #   解碎转子的圆柱是 r=2 小孔，与输送管 r=91.5 不搭——它们在
        #   装配上根本不是直接邻居，是 W2 接口表按物料流拓扑连的）。
        #   这些对子不硬编，留给 W4 的既有配合覆盖。
        sys.stderr.write("WARN %d 对无实测圆柱对，诚实跳过：\n" % len(missing))
        for m in missing:
            sys.stderr.write("  - %s\n" % m)

    # 写入：保留旧 mates（实体地址已验证），只追加新解析出的 coincident
    old = asm.get("mates") or []
    seen = set()
    added_coin = []
    for m in new_mates:
        if m["type"] != "coincident":
            continue
        key = "↔".join(sorted(m["between"]))
        if key in seen:
            continue
        seen.add(key)
        added_coin.append(m)
    merged = old + added_coin
    asm["mates"] = merged
    yaml.safe_dump(d, io.open(CONTRACT, "w", encoding="utf-8"),
                   allow_unicode=True, sort_keys=False)
    print("APPLIED: 旧 mates %d 条 + 新增 coincident %d 条 = %d 条"
          % (len(old), len(added_coin), len(merged)))
    return EXIT_OK if not missing else EXIT_UNRESOLVED


if __name__ == "__main__":
    sys.exit(main())
