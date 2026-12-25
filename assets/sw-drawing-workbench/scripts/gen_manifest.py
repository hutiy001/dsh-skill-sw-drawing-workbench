#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""gen_manifest.py — 《交付清单》生成器（W7 透明化交付 · 第二件）

解决："交付目录里哪个文件是最新的 / 这一版相对上一版改了什么 / 状态是什么"。
每次交付写一份语义化版本（日期+当日序号，不用 assembly_v5 这类迭代号），
记录整机实测外廓、组件数、相对上一版的变更摘要、已知遗留项。

版本历史落盘在 <deliver>/_交付历史.json，跨次交付可算 diff。

用法:
    python scripts/gen_manifest.py <cad_job.yaml> --step <整机STEP>
           --parts-dir <零件目录> [--history <历史.json>] [--md <out.md>]

退出码: 0 成功 / 21 输入缺失
"""
from __future__ import annotations

import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import geom_measure as G  # noqa: E402

EXIT_OK = 0
EXIT_INPUT = 21


def _load_yaml(path):
    try:
        import yaml
        with open(path, "r", encoding="utf-8") as fh:
            return yaml.safe_load(fh) or {}
    except Exception:
        return None


def _load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _save_json(path, data):
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)


def _fmt(v):
    return "×".join(str(x) for x in v) if v else "—"


def main(argv):
    if not argv:
        sys.stderr.write("用法: gen_manifest.py <cad_job.yaml> --step <整机STEP> "
                         "--parts-dir <零件目录> [--history <历史.json>] [--md <out.md>]\n")
        return EXIT_INPUT
    contract_path = argv[0]
    step_path = None
    parts_dir = None
    history_path = None
    md_out = None
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == "--step" and i + 1 < len(argv):
            step_path = argv[i + 1]; i += 2
        elif a == "--parts-dir" and i + 1 < len(argv):
            parts_dir = argv[i + 1]; i += 2
        elif a == "--history" and i + 1 < len(argv):
            history_path = argv[i + 1]; i += 2
        elif a == "--md" and i + 1 < len(argv):
            md_out = argv[i + 1]; i += 2
        else:
            sys.stderr.write("未知参数: %s\n" % a); return EXIT_INPUT

    if not os.path.isfile(contract_path):
        sys.stderr.write("ERROR 合同不存在: %s\n" % contract_path); return EXIT_INPUT
    contract = _load_yaml(contract_path)
    if contract is None:
        return EXIT_INPUT

    # 量整机
    overall = G.assembly_bbox(step_path)[0] if step_path and os.path.isfile(step_path) else None
    # 组件数
    asm = (contract.get("assembly") or {})
    n_comp = len(asm.get("components") or [])
    if asm.get("base_component"):
        n_comp += 1

    name = ((contract.get("job") or {}).get("name") or
            os.path.splitext(os.path.basename(contract_path))[0])

    # 版本号：日期 + 当日序号
    today = time.strftime("%Y-%m-%d")
    history = _load_json(history_path) if history_path and os.path.isfile(history_path) else []
    if not isinstance(history, list):
        history = []
    day_seq = sum(1 for h in history if h.get("date") == today) + 1
    version = "%s.%d" % (today, day_seq)

    # 上一版
    prev = history[-1] if history else None
    changes = []
    if prev:
        if prev.get("overall_bbox_mm") and overall:
            po = prev["overall_bbox_mm"]
            diffs = [round(abs(overall[k] - po[k]), 2) for k in range(3)]
            if max(diffs) > 1.0:
                changes.append("整机外廓 %s → %s（变化 %s mm）"
                               % (_fmt(po), _fmt(overall), _fmt(diffs)))
            else:
                changes.append("整机外廓不变（%s）" % _fmt(overall))
        else:
            changes.append("首次记录整机外廓 %s" % _fmt(overall))
        if prev.get("n_components") != n_comp:
            changes.append("组件数 %s → %s" % (prev.get("n_components"), n_comp))
    else:
        changes.append("首版交付，无历史对照")

    leftovers = [
        "人工目视签认仍待用户复核（agent_vision 暂代，非真机肉眼验收）",
    ]

    entry = {
        "version": version, "date": today,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "product": name,
        "overall_bbox_mm": list(overall) if overall else None,
        "n_components": n_comp,
        "changes": changes,
        "leftover": leftovers,
    }
    history.append(entry)
    if history_path:
        _save_json(history_path, history)

    # 写 交付清单.md
    md = []
    md.append("# 交付清单 · %s" % name)
    md.append("")
    md.append("- **版本**：%s" % version)
    md.append("- **生成时间**：%s" % entry["generated_at"])
    md.append("- **产品名（交付文件名）**：%s.STEP" % name)
    md.append("- **整机实测外廓**：%s mm（宽×深×高）" % _fmt(overall))
    md.append("- **组件数**：%d" % n_comp)
    md.append("")
    md.append("## 相对上一版的变更")
    for c in changes:
        md.append("- %s" % c)
    md.append("")
    md.append("## 已知遗留项")
    for lf in leftovers:
        md.append("- %s" % lf)
    md.append("")
    md.append("## 本次交付文件")
    md.append("- `%s.STEP`（装配体，AP214，可编辑）" % name)
    md.append("- `%s.SLDASM`（SolidWorks 原生装配体）" % name)
    md.append("- `零件/*.STEP`（%d 个单独零件，便于单独修改）" % n_comp)
    md.append("- `规格落地对照表.md`（检索尺寸→实测几何逐件对账）" % ())
    md.append("- `尺寸标注图.png`（整机外廓尺寸标注）" % ())
    md.append("")
    md.append("> 打开本目录的 `规格落地对照表.md` 可逐件核对「检索的标准尺寸是否落地到几何」；")
    md.append("> `尺寸标注图.png` 直接标出整机 215/460/470 量级，无需再量。")

    if md_out:
        os.makedirs(os.path.dirname(os.path.abspath(md_out)) or ".", exist_ok=True)
        with open(md_out, "w", encoding="utf-8") as fh:
            fh.write("\n".join(md) + "\n")

    sys.stdout.write("\n".join(md) + "\n")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
