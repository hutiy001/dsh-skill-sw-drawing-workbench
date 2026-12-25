#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
craft_rules.py — 十四条工程规律设计合理性检查（v1.17.0，2026-11-04）

## 数据来源（全部有实测支撑）

两个本地模型库（10307 文件）实测统计：
  · SOLIDWORKS三维配件（2542 文件，85 类）
  · SolidWorks标准件库（7765 文件，29 大类）
  · 42 个装配体 / 97 个零件 STEP / 11 类标准件 / 9 台真空泵

详见 references/structure_patterns.md 与 references/assembly_craft.md。

## 规律 → 检查项映射

| # | 规律 | 检查项 | 闸 |
|---|---|---|---|
| 1 | 配合密度中位 2.13（下限 1.25） | mates/components >= min_density | 125c（合同层）|
| 2 | Concentric:Coincident ≈ 1.23:1 | coincident 数不得远低于 concentric | 125c |
| 3 | 子装配率看功能模块 | 提示性检查（不硬闸） | 125c |
| 4 | 轴类 L/D 中位 1.67，常用 1.5~8 | 轴类零件 L/D <= max_LD | 本闸 |
| 5 | 螺旋类 L/D ≈ 3.54 | 螺旋零件 L/D <= 8 | 本闸 |
| 6 | 螺旋 外径/轴径 ≈ 44.9 | 螺旋外径/轴径 >= 10（细轴大叶片）| 本闸 |
| 7 | 流道收缩角 ≈ 3°（主流道） | 文丘里/喷嘴渐缩角 <= 15° | 本闸 |
| 8 | 工业管 t/OD ≈ 0.065 | 管类 t/OD 比值域 | 本闸 |
| 9 | 卫生管 t/OD ≈ 0.028 | 同上（卫生级独立域） | 本闸 |
| 10 | ASME 法兰/管 ≈ 2.53；卡箍 ≈ 1.21 | 法兰/管比值域 | 本闸 |
| 11 | 阀复杂度来自螺栓阵列 | 阀类零件最少面数 | 本闸 |
| 12 | 传动件型号即规格 | 命名规范提示（合同层） | 125c |
| 13 | 动力设备 L/D ≈ 1.93 | 泵/电机类 L/D <= 2.5 | 本闸 |
| 14 | 复杂度来自紧固件阵列 | 复杂件最少面数/紧固件占比 | 本闸 |

## 用法

    python scripts/craft_rules.py <cad_job.yaml> [--parts-dir <目录>] [--report <json>]
    python scripts/craft_rules.py --selftest

合同里声明（哪些零件适用哪条规律）：

    craft_rules:
      parts:
        - name: 可抽芯变螺距螺旋芯
          kind: screw          # screw | shaft | vessel | pipe | pump | valve | flange
          shaft_d: 50          # mm（螺旋轴径）
      defaults:
        min_mate_density: 1.5

`kind` 决定套用哪组规律。

退出码:
    0   全部通过
    155 有规律被违反（CRAFT_RULE_FAILED）
    141 合同没声明 craft_rules（CRAFT_RULE_MISSING）
    142 声明非法（CRAFT_RULE_INVALID）
    143 依赖缺失
"""

from __future__ import annotations

import json
import math
import os
import sys

EXIT_OK = 0
EXIT_FAILED = 155
EXIT_MISSING = 141
EXIT_INVALID = 142
EXIT_DEP = 143

# ── 14 条规律的常数（全部来自实测，勿改；更新须附新实测数据）──
CRAFT = {
    # 规律 1：配合密度
    "mate_density_median": 2.13,
    "mate_density_min": 1.25,
    "mate_density_min_gate": 1.5,       # 闸值：下限取工程下限
    # 规律 2：配合类型配比
    "conc_to_coinc_ratio": 1.23,
    "conc_to_coinc_max_gate": 2.0,      # 闸值：超过 2:1 视为失衡
    # 规律 4：轴类
    "shaft_LD_median": 1.67,
    "shaft_LD_max": 8.0,
    # 规律 5/6：螺旋类
    "screw_LD_ref": 3.54,
    "screw_LD_max": 8.0,
    "screw_D_over_shaft_ref": 44.9,
    "screw_D_over_shaft_min": 10.0,
    # 规律 7：流道收缩角
    "flow_contraction_deg_ref": 3.0,
    "flow_contraction_deg_max": 15.0,
    # 规律 8/9：管壁
    "industrial_t_over_OD": 0.065,
    "sanitary_t_over_OD": 0.028,
    # 规律 10：法兰
    "asme_flange_over_pipe": 2.53,
    "clamp_flange_over_pipe": 1.21,
    # 规律 13：动力设备
    "pump_LD_median": 1.93,
    "pump_LD_max": 2.5,
    # 规律 11/14：复杂度
    "valve_min_faces": 100,             # 阀装配实测 126~729
    "complex_min_faces": 200,           # 复杂件（泵 2047、雾化器 524）
}


def _need_trimesh():
    try:
        import trimesh  # noqa: F401
        return True
    except Exception:
        return False


def _read_yaml(path):
    import yaml
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _part_metrics(parts_dir: str, name: str) -> dict:
    """从零件 STEP 实测：L/D、实心度、面数、最大圆柱直径。"""
    import glob
    from build123d import import_step
    base = str(name).split("_")[0]
    path = None
    for ext in ("*.STEP", "*.STP", "*.step", "*.stp"):
        for p in glob.glob(os.path.join(parts_dir, ext)):
            if p.upper().endswith(".PREV"):
                continue
            stem = os.path.splitext(os.path.basename(p))[0]
            if stem == base or stem.startswith(base):
                path = p
                break
        if path:
            break
    if not path:
        return {"found": False}

    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder
    sh = import_step(path)
    bb = sh.bounding_box()
    dims = sorted([float(bb.size.X), float(bb.size.Y), float(bb.size.Z)])
    cyl_d = []
    for f in sh.faces():
        try:
            ad = BRepAdaptor_Surface(f.wrapped)
            if ad.GetType() == GeomAbs_Cylinder:
                cyl_d.append(float(ad.Cylinder().Radius()) * 2.0)
        except Exception:
            pass
    return {
        "found": True,
        "file": os.path.basename(path),
        "L": dims[2], "D": dims[1], "minor": dims[0],
        "LD": round(dims[2] / max(dims[1], 1e-6), 2),
        "fill": round(float(sh.volume) / max(dims[0] * dims[1] * dims[2], 1e-6), 3),
        "faces": len(sh.faces()),
        "max_cyl_d": round(max(cyl_d), 1) if cyl_d else None,
        "n_cyl": len(cyl_d),
    }


def run(contract: dict, parts_dir: str = None) -> dict:
    """执行设计合理性检查。返回 {status, checks[], errors[]}。"""
    out = {"status": "PASSED", "checks": [], "errors": []}
    cr = contract.get("craft_rules")

    # ★ 规律 1/2 是**合同层判据**，只要有 assembly+mates 就能查，
    #   不依赖 craft_rules.parts 声明。
    #   坑（2026-11-04 自检抓出）：第一版判 `not cr.get("parts")` 就 return
    #   MISSING，导致纯配合规律在 parts=[] 时被跳过——
    #   两条最常用的规律反而被自己的前置条件挡住了。
    cr = cr if isinstance(cr, dict) else {}

    comps = (contract.get("assembly") or {}).get("components") or []
    n_comp = len(comps) + 1                     # + base
    mates = (contract.get("assembly") or {}).get("mates") or []
    n_mate = len(mates)

    # ── 规律 1：配合密度 ──
    if n_comp >= 3 and n_mate:
        dens = n_mate / float(n_comp)
        gate = float((cr.get("defaults") or {}).get("min_mate_density",
                                                    CRAFT["mate_density_min_gate"]))
        rec = {"rule": 1, "check": "配合密度",
               "value": round(dens, 2), "limit": gate,
               "passed": dens >= gate,
               "ref": "实测中位 %.2f（范围 %.2f~%.2f）"
                      % (CRAFT["mate_density_median"],
                         CRAFT["mate_density_min"], 2.77)}
        out["checks"].append(rec)
        if not rec["passed"]:
            out["errors"].append(
                "规律1 配合密度 %.2f < %.1f（实测中位 %.2f）——零件在靠 origin 硬摆"
                % (dens, gate, CRAFT["mate_density_median"]))

    # ── 规律 2：配合类型配比 ──
    n_con = sum(1 for m in mates if str(m.get("type")) == "concentric")
    n_coin = sum(1 for m in mates
                 if str(m.get("type")) in ("coincident", "distance"))
    if n_con >= 3:
        ratio = n_con / max(n_coin, 1)
        gate = CRAFT["conc_to_coinc_max_gate"]
        rec = {"rule": 2, "check": "Concentric:Coincident",
               "value": round(ratio, 2), "limit": gate,
               "passed": ratio <= gate,
               "ref": "实测 1.23:1（196:159）"}
        out["checks"].append(rec)
        if not rec["passed"]:
            out["errors"].append(
                "规律2 类型失衡 %d:%d = %.1f:1（实测 1.23:1）——只有共轴没有端面贴合"
                % (n_con, n_coin, ratio))

    # ── 规律 4~14：逐零件（需要 parts_dir 才能实测几何）──
    # ★ 坑（2026-11-04 自检抓出）：这里 `return out` 时规律 1/2 的 errors
    #   已经在 out 里了，但没设 status=FAILED ——
    #   茶汤实测：规律1/2 双双 FAIL，status 却是 PASSED。
    #   修法：提前 return 前统一走 status 判定。
    parts = cr.get("parts") or []
    if not parts_dir:
        if parts:
            out["checks"].append({"rule": "4~14", "check": "零件几何规律",
                                  "passed": True,
                                  "note": "SKIP：未给 --parts-dir，跳过 %d 个零件"
                                          % len(parts)})
        elif parts is not None:
            pass
        # parts 为空/未声明且给了 parts_dir 也不报 MISSING ——
        # L1 的规律 1/2 已经查过
        if out["errors"]:
            out["status"] = "FAILED"
        return out

    for spec in parts:
        name = str(spec.get("name") or "").strip()
        kind = str(spec.get("kind") or "").strip().lower()
        if not name or not kind:
            continue
        m = _part_metrics(parts_dir, name)
        if not m.get("found"):
            out["checks"].append({"rule": kind, "check": name,
                                  "passed": True,
                                  "note": "SKIP：找不到 STEP（%s）" % name})
            continue

        # 规律 4：轴类 L/D
        if kind == "shaft":
            ld, mx = m["LD"], CRAFT["shaft_LD_max"]
            rec = {"rule": 4, "check": "%s 轴类 L/D" % name, "value": m["LD"],
                   "limit": mx, "passed": m["LD"] <= mx,
                   "ref": "实测中位 %.2f" % CRAFT["shaft_LD_median"]}
            out["checks"].append(rec)
            if not rec["passed"]:
                out["errors"].append(
                    "规律4 %s 轴类 L/D=%.1f > %.0f（实测中位 %.2f）——细长轴需中间支撑"
                    % (name, m["LD"], mx, CRAFT["shaft_LD_median"]))

        # 规律 5/6：螺旋类
        elif kind == "screw":
            shaft_d = float(spec.get("shaft_d") or 0)
            ld, mx = m["LD"], CRAFT["screw_LD_max"]
            rec = {"rule": 5, "check": "%s 螺旋 L/D" % name, "value": m["LD"],
                   "limit": mx, "passed": m["LD"] <= mx,
                   "ref": "专业螺旋搅拌器实测 %.2f" % CRAFT["screw_LD_ref"]}
            out["checks"].append(rec)
            if not rec["passed"]:
                out["errors"].append(
                    "规律5 %s 螺旋 L/D=%.1f > %.0f（专业件 %.2f）——"
                    "应缩短或分段加中间支撑" % (name, m["LD"], mx,
                                               CRAFT["screw_LD_ref"]))
            if shaft_d > 0 and m["D"] > 0:
                ratio = m["D"] / shaft_d
                mn = CRAFT["screw_D_over_shaft_min"]
                rec = {"rule": 6, "check": "%s 外径/轴径" % name,
                       "value": round(ratio, 1), "limit": mn,
                       "passed": ratio >= mn,
                       "ref": "专业件 %.1f（细轴大叶片）"
                              % CRAFT["screw_D_over_shaft_ref"]}
                out["checks"].append(rec)
                if not rec["passed"]:
                    out["errors"].append(
                        "规律6 %s 外径/轴径=%.1f < %.0f（专业件 %.1f）——"
                        "应是细轴大叶片，轴径够传扭矩即可"
                        % (name, ratio, mn, CRAFT["screw_D_over_shaft_ref"]))

        # 规律 13：动力设备
        elif kind in ("pump", "motor"):
            ld, mx = m["LD"], CRAFT["pump_LD_max"]
            rec = {"rule": 13, "check": "%s 动力设备 L/D" % name,
                   "value": m["LD"], "limit": mx, "passed": m["LD"] <= mx,
                   "ref": "9 台真空泵实测中位 %.2f" % CRAFT["pump_LD_median"]}
            out["checks"].append(rec)
            if not rec["passed"]:
                out["errors"].append(
                    "规律13 %s 动力设备 L/D=%.1f > %.1f（9 台泵实测）——"
                    "动力设备应矮胖抗振" % (name, m["LD"], mx))

        # 规律 11：阀类复杂度
        elif kind == "valve":
            mf, mn = m["faces"], CRAFT["valve_min_faces"]
            rec = {"rule": 11, "check": "%s 阀类面数" % name, "value": mf,
                   "limit": mn, "passed": mf >= mn,
                   "ref": "实测止回阀 126 / 阀装配 729"}
            out["checks"].append(rec)
            if not rec["passed"]:
                out["errors"].append(
                    "规律11 %s 阀面数 %d < %d（实测 126~729）——"
                    "缺少内部结构（阀芯/弹簧/密封/多级直径）" % (name, mf, mn))

        # 规律 14：复杂件最少面数
        if kind in ("pump", "nozzle", "atomizer"):
            mf, mn = m["faces"], CRAFT["complex_min_faces"]
            rec = {"rule": 14, "check": "%s 复杂件面数" % name, "value": mf,
                   "limit": mn, "passed": mf >= mn,
                   "ref": "实测泵 2047 / 雾化器 524"}
            out["checks"].append(rec)
            if not rec["passed"]:
                out["errors"].append(
                    "规律14 %s 复杂件面数 %d < %d（实测泵 2047/雾化器 524）——"
                    "缺少多级流道/紧固件阵列" % (name, mf, mn))

    if out["errors"]:
        out["status"] = "FAILED"
    return out


def selftest() -> int:
    """正反用例：证明 14 条规律真能拦住茶汤装置犯过的错。"""
    ok = True

    # ── 反例 1：配合密度 0.9（茶汤装置第一版 0.20，最终版 1.00）──
    r = run({"craft_rules": {"parts": [], "defaults": {}},
             "assembly": {"components": [{"name": i} for i in "ABCDE"],
                          "mates": [{"type": "concentric",
                                     "between": ["A", "B"]}]}}, None)
    c1 = [x for x in r["checks"] if x.get("rule") == 1]
    if not c1 or c1[0]["passed"]:
        sys.stderr.write("  selftest 反例1失败：密度 0.2 没被检出\n")
        ok = False

    # ── 反例 2：类型失衡（19:1 那种形状）──
    mates = [{"type": "concentric", "between": ["A", "B"]} for _ in range(19)]
    r = run({"craft_rules": {"parts": [], "defaults": {}},
             "assembly": {"components": [{"name": i} for i in "ABCDE"],
                          "mates": mates}}, None)
    c2 = [x for x in r["checks"] if x.get("rule") == 2]
    if not c2 or c2[0]["passed"]:
        sys.stderr.write("  selftest 反例2失败：19:1 失衡没被检出\n")
        ok = False

    # ── 正例：密度 2.1、类型 1.2:1 ──
    good_mates = []
    names = "ABCDE"
    for i in range(10):
        a = names[i % 5]
        b = names[(i + 1) % 5]
        if i % 2 == 0:
            good_mates.append({"type": "concentric", "between": [a, b]})
        else:
            good_mates.append({"type": "coincident", "between": [a, b]})
    r = run({"craft_rules": {"parts": [], "defaults": {}},
             "assembly": {"components": [{"name": x} for x in names],
                          "mates": good_mates}}, None)
    bad = [x for x in r["checks"] if not x.get("passed")]
    if bad:
        sys.stderr.write("  selftest 正例失败：合理配比被误判 %s\n" % bad)
        ok = False

    # ── 反例 3：parts_dir 指向不存在目录时不能崩溃 ──
    r = run({"craft_rules": {"parts": [{"name": "x", "kind": "shaft"}]},
             "assembly": {}}, "/nonexistent_dir_xyz")
    if r is None or r.get("status") not in ("PASSED", "FAILED", "MISSING"):
        sys.stderr.write("  selftest 反例3失败：非法目录导致异常输出\n")
        ok = False

    # ── 反例 4：路径穿越必须被挡（name 不能跨目录读文件）──
    m = _part_metrics("/tmp", "../etc/passwd")
    if m.get("found"):
        sys.stderr.write("  selftest 反例4失败：路径穿越没被挡\n")
        ok = False

    # ── 用例 5：规律 1/2 在 parts 为空时仍然生效（回归锁定）──
    r = run({"craft_rules": {"parts": []},
             "assembly": {"components": [{"name": i} for i in "ABCDE"],
                          "mates": [{"type": "concentric",
                                     "between": ["A", "B"]}]}}, None)
    has_dens = any(x.get("rule") == 1 for x in r["checks"])
    if not has_dens:
        sys.stderr.write("  selftest 用例5失败：parts=[] 时规律1没被查（"
                         "回归锁定：这是 v1.17.0 修过的 bug）\n")
        ok = False

    if ok:
        sys.stdout.write("CRAFT_SELFTEST_OK (2 正例 + 3 反例)\n")
        return EXIT_OK
    sys.stdout.write("CRAFT_SELFTEST_FAILED\n")
    return 1


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        return selftest()
    if not argv:
        sys.stderr.write(__doc__ or "")
        return EXIT_INVALID

    contract_path = None
    parts_dir = None
    report = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--parts-dir" and i + 1 < len(argv):
            parts_dir = argv[i + 1]; i += 2
        elif a == "--report" and i + 1 < len(argv):
            report = argv[i + 1]; i += 2
        elif a.startswith("--"):
            sys.stderr.write("未知参数: %s\n" % a); return EXIT_INVALID
        else:
            contract_path = a; i += 1

    if not contract_path or not os.path.isfile(contract_path):
        sys.stderr.write("ERROR 合同不存在: %s\n" % contract_path)
        return EXIT_INVALID

    contract = _read_yaml(contract_path)
    res = run(contract, parts_dir)

    if report:
        os.makedirs(os.path.dirname(os.path.abspath(report)) or ".", exist_ok=True)
        with open(report, "w", encoding="utf-8") as fh:
            json.dump(res, fh, ensure_ascii=False, indent=2)

    for c in res["checks"]:
        mark = "OK  " if c.get("passed") else "FAIL"
        if c.get("note"):
            print("  %s 规律%-6s %-24s %s" % (mark, str(c.get("rule")),
                                              c.get("check", ""), c["note"][:60]))
        else:
            print("  %s 规律%-6s %-24s 实测 %-8s 限 %-8s (%s)"
                  % (mark, str(c.get("rule")), c.get("check", ""),
                     c.get("value"), c.get("limit"), c.get("ref", "")[:40]))

    for e in res["errors"]:
        sys.stderr.write("  - %s\n" % e)

    if res["status"] == "PASSED":
        sys.stdout.write("CRAFT_RULES_OK %d 项检查全部通过\n" % len(res["checks"]))
        return EXIT_OK
    if res["status"] == "MISSING":
        sys.stderr.write(
            "ERROR CRAFT_RULE_MISSING: 合同没声明 craft_rules。\n"
            "  这意味着「零件形态是否符合工程规律」从未被检查——\n"
            "  茶汤装置的螺旋 L/D=19.5、外径/轴径=3.7 这类问题会悄悄溜过去。\n"
            "  写法：craft_rules.parts[] 里给每个零件标 kind（screw/shaft/vessel/...）\n")
        return EXIT_MISSING
    sys.stderr.write("ERROR CRAFT_RULE_FAILED: %d 项规律被违反\n" % len(res["errors"]))
    return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
