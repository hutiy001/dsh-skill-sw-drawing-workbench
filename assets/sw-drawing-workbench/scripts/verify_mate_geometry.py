#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
verify_mate_geometry.py — 配合后构型校验（v1.5.0 加固版）

为什么需要：配合"建立成功"不等于"装配正确"。
  · `AddMate5` 返回非 Nothing 只说明配合特征被创建；
  · 特征树里配合条数对得上，也只说明数量对；
  · 一整排 concentric 完全可以在"杆件两端互换 / 整体翻面"的构型下全部满足，
    此时销与孔依旧共轴、干涉甚至为 0，但机构是错的。
本脚本回答的是唯一有意义的问题：**每个杆件端头的孔，是否真的落在设计坐标上。**

判据来源：合同 `assembly.mates[*].entities[*].entity` 里的 `CYL:<r>@x,y,z` 寻址点。
这些点就是设计闭链位姿下的孔心，天然是"期望值"，不需要另写一份基准。

三重校验（少一重都可能放过错件）：
  1. XY  —— 孔心是否落在设计位置（装配构型对不对）
  2. Z   —— 孔是否落在设计轴向位置（有没有装错层/错面）
  3. 直径 —— 是否真的匹配合同写的 CYL 半径（同一位置常同时存在主孔与  # threshold-audit: ok
             倒角/沉孔环，只按 XY 找会把倒角环当成孔，
             等于放过"孔被削掉"的零件）

三条都讲**通则**。历史版本这里写的是"三层杆件有没有叠错层"  # threshold-audit: ok
把某一个用例的主孔与倒角环尺寸写进说明——那是那个用例的，  # threshold-audit: ok
拿去验 φ26/φ38 的轴承内圈时，这段说明本身就是错的  # threshold-audit: ok
（详见 references/changelog.md v1.6.6）。

坐标与 COM 纪律见 `scripts/sw_com.py`（列主序 / 单位米 / callable 陷阱）。

用法:
    python scripts/verify_mate_geometry.py <assembly.SLDASM> <cad_job.yaml>
                                          [--tol 1.0] [--z-tol 1.5] [--dia-tol 0.3]
                                          [--report out.json]

退出码（70-79 号段，见 README「号段纪律」）:
    0  MATE_GEOMETRY_OK
    70 MATE_GEOMETRY_MISMATCH   (有杆件孔位偏离设计坐标)
    71 NO_CYL_TARGETS           (合同里没有 CYL: 寻址点，无从校验；
                                 仍落盘报告 status=NO_CYL_TARGETS，
                                 验收报告记入 known_issues 而非判失败)
    72 SW_COM_OPEN_FAILED       (装配体打不开 / 无 pywin32)
    73 COMPONENT_NOT_FOUND      (合同点名的组件在装配体里不存在)
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import logio  # noqa: E402  CLI 统一取参（用法错误 → 58）

EXIT_OK = 0
EXIT_MISMATCH = 70
EXIT_NO_TARGETS = 71
EXIT_OPEN_FAILED = 72
EXIT_COMP_NOT_FOUND = 73

CYL_RE = re.compile(
    r"^CYL:\s*([\d.]+)\s*@\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*$", re.I)


# --------------------------------------------------------------------------
# 合同：抽出 (组件 → [(x, y, z, 期望直径)])
# --------------------------------------------------------------------------
def load_contract_targets(contract_path):
    """从 mates 的 CYL 寻址点提取期望孔位。

    同一 (x,y,z) 可能被多条配合引用（例如销轴穿杆），这里按组件去重。
    """
    try:
        import yaml
    except ImportError:
        print("需要 pyyaml", file=sys.stderr)
        return {}

    with open(contract_path, encoding="utf-8") as fh:
        contract = yaml.safe_load(fh) or {}

    targets = {}
    for mate in (contract.get("assembly", {}) or {}).get("mates") or []:
        for ent in mate.get("entities") or []:
            m = CYL_RE.match(str(ent.get("entity") or "").strip())
            if not m:
                continue
            comp = str(ent.get("component") or "")
            r = float(m.group(1))
            x, y, z = float(m.group(2)), float(m.group(3)), float(m.group(4))
            targets.setdefault(comp, set()).add(
                (round(x, 3), round(y, 3), round(z, 3), round(2 * r, 3)))
    return {k: sorted(v) for k, v in targets.items()}


def component_aliases(contract_path):
    """合同组件名 -> 文件名主干 的别名表（SW 按文件名给组件命名）。

    为什么需要：合同里写"轴承内圈"、文件却叫"内圈.SLDPRT"时，装配体里的
    实例名是"内圈-1"，holes_mm 的键是归一后的"内圈"。本脚本原先只按合同名
    精确查 measured，名字对不上就判 COMPONENT_NOT_FOUND(73) —— 装配完全
    正确，门禁冤枉它。结构取证闸（verify_structure）早有 match 桥接，这道
    闸原先没有（v1.6.11 补上，与 validate_assembly_tree 的同源修复）。
    """
    try:
        import yaml
    except ImportError:
        return {}
    try:
        with open(contract_path, encoding="utf-8") as fh:
            contract = yaml.safe_load(fh) or {}
    except Exception:
        return {}
    alias = {}
    for c in (contract.get("assembly", {}) or {}).get("components") or []:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "")
        src = str(c.get("source") or "")
        stem = os.path.splitext(os.path.basename(src))[0] if src else ""
        if name and stem and stem != name:
            alias[name] = stem
    return alias


# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("assembly")
    ap.add_argument("contract")
    ap.add_argument("--tol", type=float, default=1.0, help="孔心 XY 容差 mm，默认 1.0")
    ap.add_argument("--z-tol", type=float, default=1.5, help="孔心 Z 容差 mm，默认 1.5")
    # 帮助文本曾把某个用例的主孔直径与倒角环直径写进说明——那是那个用例的  # threshold-audit: ok
    # 具体尺寸泄漏进通用判据。φ26/φ38 的轴承内圈因此被判「未取到孔面」。  # threshold-audit: ok
    # 判据说明必须讲**通则**，不能拿某一个用例的尺寸当解释。
    ap.add_argument("--dia-tol", type=float, default=0.3,
                    help="孔径容差 mm，默认 0.3（用于剔除倒角/沉孔环）")
    ap.add_argument("--report", default="")
    args = logio.parse_cli(ap)
    if not args.report:
        # 不传也落盘：这份报告是 assemble_report 的配合构型证据。
        args.report = logio.review_report_path(args.contract,
                                              logio.EVIDENCE_MATE_GEOMETRY)

    targets = load_contract_targets(args.contract)
    if not targets:
        # ★ 71 也必须落盘报告（status=NO_CYL_TARGETS）。
        #   历史版本这里直接 return，验收报告随后以"缺少 mate_geometry.json"
        #   判整体 FAILED —— 而 SKILL.md 白纸黑字 71「不判失败、报告须注明」。
        #   技能自带的最小夹具（AXIS 配合、无 CYL:）每次都踩这条，等于留着
        #   一个天天喊狼的报告器（v1.6.11 修复）。
        print("NO_CYL_TARGETS: 合同里没有 CYL:<r>@x,y,z 寻址点，无从校验")
        if args.report:
            os.makedirs(os.path.dirname(os.path.abspath(args.report)) or ".",
                        exist_ok=True)
            with open(args.report, "w", encoding="utf-8") as fh:
                json.dump({"status": "NO_CYL_TARGETS",
                           "reason": "合同里没有 CYL:<r>@x,y,z 寻址点，无从校验",
                           "tolerances": {"xy_mm": args.tol, "z_mm": args.z_tol,
                                          "dia_mm": args.dia_tol},
                           "checked": 0, "problems": [], "details": []},
                          fh, ensure_ascii=False, indent=2)
            print("报告: %s" % args.report)
        return EXIT_NO_TARGETS

    try:
        import win32com.client as wc
        import sw_com
    except ImportError as exc:
        # B-SW7 根治：依赖缺失也落盘，而不是裸 return（下游会误读为「没跑」）
        logio.write_judge_absent(args.report, "MATE_GEOMETRY_TOOLING_MISSING",
                                 "MATE_GEOMETRY_TOOLING_MISSING",
                                 "需要 pywin32 / sw_com: %s" % exc, kind="tooling")
        print("需要 pywin32 / sw_com: %s" % exc, file=sys.stderr)
        return EXIT_OPEN_FAILED

    sw = wc.Dispatch("SldWorks.Application")
    asm_path = os.path.abspath(args.assembly).replace("\\", "/")
    try:
        sw.CloseAllDocuments(True)
    except Exception:
        pass
    model = sw_com.open_assembly(sw, asm_path)
    if model is None:
        # B-SW7 根治：SW 打不开也落盘，而不是裸 return
        logio.write_judge_absent(args.report, "MATE_GEOMETRY_OPEN_FAILED",
                                 "MATE_GEOMETRY_OPEN_FAILED",
                                 "打不开 %s" % args.assembly, kind="tooling")
        print("OPEN_FAILED: 打不开 %s" % args.assembly)
        return EXIT_OPEN_FAILED

    # 全量读一次真实圆柱面，后面按组件 + 合同期望直径取用。
    # hole_dia=None = 不预设孔径。早先这里用的是默认 8.5（四连杆销孔的遗留值），
    # 于是任何孔径不是 φ8.5 的装配体都"未取到孔面"→ MATE_GEOMETRY_MISMATCH，  # threshold-audit: ok
    # 而装配其实是对的。孔径判断交给下面的 dia_tol 比对。
    measured = sw_com.holes_mm(model, hole_dia=None, dia_tol=args.dia_tol,
                               integer_z_tol=None)
    try:
        sw.CloseDoc(os.path.basename(asm_path))
    except Exception:
        pass

    print("对照表（合同 CYL 寻址点 = 设计孔心）")
    print("=" * 78)
    checked = 0
    problems = []
    missing_comps = []
    details = []
    worst_xy = 0.0
    worst_z = 0.0

    # 合同组件名 -> 文件名主干：合同写"轴承内圈"而文件叫"内圈.SLDPRT"时，
    # measured 的键是"内圈"。没有这座桥，名字对不上就判 73 假失败。
    aliases = component_aliases(args.contract)

    for comp, pts in sorted(targets.items()):
        key = aliases.get(comp, comp)
        cand_all = measured.get(key)
        if cand_all is None:
            # 二重桥接：实例名带 -N 后缀（holes_mm 的键已归一，但历史日志/
            # 其他数据源里出现过带后缀的键，前缀匹配一并兜住）。
            for k, v in measured.items():
                if k.startswith(key + "-") or key.startswith(k + "-"):
                    cand_all = v
                    break
        if cand_all is None:
            missing_comps.append(comp)
            continue
        for (ex_, ey_, ez_, edia) in pts:
            checked += 1
            # 先按直径筛（排除倒角/沉孔环），再按 XY 就近
            cand = [h for h in cand_all if abs(h[3] - edia) <= args.dia_tol]
            if not cand:
                cand = cand_all            # 直径全不符时仍给出最近距离，便于诊断
            if not cand:
                details.append({"component": comp, "expected": [ex_, ey_, ez_],
                                "expected_dia": edia, "deviation_xy_mm": None,
                                "verdict": "未取到孔"})
                problems.append("%s 期望(%.3f,%.3f,%.3f) 未取到任何孔面"
                                % (comp, ex_, ey_, ez_))
                print("✗ %-8s 期望=(%9.3f,%9.3f,%7.3f) 未取到孔面" % (comp, ex_, ey_, ez_))
                continue
            best = min(cand, key=lambda h: math.hypot(h[0] - ex_, h[1] - ey_))
            dxy = math.hypot(best[0] - ex_, best[1] - ey_)
            dz = abs(best[2] - ez_)
            ddia = abs(best[3] - edia)
            worst_xy = max(worst_xy, dxy)
            worst_z = max(worst_z, dz)
            ok = (dxy <= args.tol and dz <= args.z_tol and ddia <= args.dia_tol)
            verdict = "OK" if ok else "偏离"
            details.append({"component": comp, "expected": [ex_, ey_, ez_],
                            "expected_dia": edia,
                            "measured": [round(v, 3) for v in best[:3]],
                            "measured_dia": round(best[3], 3),
                            "deviation_xy_mm": round(dxy, 4),
                            "deviation_z_mm": round(dz, 4),
                            "verdict": verdict})
            print("%s %-8s 期望=(%9.3f,%9.3f,%7.3f) d=%5.2f | XY偏差=%.4f Z偏差=%.4f 实测d=%.2f"
                  % ("  " if ok else "✗ ", comp, ex_, ey_, ez_, edia, dxy, dz, best[3]))
            if not ok:
                problems.append("%s 期望(%.3f,%.3f,%.3f,φ%.2f) 实测(%s,φ%.2f)"
                                % (comp, ex_, ey_, ez_, edia,
                                   "%.3f,%.3f,%.3f" % best[:3], best[3]))

    for comp in missing_comps:
        problems.append("组件 %r 在装配体里不存在（合同点名但装配体没有）" % comp)
        print("✗ %-8s 组件不存在" % comp)

    print("=" * 78)
    ok = not problems
    print("校验点=%d  失败=%d  最大XY偏差=%.4fmm  最大Z偏差=%.4fmm  -> %s"
          % (checked, len(problems), worst_xy, worst_z,
             "MATE_GEOMETRY_OK" if ok else "MATE_GEOMETRY_MISMATCH"))
    for p in problems:
        print("  ✗", p)

    if args.report:
        os.makedirs(os.path.dirname(os.path.abspath(args.report)) or ".", exist_ok=True)
        with open(args.report, "w", encoding="utf-8") as fh:
            json.dump({"status": "MATE_GEOMETRY_OK" if ok else "MATE_GEOMETRY_MISMATCH",
                       "tolerances": {"xy_mm": args.tol, "z_mm": args.z_tol,
                                      "dia_mm": args.dia_tol},
                       "checked": checked,
                       "worst_xy_mm": round(worst_xy, 4),
                       "worst_z_mm": round(worst_z, 4),
                       "problems": problems, "details": details},
                      fh, ensure_ascii=False, indent=2)
        print("报告: %s" % args.report)

    if missing_comps:
        return EXIT_COMP_NOT_FOUND
    return EXIT_OK if ok else EXIT_MISMATCH


if __name__ == "__main__":
    raise SystemExit(main())
