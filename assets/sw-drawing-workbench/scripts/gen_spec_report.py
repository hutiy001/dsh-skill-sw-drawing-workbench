#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gen_spec_report.py — 《规格落地对照表》生成器（W7 透明化交付 · 第一件）

回答用户那句："你检索的「标准尺寸」到底有没有真正落地到几何？"
做法：对每个带 spec_source 的组件，量取它**实测几何**的包围盒，与合同里
写的检索尺寸逐轴（排序后，与姿态无关）比对，给出 检索值 | 合同值 | 实测值 | 判定。

- 联网/标准类（web_search/standard/datasheet/vendor/partlib_measured）：硬性比对，
  偏差超容差标红。
- derived（由其它尺寸推导）：软性，只报名义值，不强制对标（避免派生尺寸假报警）。
- user/design_brief：本不该过 W1 闸，若出现直接标记「无规格来源」。

同时把整机实测外包盒摆在表头——用户最关心的"箱子到底多大"一眼可见。

用法:
    python scripts/gen_spec_report.py <cad_job.yaml> --step <整机STEP>
           --parts-dir <零件STEP目录> [--report <out.json>] [--md <out.md>]

退出码:
    0  生成成功（判定结果在报告里，不在退出码——本脚本只负责"呈现真相"）
    20 输入缺失（合同/STEP 读不动）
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
EXIT_INPUT = 20

# 硬性比对的来源类型；其余（derived）走软性名义值。
HARD_KINDS = {"web_search", "standard", "datasheet", "vendor", "partlib_measured"}


def _load_yaml(path):
    try:
        import yaml
    except ImportError:
        sys.stderr.write("ERROR 缺少 pyyaml\n")
        return None
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _resolve_part_path(name, source, parts_dir):
    cands = []
    if name:
        cands.append(os.path.join(parts_dir, name + ".STEP"))
        cands.append(os.path.join(parts_dir, name + ".step"))
    if source:
        base = os.path.splitext(os.path.basename(str(source)))[0]
        cands.append(os.path.join(parts_dir, base + ".STEP"))
        cands.append(os.path.join(parts_dir, base + ".step"))
    for c in cands:
        if os.path.isfile(c):
            return c
    return None


def build_rows(contract, step_path, parts_dir):
    asm = (contract.get("assembly") or {})
    comps = []
    base = asm.get("base_component")
    if base:
        nm = os.path.splitext(os.path.basename(str(base)))[0]
        base_spec = asm.get("base_spec_source") or {
            "kind": "derived", "ref": "基准底板，由整机 215×460 派生",
            "from": "job.parameters.case_width/case_depth",
            "dims": "210.2×460×0.8"}
        comps.append({"name": nm, "source": base, "spec_source": base_spec})
    for c in asm.get("components") or []:
        if isinstance(c, dict) and c.get("name"):
            comps.append(c)

    overall = G.assembly_bbox(step_path) if step_path and os.path.isfile(step_path) else (None, 0)
    rows = []
    for c in comps:
        name = str(c.get("name") or "")
        spec = c.get("spec_source") or {}
        kind = str(spec.get("kind") or "unspecified")
        dims_str = spec.get("dims") or spec.get("dims_mm") or ""
        contracted = G.parse_dims(dims_str)
        ppath = _resolve_part_path(name, c.get("source"), parts_dir)
        measured = None
        n_solids = 0
        if ppath:
            (mb, n_solids) = G.part_bbox(ppath)
            measured = list(mb) if mb else None
        # 判定
        verdict = "未量取" if measured is None else "派生名义值"
        if measured is not None:
            if kind in HARD_KINDS:
                ok = G.dims_match(contracted, measured)
                if ok is True:
                    verdict = "✅ 落地"
                elif ok is False:
                    verdict = "❌ 偏差超差"
                else:
                    verdict = "⚠️ 无可比尺寸"
            elif kind == "derived":
                verdict = "派生名义值"
            else:
                verdict = "⚠️ 无规格来源(%s)" % kind
        rows.append({
            "name": name,
            "kind": kind,
            "ref": spec.get("ref", ""),
            "dims_str": str(dims_str),
            "contracted": contracted,
            "measured": measured,
            "n_solids": n_solids,
            "verdict": verdict,
        })
    return overall, rows


def _fmt(v):
    if v is None:
        return "—"
    return "×".join(str(x) for x in v)


def render_md(overall, rows, contract_name):
    lines = []
    lines.append("# 规格落地对照表 · %s\n" % (contract_name or "未命名"))
    if overall and overall[0]:
        lines.append("> **整机实测外包盒 = %s mm**（宽×深×高，排序无关）。" % _fmt(overall[0]))
        lines.append("> 联网取值区间（中塔）：宽 210–232 / 深 413–527 / 高 380–506 —— "
                     "实测落在区内即正确量级。\n")
    else:
        lines.append("> ⚠️ 整机 STEP 未提供或未量取，无法给出整机尺寸。\n")
    lines.append("| 组件 | 来源类型 | 检索尺寸(名义) | 实测几何包围盒 | 实体数 | 判定 |")
    lines.append("|---|---|---|---|---|---|")
    for r in rows:
        lines.append("| %s | %s | %s | %s | %d | %s |" % (
            r["name"], r["kind"], r["dims_str"] or "—",
            _fmt(r["measured"]), r["n_solids"], r["verdict"]))
    n_hard = sum(1 for r in rows if r["kind"] in HARD_KINDS and r["measured"])
    n_bad = sum(1 for r in rows if "偏差超差" in r["verdict"])
    lines.append("")
    lines.append("**小结**：硬性对标件 %d 个，落地不符 %d 个。" % (n_hard, n_bad))
    if n_bad == 0:
        lines.append("所有检索到的标准尺寸均已落地到几何（偏差在容差内）。")
    else:
        lines.append("⚠️ 存在偏差超差件，请上表定位后回建模修正。")
    return "\n".join(lines)


def main(argv):
    if not argv:
        sys.stderr.write("用法: gen_spec_report.py <cad_job.yaml> --step <整机STEP> "
                         "--parts-dir <零件目录> [--md <out.md>] [--report <out.json>]\n")
        return EXIT_INPUT
    contract_path = argv[0]
    step_path = None
    parts_dir = None
    md_out = None
    json_out = None
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == "--step" and i + 1 < len(argv):
            step_path = argv[i + 1]; i += 2
        elif a == "--parts-dir" and i + 1 < len(argv):
            parts_dir = argv[i + 1]; i += 2
        elif a == "--md" and i + 1 < len(argv):
            md_out = argv[i + 1]; i += 2
        elif a == "--report" and i + 1 < len(argv):
            json_out = argv[i + 1]; i += 2
        else:
            sys.stderr.write("未知参数: %s\n" % a); return EXIT_INPUT

    if not contract_path or not os.path.isfile(contract_path):
        sys.stderr.write("ERROR 合同不存在: %s\n" % contract_path); return EXIT_INPUT
    contract = _load_yaml(contract_path)
    if contract is None:
        return EXIT_INPUT
    if not parts_dir or not os.path.isdir(parts_dir):
        # 退而求其次：合同目录下的 零件/ 或 parts/
        for cand in ("零件", "parts"):
            d = os.path.join(os.path.dirname(os.path.abspath(contract_path)), cand)
            if os.path.isdir(d):
                parts_dir = d; break
    if not parts_dir or not os.path.isdir(parts_dir):
        sys.stderr.write("ERROR 零件目录找不到: %s\n" % parts_dir); return EXIT_INPUT

    overall, rows = build_rows(contract, step_path, parts_dir)
    name = ((contract.get("job") or {}).get("name") or
            os.path.splitext(os.path.basename(contract_path))[0])
    md = render_md(overall, rows, name)

    if md_out:
        os.makedirs(os.path.dirname(os.path.abspath(md_out)) or ".", exist_ok=True)
        with open(md_out, "w", encoding="utf-8") as fh:
            fh.write(md)
    if json_out:
        os.makedirs(os.path.dirname(os.path.abspath(json_out)) or ".", exist_ok=True)
        with open(json_out, "w", encoding="utf-8") as fh:
            json.dump({"overall_bbox_mm": (list(overall[0]) if overall and overall[0] else None),
                       "n_solids": overall[1] if overall else 0,
                       "rows": rows}, fh, ensure_ascii=False, indent=2)

    sys.stdout.write(md + "\n")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
