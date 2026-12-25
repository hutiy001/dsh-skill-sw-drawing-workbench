#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""validate_solids.py — 实体有效性 + 水密闸（验证链硬化 · 替代不可靠的 wrapper is_valid）

2026-10-27 实测：build123d 顶层 is_valid() 在 wrapper 层对全实体误报 False；
逐实体水密检查若用中文名临时 STL，trimesh 会抛 "string is not a file" 崩溃。
本脚本两处都用权威路径：
  - 有效性：OCP BRepCheck_Analyzer 直查（不碰 wrapper）；
  - 水密：trimesh is_watertight，临时 STL 一律 ASCII 名（solids_watertight 内部保证）。

W5/W7 内可作为独立闸：每个零件的每个实体都必须 BREP 有效且水密。
空壳 / 破面 / 非流形 = 真缺陷，必须拦下。

用法:
    python scripts/validate_solids.py <cad_job.yaml> --parts-dir <零件目录>
           [--check-watertight] [--report <out.json>]

退出码:
    0  全部实体有效（且水密，若开启）
    36 存在 BREP 无效实体
    37 存在非水密实体
    38 零件目录缺失
"""
from __future__ import annotations

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import geom_measure as G  # noqa: E402

EXIT_OK = 0
EXIT_BREP_BAD = 36
EXIT_WT_BAD = 37
EXIT_INPUT = 38


def _load_yaml(path):
    try:
        import yaml
        with open(path, "r", encoding="utf-8") as fh:
            return yaml.safe_load(fh) or {}
    except Exception:
        return None


def main(argv):
    if not argv:
        sys.stderr.write("用法: validate_solids.py <cad_job.yaml> --parts-dir <零件目录> "
                         "[--check-watertight] [--report <out.json>]\n")
        return EXIT_INPUT
    contract_path = argv[0]
    parts_dir = None
    check_wt = False
    report = None
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == "--parts-dir" and i + 1 < len(argv):
            parts_dir = argv[i + 1]; i += 2
        elif a == "--check-watertight":
            check_wt = True; i += 1
        elif a == "--report" and i + 1 < len(argv):
            report = argv[i + 1]; i += 2
        else:
            sys.stderr.write("未知参数: %s\n" % a); return EXIT_INPUT

    if not parts_dir or not os.path.isdir(parts_dir):
        sys.stderr.write("ERROR 零件目录不存在: %s\n" % parts_dir); return EXIT_INPUT

    import glob
    parts = sorted(glob.glob(os.path.join(parts_dir, "*.STEP")))
    parts = [p for p in parts if not p.upper().endswith(".PREV")]
    if not parts:
        sys.stderr.write("ERROR 零件目录下没有 STEP: %s\n" % parts_dir); return EXIT_INPUT

    bad_brep = []
    bad_wt = []
    total_solids = 0
    detail = []
    for p in parts:
        name = os.path.splitext(os.path.basename(p))[0]
        (n, invalid) = G.solids_validity(p)
        total_solids += n
        for idx in invalid:
            bad_brep.append("%s#%d" % (name, idx))
        if check_wt:
            (n2, notwt, errs) = G.solids_watertight(p)
            for idx in notwt:
                bad_wt.append("%s#%d" % (name, idx))
        detail.append({"part": name, "n_solids": n,
                       "brep_invalid": [int(x) for x in invalid],
                       "watertight_bad": [int(x) for x in (notwt if check_wt else [])]})
        if invalid:
            sys.stderr.write("  BREP 无效: %s -> %s\n" % (name, invalid))
        if check_wt and notwt:
            sys.stderr.write("  非水密: %s -> %s\n" % (name, notwt))

    payload = {"status": "PASSED" if not bad_brep and not bad_wt else "FAILED",
               "total_solids": total_solids, "parts": len(parts),
               "brep_invalid": bad_brep, "watertight_bad": bad_wt, "detail": detail}
    if report:
        os.makedirs(os.path.dirname(os.path.abspath(report)) or ".", exist_ok=True)
        with open(report, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)

    sys.stdout.write("SOLIDS total=%d brep_bad=%d watertight_bad=%d\n"
                     % (total_solids, len(bad_brep), len(bad_wt)))
    if bad_brep:
        sys.stderr.write("ERROR BREP 无效实体 %d 个\n" % len(bad_brep)); return EXIT_BREP_BAD
    if bad_wt:
        sys.stderr.write("ERROR 非水密实体 %d 个\n" % len(bad_wt)); return EXIT_WT_BAD
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
