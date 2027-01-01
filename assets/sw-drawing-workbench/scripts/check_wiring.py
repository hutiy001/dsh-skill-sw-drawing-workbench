#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
check_wiring.py — 合同字段接线扫描：schema 放行的字段，到底有没有人读

为什么需要这道闸
----------------
同一类故障在本技能里出现过两次，都是**哑字段**：

1. 合同组件的 `origin`：validate_contract 放行了，generate_recipe 却只从
   IR 的 anchor 取坐标（恒 0）—— 8 颗滚珠会**全部堆在原点**。
2. `dof_probe` 的 `tol_deg` / `require_transmit`：合同层放行后，
   dof_judge 一开始也没读到（靠 v1.6.6 手工补线才发现）。

病根形状固定：**声明层（schema）与消费层（脚本）是两处独立代码，
中间没有任何机制保证它们对得上。** 新增字段时很容易只改一处。
文档里写"记得接上"和轴承那条一样没用 —— 得有代码扫描。

本脚本做的事：
  A. 哑字段：SCHEMA 里声明了，但没有任何脚本真正读取  → 写进去不生效
  B. 野字段：脚本读了，但 SCHEMA 没声明              → schema 拒绝 / 静默丢弃

用法
----
    python scripts/check_wiring.py                # 报告（哑字段只警告）
    python scripts/check_wiring.py --strict       # 哑字段也算失败（CI 用）

退出码（12-15 号段）
    0  WIRING_OK
    12 WIRING_DUMB_FIELD     (--strict：存在哑字段)
    13 WIRING_WILD_FIELD     (脚本读了未声明的字段)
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
EXIT_DUMB = 12
EXIT_WILD = 13

# 这些脚本不消费"合同"语义：schema 自身、SW COM 封装、纯几何/原型工具。
SKIP = {
    "validate_contract.py",   # 它就是声明层，读 = 校验，不算接线
    "sw_com.py", "sw_native.py", "sw_math.py",
    "partforge.py", "partlib.py", "toolbox.py", "image2part.py", "webshape.py",
    "logio.py", "selftest.py", "check_wiring.py", "check_thresholds.py",
}

# 读取动作：obj.get("f") / obj["f"]
READ_RE_TMPL = r"(?:\.get\(\s*[\"']%s[\"']|\[\s*[\"']%s[\"']\s*\])"
# 源码里出现的任意 "f" 字面量（用于反查野字段）
LITERAL_RE = re.compile(r"\.get\(\s*[\"']([A-Za-z_][A-Za-z0-9_]*)[\"']"
                        r"|\[\s*[\"']([A-Za-z_][A-Za-z0-9_]*)[\"']\s*\]")


def collect_fields(node, out=None, path=""):
    """递归收集 SCHEMA 里所有字段名（含 list 元素内部）。"""
    if out is None:
        out = {}
    if not isinstance(node, dict):
        return out
    t = node.get("t")
    if t == "dict":
        for k, v in (node.get("children") or {}).items():
            out.setdefault(k, []).append(path or "contract")
            collect_fields(v, out, (path + "." + k) if path else k)
    elif t == "list":
        collect_fields(node.get("item"), out, path)
    return out


# 纯声明性字段：写进合同是给人看的（溯源/说明），不参与任何计算，
# 因此没有脚本读取属正常。**每条必须写明理由** —— 没有理由的例外会腐化成
# 「反正加一行就能让自测变绿」的逃生舱。
DECLARATIVE_ONLY = {
    "note": "合同正文里的说明文字，供人阅读",
    "frame": "anchor 的参考系标注，当前实现只用装配原点",
    "coordinate_system": "声明坐标系名，当前实现固定 assembly_origin",
    "ref": "evidence 来源引用，供人照着找回去；程序只统计条数",
    "retrieved": "evidence 取证日期，溯源用",
    "direction": "exploded_view 子字段，随该功能一并废弃（保留声明只为给出明确报错）",
    "distance": "同上",
    "motion_summary": "job 的整机运动能力汇总，供人阅读；程序化审计由 dof_plan/interface_plan 覆盖",
    "intentional_dofs": "教材 5.1.2 规划字段：声明有意保留的自由度；消去数由 dof_plan.target_removed 闸审计",
    "normal": "layout.faces[].normal 定位面法向，声明性：W3「从骨架长零件」时的人工参照",
}


def _semantic_part(text: str) -> str:
    """validate_contract.py 的语义检查段。

    SCHEMA 定义区是**声明**，读字段不算接线；但 evidence_checks /
    spec_source_checks / semantic_checks / assembly_lint / source_checks 里
    读字段是真的在做判定（比如读了 visual 才能拒绝它）。只截取这部分，
    否则「已废弃字段」会被误报成哑字段。

    起点取 **evidence_checks**（最早的语义判定函数），不是 semantic_checks：
    后者会让写在其之前的 `spec_source_checks` 整段落出截取范围，于是它
    读的 spec_source/url/query 全被误报成哑字段（v1.8.0 修）。
    """
    for anchor in ("def mate_coverage_checks", "def evidence_checks",
                   "def semantic_checks"):
        i = text.find(anchor)
        if i > 0:
            return text[i:]
    return ""


def read_sources():
    src = {}
    for fn in sorted(os.listdir(HERE)):
        if not fn.endswith(".py") or fn in SKIP:
            continue
        with open(os.path.join(HERE, fn), "r", encoding="utf-8") as fh:
            src[fn] = fh.read()
    # 声明层单独纳入：只读它的语义检查段
    with open(os.path.join(HERE, "validate_contract.py"), "r",
              encoding="utf-8") as fh:
        sem = _semantic_part(fh.read())
    if sem:
        src["validate_contract.py(语义检查)"] = sem
    return src


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--strict", action="store_true",
                    help="哑字段（声明但无人读）也判失败")
    ap.add_argument("--show-ok", action="store_true",
                    help="把已接线的字段也列出来")
    args = ap.parse_args()

    try:
        from validate_contract import SCHEMA
    except Exception as exc:  # pragma: no cover
        print("ERROR 无法导入 SCHEMA: %s" % exc, file=sys.stderr)
        return EXIT_DUMB

    fields = collect_fields(SCHEMA)
    sources = read_sources()

    dumb, wired, decl = [], [], []
    for name in sorted(fields):
        pat = re.compile(READ_RE_TMPL % (re.escape(name), re.escape(name)))
        hit = [fn for fn, text in sources.items() if pat.search(text)]
        if hit:
            wired.append((name, hit))
        elif name in DECLARATIVE_ONLY:
            decl.append(name)
        else:
            dumb.append((name, hit))

    # 野字段：脚本读了但 schema 未声明。只查明确消费合同的脚本，
    # 否则 recipe/IR 的字段会淹没结果。
    consumers = [fn for fn in sources
                 if fn in ("generate_recipe.py", "compile_ir.py",
                           "verify_mate_geometry.py", "check_dof.py",
                           "verify_structure.py", "assemble_report.py",
                           "validate_assembly_tree.py", "validate_mesh.py",
                           "validate_interference.py", "build_assembly.py",
                           "export_stl.py", "probe_interference.py")]
    wild = {}
    for fn in consumers:
        text = sources[fn]
        for m in LITERAL_RE.finditer(text):
            key = m.group(1) or m.group(2)
            if key and key not in fields:
                wild.setdefault(key, set()).add(fn)

    print("合同字段接线扫描")
    print("=" * 78)
    print("SCHEMA 声明字段 %d 个：已接线 %d，声明性 %d，哑字段 %d"
          % (len(fields), len(wired), len(decl), len(dumb)))
    if decl:
        print("-" * 78)
        print("声明性字段（无人读属正常）：")
        for name in decl:
            print("  · %-22s %s" % (name, DECLARATIVE_ONLY[name]))
    if args.show_ok:
        print("-" * 78)
        for name, hit in wired:
            print("  ✓ %-22s <- %s" % (name, ", ".join(sorted(hit)[:3])))
    if dumb:
        print("-" * 78)
        print("哑字段（schema 放行，但没有任何脚本读取 = 写了不生效）：")
        for name, _ in dumb:
            where = fields[name][0]
            print("  ✗ %-22s (声明于 %s)" % (name, where))
        print("\n  要么接上读取逻辑，要么从 SCHEMA 删掉 —— 留着只会让人以为它有用。")
    if wild:
        print("-" * 78)
        print("野字段（脚本读了，但 schema 未声明 = 会被 schema 拒或静默丢弃）：")
        for key in sorted(wild):
            print("  ? %-22s <- %s" % (key, ", ".join(sorted(wild[key]))))
        print("\n  若确实是合同字段，补进 SCHEMA；若是 recipe/IR 的字段，忽略即可。")

    print("=" * 78)
    # 野字段只提示、不判失败：脚本读的既有合同也有 recipe/IR/报告自己的字段，
    # 静态扫描区分不了读取对象。一个会大量误报的检查不是闸 —— 宁可不判，
    # 也不能让人养成"见到 ✗ 就忽略"的习惯。
    print("-> %s" % ("WIRING_OK" if not (args.strict and dumb)
                     else "WIRING_DUMB_FIELD"))
    return EXIT_DUMB if (args.strict and dumb) else EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
