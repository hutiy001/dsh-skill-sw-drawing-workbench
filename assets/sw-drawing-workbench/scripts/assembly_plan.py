#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
assembly_plan.py — W2.5 装配规划工位（v1.18.0，2026-11-04）

## 这是教材方法论的流程枢纽

清华社《SolidWorks 2021》第5章的两条核心要求：

  5.1.3 布局草图：设计**最初阶段**在顶层建骨架，传递设计意图给子装配
  5.2   自底向上：零件先设计好，按「**预设的装配关系**」组装，子装配→总装

本工作台原来的流程是：W2 合同写死 `assembly.mates`（装配时凑出来的），
W3 取形、W4 照着 mates 建。接口关系从来不是"预设的"，全是事后补的——
这就是茶汤装置 19 件只有 concentric、423mm 断口的根因。

## 本工位做什么

把 W1 取证得到的「接口」升格为一等公民，W2 落成四段声明：

    assembly.layout          布局骨架（轴线 + 定位端面）
    assembly.subassemblies   子装配划分
    assembly.interface_plan  每对接口的配合计划（教材：2 条/对）
    assembly.dof_plan        每件的自由度规划（教材：6/5/4）

然后由本脚本**编译**：

    compile  → interface_plan 编译成 assembly.mates（W4 不再临时决定配合）
    audit    → 逐件算「还剩几个自由度」，与 dof_plan 比对（教材 5.1.2）
    report   → 输出自由度对照表（W7 交付物）

## 用法

    python scripts/assembly_plan.py compile <cad_job.yaml> [--out <recipe.json>]
    python scripts/assembly_plan.py audit   <cad_job.yaml> [--report <json>]
    python scripts/assembly_plan.py --selftest

退出码:
    0    OK
    170  PLAN_COMPILE_FAILED（接口计划不合法/配合落不了地）
    171  PLAN_DOF_MISMATCH（自由度审计不通过）
    172  PLAN_MISSING（没声明 interface_plan —— 新方法下必须声明）
"""

from __future__ import annotations

import copy
import json
import os
import sys

EXIT_OK = 0
EXIT_COMPILE = 170
EXIT_DOF = 171
EXIT_MISSING = 172

# 教材 5.1.2：每个零件 6 个自由度（Tx/Ty/Tz/Rx/Ry/Rz）。
# 用**集合语义**而非简单相加：配合消除的是「哪几类」自由度，重复的不重复计。
#   concentric  消 2 平移 + 2 旋转（定轴），留 轴向平移 + 绕轴转
#   coincident  消 1 平移（沿法向）+ 1 旋转 → 与 concentric 叠加消轴向平移
#   distance    消 1 平移（沿指定方向）
#   parallel    消 2 旋转
#   tangent     消 1 平移
# 关键：转动件「绕轴转」是刻意保留的，coincident 不该把它消掉。
# 所以按「配合类型 → 被消除的自由度标签」建模，最后数集合大小。
DOF_LABELS = ("Tx", "Ty", "Tz", "Rx", "Ry", "Rz")
MATE_DOF = {
    "concentric":    {"Ty", "Tz", "Ry", "Rz"},   # 轴沿 X，消径向平移+径向旋转
    "coincident":    {"Tx"},                      # 端面贴合，消轴向平移
    "distance":      {"Tx"},                      # 定距，消轴向平移
    "parallel":      {"Ry", "Rz"},                # 消两径向旋转
    "perpendicular": {"Rx"},                      # 消绕轴转（定向）
    "tangent":       {"Ty"},
}
# 教材：固定消6 / 转动消5 / 滑动消4
TARGET_REMOVED = {"fixed": 6, "revolute": 5, "sliding": 4}
# 各运动类别**必须保留**的自由度（教材）
MUST_KEEP = {
    "fixed": set(),
    "revolute": {"Rx"},                           # 绕轴转
    "sliding": {"Tx", "Rx"},                      # 沿轴滑 + 绕轴转
}


def _load(path: str) -> dict:
    import yaml
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _base(name: str) -> str:
    s = str(name or "").strip()
    for sep in ("_", "#", " "):
        if sep in s:
            head, tail = s.rsplit(sep, 1)
            if head and tail.isdigit():
                return head
    return s


def compile_mates(contract: dict) -> dict:
    """把 interface_plan 编译成可直接给 W4 的 mates 列表。

    教材节奏：每对接口 2 条配合（同轴心 + 重合/距离）。
    编译不做几何求解，只把「预设关系」翻译成 build_assembly.py 认识的格式。
    """
    asm = contract.get("assembly") or {}
    plan = asm.get("interface_plan")
    if not isinstance(plan, list) or not plan:
        return {"ok": False, "error": "interface_plan 未声明（W2 必须先规划接口）",
                "exit": EXIT_MISSING}

    out = []
    errors = []
    for it in plan:
        mid = it.get("id") or "?"
        between = [_base(x) for x in (it.get("between") or [])]
        mates = it.get("mates") or []
        if len(between) != 2:
            errors.append("接口 %s 的 between 必须恰好 2 个组件" % mid)
            continue
        if len(mates) < 2:
            errors.append("接口 %s 只有 %d 条配合（教材：2 条/对）" % (mid, len(mates)))
            continue
        for m in mates:
            t = str(m.get("type") or "")
            row = {"type": t, "between": list(between),
                   "from_interface": mid}
            if m.get("ref"):
                row["layout_ref"] = m["ref"]
            if m.get("value") is not None:
                row["value"] = m["value"]
            if m.get("note"):
                row["note"] = m["note"]
            out.append(row)

    if errors:
        return {"ok": False, "error": "; ".join(errors), "exit": EXIT_COMPILE}
    return {"ok": True, "mates": out, "interfaces": len(plan),
            "mate_count": len(out)}


def audit_dof(contract: dict) -> dict:
    """逐件算剩余自由度，与 dof_plan 比对（教材 5.1.2）。

    注意：这是**计划层**审计（合同里声明的配合），不是 SW 求解器的
    实测自由度。实测在 W5 由 verify_mate_geometry / check_dof 负责。
    两级分开是刻意的：计划层能在 W2 就拦住「没预留台阶面」这类上游错误。
    """
    asm = contract.get("assembly") or {}
    plan = asm.get("dof_plan") or []
    ip = asm.get("interface_plan") or []
    comps = [c.get("name") for c in (asm.get("components") or [])
             if isinstance(c, dict) and c.get("name")]
    base = asm.get("base_component")

    # 统计每个组件从 interface_plan 里被消除了哪些自由度（集合语义）
    eliminated = {_base(c): set() for c in comps}
    if base:
        eliminated[_base(base)] = set()
    for it in ip:
        mates = it.get("mates") or []
        for nm in (it.get("between") or []):
            k = _base(nm)
            if k in eliminated:
                for m in mates:
                    eliminated[k] |= MATE_DOF.get(str(m.get("type")), set())

    rows = []
    bad = []
    declared = {_base(x.get("component")): x for x in plan
                if isinstance(x, dict) and x.get("component")}
    for c in comps:
        k = _base(c)
        if k == _base(base):
            continue                    # 基座是 Fixed，不参与
        row = declared.get(k, {})
        mc = row.get("motion_class", "fixed")
        # ★ 审计的「应消除」必须**独立于合同声明**：
        #   直接按教材 5.1.2 的 motion_class → 6/5/4 常量查表。
        #   第一版用了 dof_plan.target_removed 当基准，结果合同把
        #   target_removed 改成 6 就把审计骗过去了（2026-11-04 自检抓出）。
        #   闸门不能拿被审计对象自己填的数当判据——这是循环论证。
        want = TARGET_REMOVED.get(mc, 6)
        declared_removed = row.get("target_removed")
        if declared_removed is not None and int(declared_removed) != want:
            bad.append("%s 的 dof_plan.target_removed=%s 与 motion_class=%s "
                       "应有的 %d 不符（教材：固定6/转动5/滑动4）"
                       % (c, declared_removed, mc, want))
        gone = eliminated.get(k, set())
        # 不得消掉「该保留」的自由度（过约束，轴转不动/滑块滑不动）
        stolen = gone & MUST_KEEP.get(mc, set())
        got = len(gone)
        ok = got >= want and not stolen
        rows.append({"component": c, "motion_class": mc,
                     "target_removed": want, "planned_removed": got,
                     "remaining_dof": max(0, 6 - got),
                     "kept": sorted(DOF_LABELS[i] for i, d in enumerate(DOF_LABELS)
                                    if d in (set(DOF_LABELS) - gone)),
                     "passed": ok})
        if not ok:
            if stolen:
                bad.append("%s 声明 %s，但配合把该保留的自由度 %s 也消了"
                           "（过约束：教材要求转动件保留绕轴转、滑动件保留沿轴滑）"
                           % (c, mc, sorted(stolen)))
            else:
                bad.append("%s 声明 %s 应消 %d，计划只消 %d（剩 %d 个自由度）"
                           % (c, mc, want, got, max(0, 6 - got)))

    return {"ok": not bad, "rows": rows, "errors": bad,
            "exit": EXIT_DOF if bad else EXIT_OK}


def selftest() -> int:
    """正反用例：证明「预设接口」与「自由度审计」都真的有效。"""
    ok = True

    # 正例：一个转动轴接口（2 条配合），自由度计划消 5
    c = {
        "assembly": {
            "base_component": "基座",
            "components": [{"name": "轴"}, {"name": "轴承座"}],
            "interface_plan": [{
                "id": "IF1", "between": ["轴", "轴承座"], "has_hole": True,
                "mates": [{"type": "concentric"}, {"type": "coincident"}],
                "motion_after": "revolute"},
                # 轴承座是固定件：除了与轴的接口，还要与基座用 perpendicular
                # 消掉最后 1 个绕轴转自由度，达到 6/6（教材 5.1.2 完全约束）
                {"id": "IF2", "between": ["轴承座", "基座"],
                 "mates": [{"type": "perpendicular"}, {"type": "coincident"}]}],
            "dof_plan": [
                {"component": "轴", "motion_class": "revolute",
                 "target_removed": 5},
                {"component": "轴承座", "motion_class": "fixed",
                 "target_removed": 6}],
        }}
    r = compile_mates(c)
    if not r.get("ok") or r["mate_count"] != 4:
        sys.stderr.write("  selftest 正例1失败：接口编译没产出 4 条配合\n")
        ok = False
    d = audit_dof(c)
    if not d["ok"]:
        sys.stderr.write("  selftest 正例2失败：合法自由度计划被误判 %s\n"
                         % d["errors"])
        ok = False

    # 反例 1：每对接口只有 1 条 concentric（茶汤装置 19:1 的形状）
    c1 = copy.deepcopy(c)
    c1["assembly"]["interface_plan"][0]["mates"] = [{"type": "concentric"}]
    if compile_mates(c1).get("ok"):
        sys.stderr.write("  selftest 反例1失败：单条配合接口编译通过了\n")
        ok = False
    # 且自由度审计必须报警：只消 4，转动件要消 5
    d1 = audit_dof(c1)
    if d1["ok"]:
        sys.stderr.write("  selftest 反例2失败：欠约束没被自由度审计检出\n")
        ok = False

    # 反例 2：未声明 interface_plan → MISSING（不能静默通过）
    c2 = {"assembly": {"base_component": "基座",
                       "components": [{"name": "A"}]}}
    r2 = compile_mates(c2)
    if r2.get("exit") != EXIT_MISSING:
        sys.stderr.write("  selftest 反例3失败：未声明接口计划却放行\n")
        ok = False

    # 反例 3：dof_plan 写 target_removed=6 但接口只消 4 → 审计必须失败
    c3 = copy.deepcopy(c)
    c3["assembly"]["dof_plan"][0]["target_removed"] = 6
    if audit_dof(c3)["ok"]:
        sys.stderr.write("  selftest 反例4失败：固定件欠约束没被检出\n")
        ok = False

    # 反例 4：接口里的组件名不存在 → 编译仍产出，但覆盖率由闸128管
    # 这里只验证编译不崩
    if not compile_mates(c).get("ok"):
        sys.stderr.write("  selftest 回归失败：合法合同编译不过\n")
        ok = False

    if ok:
        sys.stdout.write("ASSEMBLY_PLAN_SELFTEST_OK (2 正例 + 4 反例)\n")
        return EXIT_OK
    sys.stdout.write("ASSEMBLY_PLAN_SELFTEST_FAILED\n")
    return 1


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        return selftest()
    if len(argv) < 2:
        sys.stderr.write(__doc__ or "")
        return 2

    cmd, path = argv[0], argv[1]
    if not os.path.isfile(path):
        sys.stderr.write("ERROR 合同不存在: %s\n" % path)
        return 2
    contract = _load(path)

    out_path = None
    for i, a in enumerate(argv):
        if a in ("--out", "--report") and i + 1 < len(argv):
            out_path = argv[i + 1]

    if cmd == "compile":
        r = compile_mates(contract)
        if out_path:
            with open(out_path, "w", encoding="utf-8") as fh:
                json.dump(r, fh, ensure_ascii=False, indent=2)
        if not r.get("ok"):
            sys.stderr.write("ERROR PLAN_COMPILE_FAILED: %s\n" % r.get("error"))
            return r.get("exit", EXIT_COMPILE)
        sys.stdout.write("PLAN_COMPILE_OK interfaces=%d mates=%d\n"
                         % (r["interfaces"], r["mate_count"]))
        return EXIT_OK

    if cmd == "audit":
        r = audit_dof(contract)
        if out_path:
            with open(out_path, "w", encoding="utf-8") as fh:
                json.dump(r, fh, ensure_ascii=False, indent=2)
        for row in r["rows"]:
            print("  %s %-20s %-9s 应消%d 实消%d 剩%d"
                  % ("OK " if row["passed"] else "BAD", row["component"],
                     row["motion_class"], row["target_removed"],
                     row["planned_removed"], row["remaining_dof"]))
        if not r["ok"]:
            for e in r["errors"]:
                sys.stderr.write("  - %s\n" % e)
            sys.stderr.write("ERROR PLAN_DOF_MISMATCH: %d 件欠约束\n"
                             % len(r["errors"]))
            return EXIT_DOF
        sys.stdout.write("PLAN_DOF_OK %d 件约束状态符合设计意图\n" % len(r["rows"]))
        return EXIT_OK

    if cmd == "report":
        r = audit_dof(contract)
        lines = ["# 自由度对照表", "",
                 "| 零件 | 运动类别 | 应消除 | 计划消除 | 剩余自由度 | 判定 |",
                 "|---|---|---|---|---|---|"]
        for row in r["rows"]:
            lines.append("| %s | %s | %d | %d | %d | %s |"
                         % (row["component"], row["motion_class"],
                            row["target_removed"], row["planned_removed"],
                            row["remaining_dof"],
                            "通过" if row["passed"] else "欠约束"))
        txt = "\n".join(lines) + "\n"
        if out_path:
            with open(out_path, "w", encoding="utf-8") as fh:
                fh.write(txt)
        sys.stdout.write(txt)
        return EXIT_OK if r["ok"] else EXIT_DOF

    sys.stderr.write("未知命令: %s（compile / audit / report）\n" % cmd)
    return 2


if __name__ == "__main__":
    sys.exit(main())
