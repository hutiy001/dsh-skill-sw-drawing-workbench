#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
validate_contract.py — cad_job.yaml 的严格 schema 校验 + 合同指纹

设计文档 §4.3：
  * 必填字段检查
  * 未知值表达检查（value: null 必须配 status: unknown，反之亦然）
  * 硬锁完整性（nominal / tolerance / unit）
  * 源文件与标准件库存在性
  * 不接受任何未定义的字段（防止 AI 自行发明配置项）

用法:
    python scripts/validate_contract.py <cad_job.yaml> [--fingerprint-out <path>]
                                        [--skip-source-check]

退出码:
    0  CONTRACT_VALID
    2  CONTRACT_SCHEMA_INVALID
    3  CONTRACT_UNKNOWN_VALUE_FORBIDDEN
    4  CONTRACT_SOURCE_MISSING
    5  CONTRACT_DEP_MISSING
    11/12/14/15  取证 / 规格来源 / 交付物 / 包络闸（见 main）
    121         CONTRACT_SHAPE_UNSOURCED（形状来源通道闸，v1.8.3）
"""

from __future__ import annotations

import hashlib
import json
import re
import os
import sys

from logio import EXIT_CLI_USAGE
EXIT_VALID = 0
EXIT_SCHEMA_INVALID = 2
EXIT_UNKNOWN_VALUE_FORBIDDEN = 3
EXIT_SOURCE_MISSING = 4
EXIT_DEP_MISSING = 5
EXIT_EVIDENCE_MISSING = 11
EXIT_DELIVERABLE_UNDECLARED = 14
EXIT_SPEC_UNSOURCED = 12
EXIT_SHAPE_UNSOURCED = 121    # 形状来源通道闸（v1.8.3 / B-SW20）。定码前先查
                              # 占用表：目视签认 110-114、干涉对照分类器 118-120、
                              # 目视判官 130-134 实占，121-129 在两者之间、经
                              # 全量 grep EXIT_* 核实空闲 → 本闸占 121，号段
                              # 121-129 归 CONTRACT_SHAPE_*（已写进 README）。
EXIT_ENVELOPE_UNDECLARED = 15
# 121-129 号段归 CONTRACT_SHAPE_*（v1.8.3 起；定码前先全量 grep EXIT_* 核实空闲）
EXIT_SHAPE_FALLBACK_UNPROVEN = 122   # 真实硬件弃真形状，却没有逐通道查无取证
EXIT_SHAPE_AUDIT_MISSING = 123       # 建模前的全量缺口盘点缺失 / 与零件表对不上
EXIT_MATE_COVERAGE = 125             # 有零件没进任何配合（悬空件）
EXIT_PATH_CONTINUITY = 126           # 物料路径上有断口（对接口相距过远）
EXIT_CHANGELOG_STALE = 127           # 合同版本超前于 changelog（修正没留痕）
# v1.18.0 教材方法论四闸（清华社《SolidWorks 2021》第5章）
EXIT_ASSEMBLY_METHOD = 160           # 装配方法未声明 / layout 无骨架
EXIT_INTERFACE_PLAN = 161            # 接口计划覆盖/配合数/有孔规则违规
EXIT_DOF_PLAN = 162                  # 自由度规划与运动类别不自洽
EXIT_SUBASSEMBLY = 163               # 大装配全平铺 / 子装配成员对不上


def mate_coverage_checks(contract: dict) -> list:
    """闸 125：配合覆盖率——不许有零件悬空（v1.13.0，2026-11-04）。

    病根（用户当场指出两次）：
      第一版 20 个组件只写 4 条配合，**13 个零件完全没进任何配合**，
      全靠 origin 硬摆位。用户原话：「你这配合关系根本不对，很多部件都是悬空的」。
      七道门禁全绿，但没有一道检查「零件有没有被约束住」。

    判据：
      · 每个 assembly.components[] 的**基名**必须出现在至少一条 mates[].between 里
      · base（基座）除外——它本来就是被固定的那个
      · flow_path（若声明）里的每一环必须两端都在零件表里
    """
    out = []
    asm = contract.get("assembly") or {}
    comps = [c for c in (asm.get("components") or []) if isinstance(c, dict)]
    mates = [m for m in (asm.get("mates") or []) if isinstance(m, dict)]
    if not comps or not mates:
        if comps and not mates:
            out.append("零件表有 %d 件，但 mates 为空——所有零件都是硬摆位的悬空件"
                       % len(comps))
        return out

    covered = set()
    for m in mates:
        for nm in (m.get("between") or []):
            covered.add(_base_name(nm))

    orphans = []
    for c in comps:
        nm = _base_name(c.get("name"))
        if not nm or nm in covered:
            continue
        orphans.append(nm)
    if orphans:
        out.append("以下零件没进任何配合（悬空，位置只靠 origin，重解会跑）：%s"
                   % "、".join(orphans[:12]))

    # ── 轴向约束检查（v1.14.0，2026-11-04 补）──
    # 病根：为了把干涉改到 0，我把 9 条 distance 配合全删了，
    #   结果 21 个零件里 **19 个只剩 concentric**——只能定径向，轴向完全自由。
    #   门禁自己的 WARN 早就写过：「沿销轴方向自由滑动，求解器每次重解都可能
    #   塌到另一个合法构型（真机实测：连固定机架都会位移 12.7mm）」。
    #   但 WARN 不阻止交付，所以它一路走到「干涉为 0、七门禁全绿」。
    #
    # 判据：每个非 base 零件，要么
    #   · 有一条轴向约束（distance / coincident / parallel / perpendicular）
    #   · 或显式声明 assembly.mates_allow_slide 并写 reason（铰接副等）
    axial_types = {"distance", "coincident", "parallel", "perpendicular"}
    has_axial = {}
    for m in mates:
        if str(m.get("type")) not in axial_types:
            continue
        for nm in (m.get("between") or []):
            k = _base_name(nm)
            if k:
                has_axial[k] = has_axial.get(k, 0) + 1

    allow_slide = (asm.get("mates_allow_slide") or [])
    allow_names = set()
    for x in allow_slide:
        if isinstance(x, dict):
            allow_names.add(_base_name(x.get("name")))
        else:
            allow_names.add(_base_name(x))

    slides = []
    for c in comps:
        nm = _base_name(c.get("name"))
        if not nm or nm in allow_names:
            continue
        if has_axial.get(nm, 0) == 0:
            slides.append(nm)
    if slides:
        out.append(
            "以下零件只有径向约束、**轴向自由滑动**（重解会跑位）：%s\n"
            "    修法二选一：① 补一条轴向配合（distance/coincident，把对接面坐标写准）；\n"
            "                ② 若确实是回转副/可伸缩件，在 assembly.mates_allow_slide "
            "里声明并写 reason。" % "、".join(slides[:12]))

    # ── 配合密度与类型配比（v1.15.0，2026-11-04 从真实图纸学来的）──
    # 数据来源：本机本地库 E:\专利\配件\SOLIDWORKS三维配件，30 个真实装配体实测。
    #
    #   配合/件 中位 2.13，范围 1.25~2.77
    #   Concentric 47.5% + Coincident 38.5% = 86%
    #   Concentric : Coincident = 196 : 159 = 1.23 : 1
    #
    # 而茶汤装置第一版是 0.20 条/件（13 件悬空），最终版 1.00 条/件（19 件轴向自由），
    # Concentric:Coincident = 19:1。
    #
    # 这两条把「专业做法」变成可执行的判据——密度低就是悬空，
    # 只有共轴没有端面贴合就是轴向自由。
    n_comp = len(comps)
    n_mate = len(mates)
    if n_comp >= 3 and n_mate:
        density = n_mate / float(n_comp)
        if density < 1.5:
            out.append(
                "配合密度 %.2f 条/件，低于工程下限 1.5（真实图纸中位 2.13）。\n"
                "    22 个真实装配体实测：1.25~2.77，中位 2.13。\n"
                "    密度低意味着大量零件靠 origin 硬摆——正是「很多部件悬空」的量化表现。\n"
                "    做法：每对同轴零件补一条 end-face Coincident（见 references/assembly_craft.md）"
                % density)

        n_con = sum(1 for m in mates if str(m.get("type")) == "concentric")
        n_coin = sum(1 for m in mates if str(m.get("type")) in
                     ("coincident", "distance"))
        if n_con >= 3 and n_coin * 2 < n_con:
            out.append(
                "配合类型失衡：concentric %d 条 vs 端面贴合(coincident/distance) %d 条，"
                "比例 %.1f:1\n"
                "    真实图纸实测 Concentric:Coincident = 1.23:1（196:159）。\n"
                "    concentric 只定径向、轴向自由——只有共轴没有端面贴合，"
                "装配体打开就会滑。\n"
                "    做法：每对同轴件补一条端面 Coincident。"
                % (n_con, n_coin, n_con / max(n_coin, 1)))
    return out


def path_continuity_checks(contract: dict) -> list:
    """闸 126：物料路径连续性（v1.13.0，2026-11-04）。

    病根（用户第二次当场指出）：
      「管道连接之间有很大的缝隙」。实测物料路径上有 **423mm 和 519mm 两处大断口**，
      设备根本连不起来——而当时七道门禁全绿、STEP 已经交付。

    判据：
      合同若声明 `geometry.flow_path`（有序的零件名列表），
      则相邻两环必须在 `assembly.mates` 里有直接配合；
      且若两件都声明了 `bbox`，其包围盒在某个轴上必须重叠或相接（间隙 ≤ 容差）。
    """
    out = []
    gp = contract.get("geometry") or {}
    path = gp.get("flow_path") or []
    if not isinstance(path, list) or len(path) < 2:
        return out          # 没声明就不查（不强制，但建议声明）

    asm = contract.get("assembly") or {}
    mates = [m for m in (asm.get("mates") or []) if isinstance(m, dict)]
    pair_set = set()
    for m in mates:
        b = [_base_name(x) for x in (m.get("between") or [])]
        if len(b) == 2:
            pair_set.add(tuple(sorted(b)))

    # 1) 相邻环必须直接配合
    for i in range(len(path) - 1):
        a, b = _base_name(path[i]), _base_name(path[i + 1])
        if not a or not b:
            continue
        if tuple(sorted([a, b])) not in pair_set:
            out.append("物料路径第 %d→%d 环「%s → %s」没有直接配合（应是首尾相接）"
                       % (i + 1, i + 2, a, b))

    # 2) 若声明了 bbox，相邻环的包围盒必须重叠或相接
    #   ★ 判据逻辑（2026-11-04 自检抓出的真 bug）：
    #     第一版拿 `min(gaps)` 判——三轴里只要有一轴重叠就算通过，
    #     于是「X 相距 423mm、Y/Z 完全重叠」被放过（正是真实事故的形状）。
    #     正确判据：**每一轴都必须相接**（gap ≤ tol）。
    #     管道对接的意义是「两件的包围盒在三个方向上都碰上了」，
    #     不是「某一个方向碰上了」。
    tol = float(gp.get("flow_gap_tol_mm", 5.0))
    bbox = {}
    for c in (asm.get("components") or []):
        if isinstance(c, dict) and isinstance(c.get("bbox"), (list, tuple)) \
                and len(c["bbox"]) == 6:
            bbox[_base_name(c.get("name"))] = [float(v) for v in c["bbox"]]
    if bbox:
        for i in range(len(path) - 1):
            a, b = _base_name(path[i]), _base_name(path[i + 1])
            if a not in bbox or b not in bbox:
                continue
            ba, bb = bbox[a], bbox[b]
            gaps = []
            for ax in range(3):
                # 两段区间 [ba[ax],ba[ax+3]] 与 [bb[ax],bb[ax+3]] 的间距
                g = max(ba[ax] - bb[ax + 3], bb[ax] - ba[ax + 3])
                gaps.append(g)
            # 任一轴断开超过容差 => 断口
            worst = max(gaps)
            if worst > tol:
                axis = "XYZ"[gaps.index(worst)]
                out.append("物料路径「%s → %s」在 %s 轴相距 %.1fmm"
                           "（容差 %.1f），疑似断口——三轴间距 %s"
                           % (a, b, axis, worst, tol,
                              [round(g, 1) for g in gaps]))
    return out


# ─────────────────────────────────────────────────────────────────────────────
# 教材方法论四闸（v1.18.0，2026-11-04，闸 127~130）
# 来源：清华社《SolidWorks 2021》第5章。见 references/textbook_method.md。
#
# 设计原则（与技能既有纪律一致）：不是提醒，是「不过不许往下走」的硬闸。
# 这四闸都在 W2 合同阶段执行，因为教材要求「布局骨架」和「自由度规划」
# 必须在 W3 取形之前完成——放在 W4 装配阶段就晚了（接口几何没造出来，
# 想加「重合」也没面可贴）。
# ─────────────────────────────────────────────────────────────────────────────

def method_checks(contract: dict) -> list:
    """闸 127：装配方法必须声明（教材 5.2/5.3 是设计前决策）。"""
    out = []
    job = contract.get("job") or {}
    asm = contract.get("assembly") or {}
    m_job = job.get("assembly_method")
    m_asm = asm.get("method")
    if not m_job:
        out.append("job.assembly_method 未声明（教材：装配方法是设计前决策，"
                   "可选 bottom_up / top_down / layout_sketch）")
    if m_job and m_asm and m_job != m_asm:
        out.append("job.assembly_method=%r 与 assembly.method=%r 不一致"
                   % (m_job, m_asm))
    if m_asm == "layout_sketch" and not (asm.get("layout") or {}).get("axes"):
        out.append("声明了 layout_sketch 却没写 assembly.layout.axes —— "
                   "等于声明了骨架却没建骨架（教材 5.1.3）")
    return out


def interface_plan_checks(contract: dict) -> list:
    """闸 128：接口配合计划（教材「每对接口 2 条配合」+ 有孔件才许同轴心）。"""
    out = []
    asm = contract.get("assembly") or {}
    plan = asm.get("interface_plan") or []
    comps = [c.get("name") for c in (asm.get("components") or [])
             if isinstance(c, dict) and c.get("name")]
    base = asm.get("base_component")

    if not plan:
        # 没声明不强制失败：老合同走既有闸 125/126，新方法才要求
        return out

    # 1) 覆盖率：除基座外每个组件至少出现在一条接口里
    paired = set()
    for it in plan:
        for nm in (it.get("between") or []):
            paired.add(_base_name(nm))
    orphans = [c for c in comps
               if _base_name(c) != _base_name(base) and _base_name(c) not in paired]
    if orphans:
        out.append("interface_plan 覆盖不全，以下零件从没想过「和谁连」：%s"
                   % "、".join(orphans[:12]))

    # 2) 每对接口恰好 2 条配合（教材台虎钳案例的节奏）
    for it in plan:
        mid = it.get("id") or "?"
        n = len(it.get("mates") or [])
        if n < 2:
            out.append("接口 %s 只有 %d 条配合（教材：每对接口 2 条 —— "
                       "同轴心 + 重合/距离，欠一条就是欠约束）" % (mid, n))
        # 3) 有孔件才许 concentric（教材技术要点原文）
        types = [str(m.get("type")) for m in (it.get("mates") or [])]
        if "concentric" in types and it.get("has_hole") is False:
            out.append("接口 %s 声明无孔(has_hole=false)却用 concentric —— "
                       "教材：无孔零部件用除同轴心外的配合" % mid)
        # 4) 至少一条是轴向/面贴合类
        axial = {"coincident", "distance", "parallel", "perpendicular"}
        if n >= 2 and not any(t in axial for t in types):
            out.append("接口 %s 全是径向类配合、没有端面贴合 —— "
                       "轴向自由度没消除（教材 5.1.2）" % mid)
    return out


def dof_plan_checks(contract: dict) -> list:
    """闸 129：自由度规划（教材 5.1.2「6 自由度，配合=消除自由度」）。"""
    out = []
    asm = contract.get("assembly") or {}
    plan = asm.get("dof_plan") or []
    if not plan:
        return out                       # 同上：新方法才要求

    comps = [c.get("name") for c in (asm.get("components") or [])
             if isinstance(c, dict) and c.get("name")]
    base = asm.get("base_component")
    target = {"fixed": 6, "revolute": 5, "sliding": 4}
    declared = {_base_name(x.get("component")): x for x in plan
                if isinstance(x, dict) and x.get("component")}

    # 1) 覆盖率
    missing = [c for c in comps
               if _base_name(c) != _base_name(base)
               and _base_name(c) not in declared]
    if missing:
        out.append("dof_plan 未覆盖以下零件（教材：每件都要明确该消几个自由度）：%s"
                   % "、".join(missing[:12]))

    # 2) target_removed 与 motion_class 必须匹配
    for row in plan:
        mc = row.get("motion_class")
        tr = row.get("target_removed")
        nm = row.get("component")
        if mc in target and isinstance(tr, (int, float)) and int(tr) != target[mc]:
            out.append("dof_plan.%s motion_class=%s 应消除 %d 个自由度，"
                       "却写 target_removed=%s（教材：固定6/转动5/滑动4）"
                       % (nm, mc, target[mc], tr))

    # 3) interface_plan.motion_after 与 dof_plan 自洽
    # ★ motion_after 描述的是「b 相对 a 装完后的运动」，只校验 between 里
    #   第二个组件（从动件）。第一版把两个组件都比对了，结果固定座也被
    #   要求 revolute —— 2026-11-04 用教材最小合同实测抓出。
    ip = asm.get("interface_plan") or []
    for it in ip:
        ma = it.get("motion_after")
        between = it.get("between") or []
        if not ma or len(between) < 2:
            continue
        k = _base_name(between[1])
        if k in declared and declared[k].get("motion_class") != ma:
            out.append("接口 %s 声明装完是 %s，但 dof_plan.%s 写的是 %s"
                       % (it.get("id"), ma, k,
                          declared[k].get("motion_class")))
    return out


def subassembly_checks(contract: dict) -> list:
    """闸 130：子装配划分（教材 5.2「子装配 → 总装」，反全平铺）。"""
    out = []
    asm = contract.get("assembly") or {}
    subs = asm.get("subassemblies") or []
    comps = [c.get("name") for c in (asm.get("components") or [])
             if isinstance(c, dict) and c.get("name")]
    base = asm.get("base_component")
    n = len(comps) + 1                  # + base

    if n >= 8 and len(subs) <= 1:
        out.append("%d 个组件却只有 %d 个子装配（全平铺）—— "
                   "教材 5.2 要求按功能模块分子装配再插总装；"
                   "茶汤装置实测 21 件全平铺导致 20 条配合互相纠缠"
                   % (n, len(subs)))
    if not subs:
        return out

    # members 并集必须等于零件表（漏件/多件都要报）
    members = set()
    for s in subs:
        for m in (s.get("members") or []):
            members.add(_base_name(m))
    declared = {_base_name(c) for c in comps}
    declared.add(_base_name(base))
    miss = declared - members
    extra = members - declared
    if miss:
        out.append("subassemblies 漏掉零件：%s" % "、".join(sorted(miss)[:12]))
    if extra:
        out.append("subassemblies 写了不存在的零件：%s"
                   % "、".join(sorted(extra)[:12]))
    return out


def fail(code: str, exit_code: int, detail: str = "") -> "NoReturn":  # type: ignore[valid-type]
    msg = code if not detail else "%s: %s" % (code, detail)
    sys.stderr.write("ERROR %s\n" % msg)
    sys.stderr.flush()
    sys.exit(exit_code)


# --------------------------------------------------------------------------
# YAML 加载
# --------------------------------------------------------------------------
def load_yaml(path: str) -> dict:
    try:
        import yaml  # type: ignore
    except Exception:
        fail("CONTRACT_DEP_MISSING", EXIT_DEP_MISSING,
             "pyyaml 未安装，请先 pip install pyyaml")
    with open(path, "r", encoding="utf-8") as fh:
        try:
            data = yaml.safe_load(fh)
        except Exception as exc:
            fail("CONTRACT_SCHEMA_INVALID", EXIT_SCHEMA_INVALID,
                 "YAML 解析失败: %s" % exc)
    if not isinstance(data, dict):
        fail("CONTRACT_SCHEMA_INVALID", EXIT_SCHEMA_INVALID, "根节点必须是 mapping")
    return data


# --------------------------------------------------------------------------
# Schema：节点 = {"t": 类型, "req": [...], "opt": [...], "children": {...}}
# 类型: dict / list / str / num / bool / any / enum
# --------------------------------------------------------------------------
def d(children: dict, req=(), opt=()):
    return {"t": "dict", "children": children, "req": list(req), "opt": list(opt)}


def l(item, allow_empty=True):
    return {"t": "list", "item": item, "allow_empty": allow_empty}


def s():
    return {"t": "str"}


def n():
    return {"t": "num"}


def b():
    return {"t": "bool"}


def a():
    return {"t": "any"}


def e(values):
    return {"t": "enum", "values": list(values)}


PARAM = d({"value": a(), "unit": s(), "status": s(), "provenance": s()},
          req=["unit"], opt=["value", "status", "provenance"])

HARD_LOCK = d({"name": s(), "nominal": n(), "tolerance": n(), "unit": s(), "note": s()},
              req=["name", "nominal", "tolerance", "unit"], opt=["note"])

ANCHOR = d({"name": s(), "component": s(), "at": l(n()), "frame": s(), "note": s()},
           req=["name"], opt=["component", "at", "frame", "note"])

SOURCE_FILE = d({"path": s(), "role": e(["base", "component"]), "config": s()},
                req=["path", "role"], opt=["config"])

# spec_source：**每个零件**的形状/尺寸是从哪查来的（v1.8.0 硬闸）。
#
# 真机事故（2026-10-26 机箱）：整机 evidence.sources 只写了两条 ——
# kind: user（用户那句"画个机箱"）和 kind: library（一个风扇），
# 于是 192×320×190 这组尺寸、「φ92×55 塔式散热」这种描述全是拍脑袋编的，
# 结果画出一台装不进 ATX 主板（305×244）、没有显卡位、散热器类型都写错的盒子，
# 而六道门禁全绿。根因不是没写 evidence，是**闸只查"字段填了没"，
# 不查"来源是真是假"**，kind: user 被当成规格来源放行了。
#
# 所以：不允许 kind: user（用户一句话不是规格）；联网/标准来源必须留
# url 或 query；derived（由已检索尺寸推导）必须写 from。
SPEC_SOURCE = d({"kind": e(["web_search", "web", "standard", "datasheet",
                            "vendor", "partlib_measured", "derived",
                            # design_brief：**保留声明只为给出明确报错**。
                            # 它等于自述"这零件的尺寸是任务书虚构的、没查过真实
                            # 规格"，写了就判死。留着它而不是删掉，是为了让人拿到
                            # 一句"必须换成 web_search/standard"，而不是一句
                            # 泛泛的"未知字段"（与已废弃字段同款处理）。
                            "design_brief"]),
                 # ref：URL / 标准号 / 检索词 / 库内相对路径
                 "ref": s(),
                 # dims：检索到的关键形状与尺寸，如 "305×244×1.6"
                 "dims": s(),
                 # url / query：联网类来源必须留一条检索痕迹（v1.8.2）。
                 # 只写 ref（"我记得 ATX 是 305×244"）查不出检索行为，
                 # 闸就退化成"填了就行"——B-SW12 的同族形态。
                 "url": s(), "query": s(),
                 # from：kind=derived 时写清由哪个已检索零件的尺寸推导
                 "from": s()},
                req=["kind", "ref"], opt=["dims", "from", "url", "query"])

# probes（v1.8.3.4）：**放弃真实形状的取证**。这是 fallback_reason 的补丁。
#
# 病根：v1.8.3 的形状闸对「真实硬件 + derived_geometry」只要求写 fallback_reason，
# 非空字符串即放行。于是一条完全合法的偷懒路径出现了——
# 「先挑几个好做的件补原型，剩下的写一句『无原型可锻造』」。
# 闸本该逼人去找原型，结果变成了帮人把偷懒写在纸上（真机 pc-case-atx-003：
# 散热器/显卡就是这么过的闸；而 T0 库里"散热器"其实是 Koolance 水冷冷排，
# 压根没做品类核对，等于连"查无"两个字都是编的）。
# 所以：不许只写「为什么不做」，必须写「查过哪几条通道、每条返回了什么」。
PROBE = d({"channel": e(["T-1", "T0", "T1", "T2", "T3"]),
           "query": s(),
           "result": e(["no_match", "found", "found_but_skipped"]),
           "note": s()},
          req=["channel", "query", "result"], opt=["note"])

# shape_source（v1.8.3 硬闸）：**形状**是从哪条取形通道拿到手的。
#
# 与 spec_source 的分工：spec_source 管「尺寸查没查」，shape_source 管
# 「形状从哪来」。尺寸查对了照样能画成方块——真机 pc-case-atx-002 的
# make_parts.py 里 Box/Cylinder 原语 15 处、倒角仅 1 处，主板、电源、
# 显卡、散热器全是「尺寸真、形状假」的长方体，而合同层的 spec_source 闸
# 照样全过。两道闸之间那个洞，就是「零件外观与真实零件不像」的病根。
#
# 通道 enum 与 workflow.md W3 五级取形一一对应：
#   T-1 toolbox_local / T0 local_library / T1 online_model /
#   T2 webshape_forge / T3 partforge / 外加 derived_geometry（自建模结构件）。
# 每类通道都必须带**通道专属证据**（ref / 库内路径 / url / 图url / 原型+规格 /
# 推导来源），空填 = 闸等于没开（B-SW12 同族：承诺与动作不一致）。
SHAPE_SOURCE = d({"kind": e(["toolbox_local", "local_library", "online_model",
                             "webshape_forge", "partforge", "derived_geometry",
                             # design_brief：保留声明只为给明确报错——等于自述
                             # "形状是临场拍的 Box/圆柱，没走任何取形通道"。
                             "design_brief"]),
                  # ref：通道产物。T-1 主件路径@配置 / T0 库内相对路径
                  "ref": s(),
                  # url：T1 在线模型、T2 参考图的可回访链接
                  "url": s(),
                  # forge_type：T2/T3 必写，必须是 partforge 真表里存在的原型
                  "forge_type": s(),
                  # spec：锻造规格串（partforge parse_spec 吃得下的写法）
                  "spec": s(),
                  # derived_from：derived_geometry 必须写清几何由哪个已检索零件
                  # 的尺寸推导（如「背板外形←整机后板尺寸」）
                  "derived_from": s(),
                  # min_faces（v1.8.3.7）：derived_geometry 必须声明「这个形状
                  # 至少有多少个面」。这是**可被证伪的数字**——W5 用零件实测
                  # face_count 对账，写小了当场露馅。
                  # 病根：derived_from 是散文，写「六棱柱」而实物是 Cylinder
                  # 光圆柱（3 面）也照样过闸，因为没人回读。
                  # 用 num 而不是 str：合同里直接写 min_faces: 12 才自然，
                  # 逼人加引号写 "12" 只会让人抄错。整数性在 checks 里另判。
                  "min_faces": {"t": "num"},
                  # fallback_reason：标准件走 T3/T2 时的回落理由（T-1 主库没有
                  # 该规格 / 无网）；真实硬件走 derived_geometry 时必须声明
                  # 为什么放弃真实形状（近似建模声明）
                  "fallback_reason": s(),
                  # probes：真实硬件走 derived_geometry 时的**逐通道查无取证**
                  # （v1.8.3.4）。有理由不算数，有取证才算数——见 PROBE 注释。
                  "probes": l(PROBE),
                  # scale_target_mm：T0 模型缩放到装配比例的实测目标
                  "scale_target_mm": s(),
                  "note": s()},
                 req=["kind"],
                 opt=["ref", "url", "forge_type", "spec", "derived_from",
                     "min_faces", "fallback_reason", "probes",
                     "scale_target_mm", "note"])

# shape_audit（v1.8.3.4）：**建模之前的全量缺口盘点**，W3 的开工许可证。
#
# 病根：v1.8.3 的 shape_source 是逐零件声明，看起来每件都交代了，但它不强制
# 「先整体扫一遍」。于是可以先挑好做的做完，剩下的边做边兜底——工序做反了。
# 用户原话：「这两个锻造原型为什么缺失呢，你不应该在做之前就寻找好原型吗」。
# 修法：把「逐个判断这件东西是真硬件还是我设计的」变成合同里的显式清单，
# 且与零件表**自动对账**（填错/漏填都会被拒），靠"顺手写个数"过不去。
SHAPE_AUDIT_ITEM = d({"name": s(),
                      # basis：凭什么这么判——真硬件写型号/标准号/厂商规格；
                      # 设计件写「外形由哪个整机尺寸决定、无市售型号」。
                      # （两栏共用一个字段：分开写 why/basis 只会让人复制粘贴，
                      #  实测 check_wiring 立刻判定 why 是哑字段。）
                      "basis": s()},
                     req=["name"], opt=["basis"])
SHAPE_AUDIT = d({"status": e(["done"]),
                 # 有市售型号/厂商规格的件：形状不做主，必须去取真形
                 "real_hardware": l(SHAPE_AUDIT_ITEM),
                 # 形状由本案设计决定的件（自建模钣金/玻璃/脚垫）：derived 正当
                 "derived_design": l(SHAPE_AUDIT_ITEM),
                 "note": s()},
                req=["status", "real_hardware", "derived_design"], opt=["note"])

COMPONENT = d({"name": s(), "source": s(), "quantity": n(), "config": s(),
                # 直接位姿放置：无配合约束的零件（如按节圆阵列的滚珠）用它落位。
                # 注意这类零件不参与配合求解，见 SKILL.md「放置件」说明。
                "origin": l(n()), "rotation": l(n()),
                # spec_source：建模前必须先查清这个零件真实长什么样（v1.8.0）
                "spec_source": SPEC_SOURCE,
                # shape_source：这个零件的形状走哪条取形通道（v1.8.3）
                "shape_source": SHAPE_SOURCE},
              req=["name", "source"],
              opt=["quantity", "config", "origin", "rotation", "spec_source",
                   "shape_source"])

MATE = d({"type": e(["concentric", "coincident", "distance", "parallel",
                     "perpendicular", "tangent", "angle", "gear", "lock"]),
          "between": l(s(), allow_empty=False),
          "axis": e(["X", "Y", "Z"]),
          "lock_rotation": b(),
          "value": n(),
          "align": e(["aligned", "anti_aligned", "closest"]),
          "entities": l(d({"component": s(), "entity": s(),
                           "type": e(["PLANE", "FACE", "AXIS", "EDGE", "SKETCH",
                                      "DATUMPOINT", "VERTEX"])},
                         req=["entity", "type"], opt=["component"])),
          "note": s()},
         req=["type"], opt=["between", "axis", "lock_rotation", "value",
                            "align", "entities", "note"])

# 以下两段**保留 SCHEMA 声明**，目的不是放行，而是让语义层能给出
# 「已移除 + 原因」的明确报错。若从 SCHEMA 删掉，用户只会拿到一句
# 泛泛的「未知字段」，不知道为什么不行。声明 + 拒绝 > 不声明。
EXPLODE_STEP = d({"component": s(),
                  "direction": l(n()),
                  "distance": n()},
                 req=["component", "direction", "distance"])

# 验收阈值的来源声明（v1.14.0，2026-11-04）
# 病根：我把「让门禁变绿」当成了「让设计变对」——
#   volume 基线照抄实测、envelope 照抄实测、interference 先改到 0 再填 0。
#   结果这些闸退化成「模型等于自己」的同义反复，却仍显示全绿。
# provenance 强制每条验收项说清「这个数是怎么来的」：
#   derived_from_design   ← 真闸门
#   engineering_tolerance ← 真闸门
#   measured_after_build  ← 无效闸门，freeze_acceptance.py audit 会标红
PROVENANCE = d({"kind": e(["derived_from_design",
                           "engineering_tolerance",
                           "measured_after_build"]),
                "note": s()},
               req=["kind"], opt=["note"])

# 装配体身份门禁：真实装配体（命名组件树）vs 复合体（COMPOUND）
ASSEMBLY_IDENTITY = d({"expected_components": n(),
                       "require_named": b(),
                       "forbid_compound": b(),
                       "provenance": PROVENANCE},
                      opt=["expected_components", "require_named",
                           "forbid_compound", "provenance"])



# ── 教材方法论四段（v1.18.0，2026-11-04）──
# 来源：清华社《SolidWorks 2021》第5章"零件装配设计"。
# 病根：茶汤装置 21 件里 19 件只有 concentric、全平铺、423/519mm 断口，
#   全都是「接口不是预设的」这一个缺失的三个症状。
# 修法：把「接口」升格为与「零件」平级的一等公民——
#   W1 取证 → W2 落合同(layout/subassemblies/interface_plan/dof_plan)
#   → W3 从骨架长出零件 → W4 按 interface_plan 装配 → W5 按 dof_plan 审计。
#   这四段在 W3 取形之前必须就位，绝不能等装配时再想零件怎么连。

# ① 布局骨架：教材 5.1.3「设计最初阶段在顶层建骨架」
LAYOUT_AXIS = d({"name": s(), "origin": l(n()), "dir": l(n())},
                req=["name", "origin", "dir"])
LAYOUT_FACE = d({"name": s(), "origin": l(n()), "normal": l(n())},
                req=["name", "origin", "normal"])
LAYOUT = d({"axes": l(LAYOUT_AXIS), "faces": l(LAYOUT_FACE)},
           opt=["axes", "faces"])

# ② 子装配划分：教材 5.2「子装配 → 总装」，反全平铺
SUBASSEMBLY = d({"name": s(), "members": l(s()), "layout_ref": s()},
                req=["name", "members"], opt=["layout_ref"])

# ③ 接口配合计划：教材「每对接口 2 条配合 = 同轴心(孔) + 重合(台阶面)」
INTERFACE_MATE = d({"type": e(["concentric", "coincident", "distance",
                               "parallel", "perpendicular", "tangent"]),
                    "ref": s(), "value": n(), "note": s()},
                   req=["type"], opt=["ref", "value", "note"])
INTERFACE_ITEM = d({"id": s(), "between": l(s()), "mates": l(INTERFACE_MATE),
                    "motion_after": e(["fixed", "revolute", "sliding"]),
                    "intentional_dofs": l(s()), "has_hole": b()},
                   req=["id", "between", "mates"],
                   opt=["motion_after", "intentional_dofs", "has_hole"])

# ④ 自由度规划：教材 5.1.2「6 自由度，配合=消除自由度」
DOF_PLAN_ITEM = d({"component": s(),
                   "motion_class": e(["fixed", "revolute", "sliding"]),
                   "target_removed": n(), "intentional_dofs": l(s())},
                  req=["component", "motion_class", "target_removed"],
                  opt=["intentional_dofs"])

# 装配方法：教材 5.2/5.3，必须是设计前决策
ASSEMBLY_METHOD = e(["bottom_up", "top_down", "layout_sketch"])

# ---------------------------------------------------------------------------
# evidence（结构取证）—— v1.6.8 起为**强制段**
#
# 背景（真机事故）：6204 轴承被画成两个同心光环，中间空 6mm 没有滚珠，
# 六道门禁全绿、报告 PASSED。根因不是哪条判据写错，而是**整个流程没有
# 任何一步要求"先搞清楚这东西长什么样"**。SKILL.md 里那条
# "轴承不得画成圆环"从 v1.3 就在，但文档规则对执行中的 Agent 无效。
#
# 所以取证必须是**合同里的结构化数据 + 代码闸**，而不是文档里的一句提醒。
# ---------------------------------------------------------------------------
EVIDENCE_SOURCE = d({"kind": e(["web_search", "web", "standard", "datasheet",
                                "vendor", "image", "library", "user"]),
                     "ref": s(), "retrieved": s(), "note": s(),
                     # url / query：联网来源必须留一条，证明真的检索过。
                     # 只写 ref（"我记得 ATX 是 305×244"）查不出检索行为，
                     # 闸就退化成"填了就行"。
                     "url": s(), "query": s()},
                    req=["kind", "ref"],
                    opt=["retrieved", "note", "url", "query"])
EVIDENCE_DIM = d({"name": s(), "value": n(), "unit": s(), "tolerance": n(),
                  "source": s(),
                  # check：这条数字**怎么被实测值兑现**（v1.6.9）。不写就只是
                  # 抄进报告的文字，画成什么样都没人管 —— 6204 的"外径 47"
                  # 就是这么被无视的。可选值见 verify_structure.check_dimensions。
                  "check": e(["bbox_max", "bbox_mid", "bbox_min",
                              "bbox_x", "bbox_y", "bbox_z",
                              "volume", "body_bbox_max"]),
                  # body_bbox_max 用：期望有几个外形约等于该值的实体（如 8 颗滚珠）
                  "bodies": n()},
                 req=["name", "value"],
                 opt=["unit", "tolerance", "source", "check", "bodies"])
EVIDENCE_PART = d({"name": s(), "feature": s(), "quantity": n(),
                   # match：装配体里的实际组件名子串。取证写"滚珠"、
                   # 装配里叫"滚珠-1"或"轴承外圈"时靠它对准，避免误报。
                   "match": s(),
                   # transmits：该零件是否参与传力。True 的零件缺失 = 结构断裂。
                   "transmits": b()},
                  req=["name"], opt=["feature", "quantity", "match", "transmits"])
EVIDENCE = d({"status": e(["verified", "waived"]),
              "subject": s(),
              "sources": l(EVIDENCE_SOURCE),
              "key_dimensions": l(EVIDENCE_DIM),
              "part_list": l(EVIDENCE_PART),
              "load_path": l(s()),
              "relative_motion": l(s()),
              # 参考图：真机照片/标准件截图。目视验收时与 preview.png 并排看。
              "reference_image": s(),
              # 关键尺寸能否被几何兑现。off 必须说明为什么不能，否则等于关闸。
              "dim_check": e(["enabled", "disabled"]),
              "dim_check_reason": s(),
              # shape_audit：建模前的全量缺口盘点（v1.8.3.4，W3 开工许可证）
              "shape_audit": SHAPE_AUDIT,
              "waive_reason": s(),
              "note": s()},
             req=["status"], opt=["subject", "sources", "key_dimensions",
                                  "part_list", "load_path", "relative_motion",
                                  "reference_image", "dim_check",
                                  "dim_check_reason", "shape_audit",
                                  "waive_reason", "note"])

# ---------------------------------------------------------------------------
# envelope（整机包络与必装项）—— v1.8.2 / B-SW14
#
# 真机事故（2026-10-26 电脑机箱）：用户三问里前两问全是这一族的——
#   「风扇单件尺寸是对的，但整机只有 192×320×190，装不进 ATX 主板（305×244）」
#   「零件表里根本没有显卡」
# 七道门禁一道都没拦住：它们验证的是**装配是否自洽**，
# 没有任何一道核对**整机 ≥ 必装件**。装配可以完全自洽却根本不成立。
#
# 声明了就得写对（holds 的名字必须真在零件表里、必装件必须有检索到的尺寸）；
# 整机有真实零件（spec_source 是联网/标准/库内实测）时**必须声明**。
# 纯虚构夹具（全部 derived）不强求——否则夹具只能伪造一条包络，那才是造假。
# ---------------------------------------------------------------------------
# 字段只留有人读的：`max_bbox_mm` / `note` 这类"写了没人读"的字段正是
# check_wiring.py 要抓的哑字段（承诺了能力却没实现），一律不进 schema。
ENVELOPE_HOLD = d({"name": s(),
                   "dims_mm": l(n()),
                   "dims": s(),
                   "clearance_mm": n(),
                   "must_exist": b(),
                   "spec_source": SPEC_SOURCE},
                  req=["name"],
                  opt=["dims_mm", "dims", "clearance_mm", "must_exist",
                       "spec_source"])
ENVELOPE_OVERALL = d({"min_bbox_mm": l(n()),
                      "source": s()},
                     opt=["min_bbox_mm", "source"])
ENVELOPE = d({"status": e(["verified", "waived"]),
              "overall": ENVELOPE_OVERALL,
              "holds": l(ENVELOPE_HOLD),
              "waive_reason": s()},
             req=["status"],
             opt=["overall", "holds", "waive_reason"])

SCHEMA = d(
    {
        "job": d({"id": s(),
                  # name = 交付产品名。用户让做个电脑机箱，交付就得叫「电脑机箱」，
                  # 不能叫 assembly_v5 —— 后者是每轮迭代换出来的版本号，
                  # 用户拿到手根本认不出这是什么（v1.8.1 CONTRACT_DELIVERABLE_...）。
                  "name": s(),
                  "type": e(["assembly", "batch"]),
                  "source_policy": e(["copy_on_write", "in_place"]),
                  "deliverable": d({"formats": l(s(), allow_empty=False)},
                                   opt=["formats"]),
                  # v1.18.0 教材方法论：装配方法是设计前决策（5.2/5.3），
                  # 不是装配时的习惯。不声明就无法被后续闸审计。
                  "assembly_method": ASSEMBLY_METHOD,
                  "motion_summary": s(),
                  "note": s()},
                 req=["id", "type", "name"],
                 opt=["source_policy", "deliverable", "assembly_method",
                      "motion_summary", "note"]),
        "source": d({"base_dir": s(),
                     "files": l(SOURCE_FILE, allow_empty=False),
                     "standard_library": s()},
                    req=["base_dir", "files"], opt=["standard_library"]),
        "parameters": {"t": "map_of", "value": PARAM},
        "geometry": d({"hard_locks": l(HARD_LOCK),
                       "anchors": l(ANCHOR),
                       "coordinate_system": s()},
                      opt=["hard_locks", "anchors", "coordinate_system"]),
        "assembly": d({"base_component": s(),
                       "components": l(COMPONENT),
                       "mates": l(MATE),
                       "freeze_during_mates": b(),
                       # v1.18.0 教材方法论四段（见上方 LAYOUT 注释）
                       "method": ASSEMBLY_METHOD,
                       "layout": LAYOUT,
                       "subassemblies": l(SUBASSEMBLY),
                       "interface_plan": l(INTERFACE_ITEM),
                       "dof_plan": l(DOF_PLAN_ITEM),
                       "mates_allow_slide": a()},
                      req=["base_component"],
                      opt=["components", "mates", "freeze_during_mates",
                           "method", "layout", "subassemblies",
                           "interface_plan", "dof_plan",
                           "mates_allow_slide"]),
        "acceptance": d({"rebuild": d({"max_errors": n(), "provenance": PROVENANCE},
                                     req=["max_errors"], opt=["provenance"]),
                         "interference": d({"max_volume_mm3": n(),
                                            "treat_coincidence_as_interference": b(),
                                            "provenance": PROVENANCE},
                                           req=["max_volume_mm3"],
                                           opt=["treat_coincidence_as_interference",
                                                "provenance"]),
                         "body_count": d({"expected": n(), "provenance": PROVENANCE},
                                         req=["expected"], opt=["provenance"]),
                         "stl_assertions": d({"watertight": b(),
                                              "volume_tolerance_pct": n(),
                                              "bounding_box_tolerance_mm": n(),
                                              "expected_volume_mm3": a(),
                                              "expected_bbox_mm": l(n()),
                                              "provenance": PROVENANCE},
                                             opt=["watertight", "volume_tolerance_pct",
                                                  "bounding_box_tolerance_mm",
                                                  "expected_volume_mm3",
                                                  "expected_bbox_mm",
                                                  "provenance"]),
                         "visual": d({"views": l(s()), "provenance": PROVENANCE},
                                     opt=["views", "provenance"]),
                         "assembly_identity": ASSEMBLY_IDENTITY,
                         "exploded_view": d({"steps": l(EXPLODE_STEP),
                                             "provenance": PROVENANCE},
                                            opt=["steps", "provenance"]),
                         "dof_probe": d({"driver": s(),
                                         "angle_deg": n(),
                                         "axis": a(),
                                         "pivot": a(),
                                         "tol_mm": n(),
                                         "tol_deg": n(),
                                         "require_transmit": b(),
                                         "provenance": PROVENANCE},
                                        req=["driver"],
                                        opt=["angle_deg", "axis", "pivot",
                                             "tol_mm", "tol_deg",
                                             "require_transmit",
                                             "provenance"])},
                        req=["interference"],
                        opt=["rebuild", "body_count", "stl_assertions", "visual",
                             "assembly_identity", "exploded_view", "dof_probe"]),
        # 注：v1.6.8 从 SCHEMA 删除了 `outputs`、`recovery`、`assembly.template`、
        # `assembly.reassert_transforms`。它们由 check_wiring.py 查出为**哑字段**：
        # schema 放行但没有任何脚本读取，等于**承诺了能力却没实现**
        # （recovery 声称支持断点续跑与失败隔离，实际从未实现）。
        # 这类字段比"没有"更糟——用户写了以为生效。宁可报"未知字段"。
        "parameters": {"t": "map_of", "value": PARAM},
        "evidence": EVIDENCE,
        "envelope": ENVELOPE,
    },
    req=["job", "source", "assembly", "acceptance"],
    opt=["parameters", "geometry", "evidence", "envelope"],
)


def type_ok(node: dict, value) -> bool:
    t = node["t"]
    if t == "any":
        return True
    if t == "str":
        return isinstance(value, str)
    if t == "bool":
        return isinstance(value, bool)
    if t == "num":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if t == "enum":
        return value in node["values"]
    return True  # dict / list / map_of 单独处理


def walk(node: dict, value, path: str, errors: list):
    t = node["t"]

    if t == "dict":
        if not isinstance(value, dict):
            errors.append("%s: 期望 mapping，实际 %s" % (path, type(value).__name__))
            return
        allowed = set(node["children"].keys())
        for k in value:
            if k not in allowed:
                errors.append("%s.%s: 未知字段（schema 严格匹配）" % (path, k))
        for k in node["req"]:
            if k not in value:
                errors.append("%s.%s: 必填字段缺失" % (path, k))
        for k, sub in node["children"].items():
            if k in value:
                walk(sub, value[k], "%s.%s" % (path, k), errors)
        return

    if t == "map_of":
        if not isinstance(value, dict):
            errors.append("%s: 期望 mapping，实际 %s" % (path, type(value).__name__))
            return
        for k, v in value.items():
            walk(node["value"], v, "%s.%s" % (path, k), errors)
        return

    if t == "list":
        if not isinstance(value, list):
            errors.append("%s: 期望 list，实际 %s" % (path, type(value).__name__))
            return
        if not value and not node.get("allow_empty", True):
            errors.append("%s: 不允许为空列表" % path)
        for i, item in enumerate(value):
            walk(node["item"], item, "%s[%d]" % (path, i), errors)
        return

    if not type_ok(node, value):
        want = node["values"] if t == "enum" else t
        errors.append("%s: 类型不匹配，期望 %s，实际 %r" % (path, want, value))


# --------------------------------------------------------------------------
# 语义规则
# --------------------------------------------------------------------------
def evidence_checks(contract: dict) -> list:
    """结构取证闸：合同必须交代「这东西到底长什么样」是从哪查来的。

    这是本技能唯一一道防「画错东西」的闸。六道几何门禁验证的都是
    *装配是否自洽*——两个同心光环共轴且能相对转动，在装配层面完全自洽，
    所以它们全绿。只有把取证声明的零件清单与装配实际组件对上，
    才能发现「中间少了滚珠」。

    status: waived 允许豁免（纯几何验证 / 用户明确提供结构），
    但必须写 waive_reason，避免用空豁免把这道闸架空。
    """
    out = []
    ev = contract.get("evidence")
    if ev is None:
        return ["缺少 evidence 段 —— 建模前必须先做结构取证。\n"
                "      真实事故：6204 轴承被画成两个同心光环（中间空 6mm 没有滚珠），\n"
                "      六道门禁全绿、报告 PASSED，但它不是轴承。\n"
                "      至少补齐：sources（来源）/ key_dimensions（关键尺寸）/\n"
                "      part_list（零件清单）/ load_path（传力路径）。\n"
                "      确实无需取证时写 status: waived 并给出 waive_reason。"]
    if not isinstance(ev, dict):
        return ["evidence 必须是映射"]
    status = ev.get("status")
    if status == "waived":
        if not (ev.get("waive_reason") or "").strip():
            out.append("evidence.status=waived 必须写 waive_reason"
                       "（否则这道闸会被空豁免架空）")
        return out
    if not (ev.get("sources") or []):
        out.append("evidence.sources 为空：至少要有一条可追溯的来源"
                   "（web/image/standard/library/user）")
    else:
        for i, src in enumerate(ev["sources"]):
            if isinstance(src, dict) and not (src.get("ref") or "").strip():
                out.append("evidence.sources[%d]: ref 不能为空（要能照着找回去）" % i)
    if not (ev.get("part_list") or []):
        out.append("evidence.part_list 为空：取证必须说清这个零件/机构"
                   "由哪几个零件组成（轴承：外圈+内圈+N 颗滚珠+保持架）")
    if not (ev.get("key_dimensions") or []):
        out.append("evidence.key_dimensions 为空：至少要有一条可核对的关键尺寸")
    if not (ev.get("load_path") or []):
        out.append("evidence.load_path 为空：必须说清力是怎么传的。"
                   "（传力路径对不上 = 画出来的东西根本不是它）")
    # 关键尺寸必须能被几何兑现，否则写多少条都是摆设。
    dims = [x for x in (ev.get("key_dimensions") or []) if isinstance(x, dict)]
    if ev.get("dim_check") == "disabled":
        if not (ev.get("dim_check_reason") or "").strip():
            out.append("evidence.dim_check=disabled 必须写 dim_check_reason："
                       "关掉尺寸兑现闸要给出理由（哪道门禁替代它约束了这些尺寸）")
        # 关闸可以，但不能在"没有任何替代约束"的情况下关。
        # 光有理由文本是无成本的；要求同时声明配合，才算真有别的门禁在看几何。
        if not ((contract.get("assembly") or {}).get("mates") or []):
            out.append("evidence.dim_check=disabled 时必须声明 assembly.mates —— "
                       "否则这些关键尺寸没有任何门禁在约束（配合构型门禁会实测"
                       "孔位与孔径，是唯一能替代它的现成闸）")
    elif dims and not any((x.get("check") or "").strip() for x in dims):
        out.append("evidence.key_dimensions 里没有一条写 check —— 这些数字不会被"
                   "任何实测值兑现（v1.6.9 起由 verify_structure.py 强制）。\n"
                   "      能给包围盒/体积兑现的写 check: bbox_max|bbox_min|volume|"
                   "body_bbox_max；\n"
                   "      确实无法从几何兑现时写 evidence.dim_check: disabled + "
                   "dim_check_reason，\n"
                   "      说明由哪道门禁（配合构型/干涉）间接约束。")
    return out


# 联网/标准类来源。只有这几类能证明"真的查过规格"。
# 注意 `user`（用户一句话）和 `library`（库里有个件）**不算** ——
# 它们只说明"有人提过"，不说明"查过尺寸"。
RESEARCH_KINDS = {"web_search", "web", "standard", "datasheet", "vendor"}

# 过程版本号 / 占位名：job.name 撞上这些 = 交付名是迭代编号而不是产品名。
# 与 export_step.py 的 PROCESS_NAME_RE 同一套口径。
_PROCESS_NAME_RE = re.compile(
    r"(?i)(^|_)(assembly|asm|model|part|output|result|test|untitled|final)(_|$)"
    r"|(_v\d+$)|(^v\d+$)")


def spec_source_checks(contract: dict) -> list:
    """逐零件规格来源闸（v1.8.0）：每个零件建模前必须查过真实形状与尺寸。

    与 evidence_checks 的分工：`evidence` 闸管「整体这东西长什么样有没有交代」，
    本闸管**每一个零件**的尺寸是不是查来的。前者只要字段非空就过，
    于是「尺寸全是编的」照样放行 —— 2026-10-26 的机箱事故正是这么发生的：
    整机尺寸 192×320×190 装不进 ATX 主板（305×244），还把下压式散热写成塔式，
    而六道门禁全绿。本闸让"没查过"的合同根本编译不到装配阶段。
    """
    out = []
    ev = contract.get("evidence")
    if not isinstance(ev, dict) or ev.get("status") == "waived":
        return out
    srcs = [x for x in (ev.get("sources") or []) if isinstance(x, dict)]
    research = [x for x in srcs if (x.get("kind") or "") in RESEARCH_KINDS]
    comps = [c for c in ((contract.get("assembly") or {}).get("components") or [])
             if isinstance(c, dict)]
    # 只要有一个零件声称是真实零件（检索来的 / 库里实测的），整机就必须有
    # 一条联网或标准来源。纯虚构夹具（全部 design_brief/derived）不强求 ——
    # 否则夹具只能伪造一条 URL，那才是真的造假。
    kinds = {(c.get("spec_source") or {}).get("kind") if isinstance(
        c.get("spec_source"), dict) else None for c in comps}
    has_real = bool(kinds & (RESEARCH_KINDS | {"partlib_measured"}))
    if has_real and not research:
        out.append(
            "evidence.sources 没有一条联网/标准来源（kind 需为 web_search|web|"
            "standard|datasheet|vendor）。\n"
            "      kind: user（用户一句话）、kind: library（库里有件）都不算规格来源：\n"
            "      它们只证明有人提过，不证明查过尺寸。真机事故：机箱合同只写\n"
            "      kind: user + kind: library，于是整机尺寸与零件规格全是编的。")
    for i, x in enumerate(research):
        if not ((x.get("url") or "").strip() or (x.get("query") or "").strip()):
            out.append("evidence.sources[%d]（kind=%s）必须带 url 或 query："
                       "写清检索词或链接，才证明真的检索过"
                       % (i, x.get("kind")))
    for c in comps:
        name = c.get("name")
        ss = c.get("spec_source")
        if not isinstance(ss, dict):
            out.append("assembly.components[%r] 缺 spec_source —— 每个零件建模前"
                       "都必须先联网检索它的形状与尺寸，并把来源写进合同" % name)
            continue
        k = (ss.get("kind") or "").strip()
        if k == "design_brief":
            out.append("assembly.components[%r].spec_source.kind=design_brief："
                       "这等于声明「该零件尺寸是任务书虚构的、没查过真实规格」。\n"
                       "      教学夹具可以这么写；真实零件必须换成 web_search|"
                       "standard|datasheet|vendor|partlib_measured" % name)
        elif k not in RESEARCH_KINDS and k not in ("partlib_measured", "derived"):
            out.append("assembly.components[%r].spec_source.kind=%r 不是有效来源"
                       "（user 不算：用户一句话不是规格）" % (name, k))
        if k == "derived" and not (ss.get("from") or "").strip():
            out.append("assembly.components[%r].spec_source.kind=derived 必须写 from"
                       "（由哪个已检索零件的尺寸推导出来的）" % name)
        if not (ss.get("ref") or "").strip():
            out.append("assembly.components[%r].spec_source.ref 为空" % name)
        if k in RESEARCH_KINDS and not ((ss.get("url") or "").strip()
                                        or (ss.get("query") or "").strip()):
            out.append("assembly.components[%r].spec_source.kind=%s 必须带 url 或 query："
                       "写清检索词或链接，才证明真的检索过（只写 ref 查不出检索行为）"
                       % (name, k))
        # dims 必须写：光给一个 URL 说明不了"查到了什么"，查到的关键尺寸
        # 才是建模依据。空着等于把检索这步跳过了。
        if not (ss.get("dims") or "").strip():
            out.append("assembly.components[%r].spec_source.dims 为空：必须写出"
                       "检索到的关键形状与尺寸（如 '305×244×1.6'），这是建模依据"
                       % name)
    return out


# ── 形状通道闸（v1.8.3）─────────────────────────────────────────────────────
#
# 病根：spec_source 闸管住了「尺寸查没查」，但尺寸查对了照样能画成方块。
# 真机 pc-case-atx-002：make_parts.py 里 Box/Cylinder 原语 15 处、倒角 1 处，
# 主板、电源、散热器全是「尺寸真、形状假」的长方体，合同层 spec 闸照样全过，
# 七道门禁全绿。两道闸之间那个洞必须由 shape_source 补上：形状也得有出处。
SHAPE_KINDS = ("toolbox_local", "local_library", "online_model",
               "webshape_forge", "partforge", "derived_geometry")

# 真实硬件要放弃真形状，这三条通道必须先查过并留下「查无」记录：
#   T-1 本机 GB 标准件库（标准件的主场，不查就是懒）
#   T0  用户自建零件库（最可能直接有现成 SLDPRT 的地方）
#   T3  原型锻造（缺原型时**应该补原型**，不是绕开——这条逼人面对"要不要加原型"）
# T1 在线模型 / T2 网络取形可选补查（拿得到证据就补，拿不到不判死）。
REQUIRED_PROBE_CHANNELS = ("T-1", "T0", "T3")


def _shape_registry():
    """用 AST 从 partforge.py（+ 其附属原型模块）提取 REGISTRY / ALIASES 键名。

    不 import partforge：它在模块级 import build123d，缺依赖时会直接
    sys.exit(43)——校验器不该被被校验对象的依赖绑架。读文本提键，
    零依赖。解析失败返回 (None, None)：闸宁可跳过原型核对，
    也不让合同校验崩掉（并把跳过原因如实写进报告，见 main 的 WARN）。

    v1.9.0：原型可以放在附属模块里（如 partforge_hygienic.py），
    由 partforge.py 末尾 `REGISTRY.update(...)` 并入。只读主文件的字面量
    会漏掉这些键，把合法合同误判成 CONTRACT_SHAPE_UNSOURCED(121)。
    因此按同样的 AST 手法扫描同目录下所有 partforge_*.py 的 PROTOTYPES/ALIASES。
    """
    import ast
    import glob

    here = os.path.dirname(os.path.abspath(__file__))

    def _dict_keys(node):
        if not isinstance(node, ast.Dict):
            return set()
        return {k.value for k in node.keys
                if isinstance(k, ast.Constant) and isinstance(k.value, str)}

    def _scan(path):
        """返回 (registry_keys, alias_keys) —— 认 REGISTRY / ALIASES / PROTOTYPES。"""
        try:
            tree = ast.parse(open(path, "r", encoding="utf-8", errors="replace").read())
        except Exception:
            return set(), set()
        reg, alias = set(), set()
        for node in getattr(tree, "body", []):
            if not isinstance(node, ast.Assign) or not node.targets:
                continue
            name = getattr(node.targets[0], "id", None)
            if name in ("REGISTRY", "PROTOTYPES"):
                reg |= _dict_keys(node.value)
            elif name == "ALIASES":
                alias |= _dict_keys(node.value)
        return reg, alias

    reg, alias = _scan(os.path.join(here, "partforge.py"))
    for extra in glob.glob(os.path.join(here, "partforge_*.py")):
        r2, a2 = _scan(extra)
        reg |= r2
        alias |= a2
    return (reg or None), (alias or None)


def _probe_gaps(name, k_spec, probes) -> list:
    """真实硬件弃真形状的逐通道取证核对（v1.8.3.4）。返回问题列表，空 = 取证成立。

    为什么单独一个函数：这条判据的错法不止一种（没写 / 缺通道 / 查到了却不做 /
    查询串为空），每种都要给出不同的、能直接照做的回退指令。糊成一句
    「probes 不合法」等于没说。
    """
    out = []
    if not isinstance(probes, list) or not probes:
        return [
            "assembly.components[%r].shape_source: 该零件的尺寸来自真实硬件"
            "（spec_source.kind=%s），形状却用 derived_geometry 临场推导——\n"
            "      写一句 fallback_reason 不算取证。必须附 probes：逐条列出查过哪条"
            "取形通道、查询串是什么、返回什么（至少 %s 三条，且都必须 no_match）。\n"
            "      真机事故：pc-case-atx-003 的散热器/显卡就是这么过的闸——"
            "写「无原型可锻造」，而 partforge 只是还没写；\n"
            "      T0 库里那个「散热器」其实是 Koolance 水冷冷排，品类都不对。"
            "所谓「查无」，一次都没真查。" % (name, k_spec,
                                              "/".join(REQUIRED_PROBE_CHANNELS))]
    got = {}
    for i, pr in enumerate(probes):
        if not isinstance(pr, dict):
            out.append("assembly.components[%r].shape_source.probes[%d] 不是 mapping"
                       % (name, i))
            continue
        ch = str(pr.get("channel") or "").strip()
        q = str(pr.get("query") or "").strip()
        r = str(pr.get("result") or "").strip()
        if not ch:
            out.append("assembly.components[%r].shape_source.probes[%d] 缺 channel"
                       % (name, i))
            continue
        got[ch] = True
        if not q:
            out.append("assembly.components[%r].shape_source.probes[%s] 缺 query ——"
                       "查无必须附查询串，否则无法复核你到底查了什么" % (name, ch))
        if r == "found":
            out.append("assembly.components[%r].shape_source.probes[%s] 返回 found："
                       "你查到了却仍用 derived_geometry 近似。\n"
                       "      这不是「没有原型」，是「有原型没做」——走那条通道，"
                       "或写清为什么拿到的模型不能用" % (name, ch))
        elif r == "found_but_skipped":
            out.append("assembly.components[%r].shape_source.probes[%s] 是 "
                       "found_but_skipped：查到了但跳过。跳过不是缺口，是选择；"
                       "\n      选择要回 W3 真做，不许降级成 derived_geometry 糊过去"
                       % (name, ch))
        elif r != "no_match":
            out.append("assembly.components[%r].shape_source.probes[%s].result=%r "
                       "无效——只有 no_match 能支撑「无原型可用」这个结论"
                       % (name, ch, r))
    miss = [c for c in REQUIRED_PROBE_CHANNELS if c not in got]
    if miss:
        out.append("assembly.components[%r].shape_source.probes 缺通道 %s ——"
                   "没查过这条通道，就不能断言它没有（%s 必查）"
                   % (name, "/".join(miss), "/".join(REQUIRED_PROBE_CHANNELS)))
    return out


def shape_source_checks(contract: dict) -> list:
    """逐零件形状通道闸（v1.8.3）：形状必须来自 W3 五级取形的某一条通道。

    与 spec_source 闸的分工（互补，不是重复）：
      · spec_source：尺寸是不是查来的（kind + dims + url/query）；
      · 本闸：形状是哪条通道拿来的（kind + 通道专属证据）。
    光有前者，「尺寸全检索、外形全方块」照样过关——真机 pc-case-atx-002
    正是这么一路绿灯的。

    判据（通道专属证据，空填 = 闸等于没开，B-SW12 同族）：
      · 声称真实的零件（spec_source.kind ∈ 检索类 | partlib_measured）
        必须声明 shape_source —— 没声明通道 = 临场 Box/圆柱，判死；
      · 教学夹具（spec_source.kind=derived）可不声明：夹具本来就该是方块；
      · toolbox_local：ref（主件路径@配置，T-1 pick 的原始返回）；
      · local_library：ref（库内相对路径）+ scale_target_mm
        （T0 必须缩放到装配比例，partlib scale 的实测目标写进来）；
      · online_model：url（厂商站 / TraceParts / 3DContentCentral）；
      · webshape_forge：url（真实参考图）+ forge_type + spec；
      · partforge：forge_type + spec，且 forge_type 必须真的是 partforge
        表里有的原型（AST 提取 REGISTRY/ALIASES，防「声称锻造、实际没这原型」）；
      · derived_geometry：derived_from；零件本身是检索来的真实硬件时还必须
        写 fallback_reason（近似建模声明——用简化形状代替真实外形必须明说，
        不许偷偷方块化）；
      · design_brief：写了就判死（自述「形状是临场拍的」）。
    """
    out = []
    ev = contract.get("evidence")
    if not isinstance(ev, dict) or ev.get("status") == "waived":
        return out
    comps = [c for c in ((contract.get("assembly") or {}).get("components") or [])
             if isinstance(c, dict)]
    reg, alias = None, None
    claims_forge = any(isinstance(c.get("shape_source"), dict) and
                       str((c["shape_source"] or {}).get("kind") or "") in
                       ("partforge", "webshape_forge") for c in comps)
    if claims_forge:
        reg, alias = _shape_registry()

    for c in comps:
        name = c.get("name")
        ss = c.get("spec_source") if isinstance(c.get("spec_source"), dict) else {}
        k_spec = str(ss.get("kind") or "").strip()
        claims_real = k_spec in RESEARCH_KINDS or k_spec == "partlib_measured"
        sh = c.get("shape_source")
        if not isinstance(sh, dict):
            if claims_real:
                out.append(
                    "assembly.components[%r] 缺 shape_source —— 尺寸是查来的，"
                    "形状却没说从哪来：W3 五级取形必须落一条通道写进合同 "
                    "(%s)。\n"
                    "      真机事故：pc-case-atx-002 每个零件尺寸都联网检索过，"
                    "主板/电源/散热器却仍是长方体——\n"
                    "      尺寸真 ≠ 形状真，七道门禁对此全绿。"
                    % (name, "|".join(SHAPE_KINDS)))
            continue
        k = str(sh.get("kind") or "").strip()
        if k == "design_brief":
            out.append("assembly.components[%r].shape_source.kind=design_brief："
                       "等于自述「形状是临场拍的 Box/圆柱，没走任何取形通道」。\n"
                       "      自建模结构件走 derived_geometry；真实零件必须选一条 "
                    "W3 通道" % name)
            continue
        if k not in SHAPE_KINDS:
            out.append("assembly.components[%r].shape_source.kind=%r 不是有效通道"
                       "（W3 通道只有 %s）" % (name, k, "|".join(SHAPE_KINDS)))
            continue
        # ── 通道专属证据 ──
        if k == "toolbox_local" and not (sh.get("ref") or "").strip():
            out.append("assembly.components[%r].shape_source: toolbox_local 必须写"
                       " ref（T-1 主件路径@配置名，pick 命中返回的原始值）" % name)
        if k == "local_library":
            if not (sh.get("ref") or "").strip():
                out.append("assembly.components[%r].shape_source: local_library 必须写"
                           " ref（partlib 库内相对路径，fetch 回来的那个）" % name)
            if not (sh.get("scale_target_mm") or "").strip():
                out.append("assembly.components[%r].shape_source: local_library 必须写"
                           " scale_target_mm（T0 模型必须缩放到装配比例："
                           "partlib.py scale --target-dim 的实测目标）" % name)
        if k == "online_model" and not (sh.get("url") or "").strip():
            out.append("assembly.components[%r].shape_source: online_model 必须写"
                       " url（厂商样本 / TraceParts / 3DContentCentral 的模型来源链接）"
                       % name)
        if k == "webshape_forge" and not (sh.get("url") or "").strip():
            out.append("assembly.components[%r].shape_source: webshape_forge 必须写"
                       " url（校准形状用的真实图片，webshape fetch 的那张）" % name)
        if k in ("partforge", "webshape_forge"):
            ft = str(sh.get("forge_type") or "").strip()
            if not ft:
                out.append("assembly.components[%r].shape_source: kind=%s 必须写"
                           " forge_type（用 partforge 哪个原型锻造）" % (name, k))
            elif reg is None and alias is None:
                sys.stdout.write(
                    "WARN  形状闸：partforge 原型表读取失败，跳过 forge_type 核对"
                    "（不判死，但原型真伪未经确认）\n")
            else:
                known = False
                low = ft.lower()
                if reg and low in reg:
                    known = True
                if not known and alias:
                    if ft in alias:
                        known = True
                    else:
                        # partforge.resolve_type 的中文子串语义（「风扇」命中「风扇叶轮」）
                        known = any(cn in ft for cn in alias)
                if not known:
                    out.append(
                        "assembly.components[%r].shape_source.forge_type=%r 在 "
                        "partforge 原型表里不存在——声称走 %s 锻造，但这个类型"
                        "根本锻造不出来（先 partforge.py list 看清楚再写合同）"
                        % (name, ft, k))
            if not (sh.get("spec") or "").strip():
                out.append("assembly.components[%r].shape_source: kind=%s 必须写"
                           " spec（锻造规格串，如 120x25 / 150x86x140）" % (name, k))
        if k == "derived_geometry":
            if not (sh.get("derived_from") or "").strip():
                out.append("assembly.components[%r].shape_source: derived_geometry 必须写"
                           " derived_from（几何由哪个已检索零件/整机尺寸推导，"
                           "如「背板外形←整机后板 215×470」）" % name)
            # min_faces（v1.8.3.7）：把「形状长什么样」从散文变成可证伪的数字。
            # derived_from 写「六棱柱」、make_parts.py 里却是 Cylinder，闸全绿——
            # 因为没有人回读。面数是最便宜的回读标尺：光圆柱 3 面、方块 6 面、
            # 六棱柱（带内孔+倒角）21 面，写 12 就再也糊不过去。
            # 下限 4 是实体下界（四面体）；真正的判别力在 W5 的实测对账（闸 124），
            # 合同层只保证「有一个可被检验的承诺」。
            _mf = sh.get("min_faces")
            if _mf is None or (isinstance(_mf, str) and not _mf.strip()):
                out.append(
                    "assembly.components[%r].shape_source: derived_geometry 必须写 "
                    "min_faces（这个形状最少几个面）。\n"
                    "      它是 derived_from 的回读标尺：给个可被证伪的数字，"
                    "W5 拿零件实测 face_count 对账；\n"
                    "      本技能实测教训：合同写「六棱柱」、实物是 Cylinder 光圆柱"
                    "（3 面），文案与几何不一致却全绿通过" % name)
            else:
                try:
                    _mfv = int(str(_mf).strip())
                except (TypeError, ValueError):
                    out.append("assembly.components[%r].shape_source.min_faces=%r "
                               "不是整数（写面数，如 6 / 12 / 21）" % (name, _mf))
                else:
                    if _mfv < 4:
                        out.append(
                            "assembly.components[%r].shape_source.min_faces=%d 太小："
                            "实体最少 4 面（四面体）。\n"
                            "      光圆柱恰好 3 面——写成 3 等于自己承认「这是个圆柱」，"
                            "那就别声称六棱柱/带特征外形" % (name, _mfv))
            if claims_real:
                if not (sh.get("fallback_reason") or "").strip():
                    out.append(
                        "assembly.components[%r].shape_source: 该零件的尺寸来源是真实硬件"
                        "（spec_source.kind=%s），却选择 derived_geometry 临场推导——\n"
                        "      必须写 fallback_reason 声明为什么放弃真实外形"
                        "（近似建模声明：如「主板简化为板型长方体，PCB 细节不建模；"
                        "T1 无正版 STEP 模型」）。不许偷偷方块化。" % (name, k_spec))
                else:
                    # 取证部分单独成闸（122），免得「没写理由」和「理由没取证」
                    # 挤在同一个退出码里，回退时不知道该补哪一步。
                    pass
    return out


def shape_probe_checks(contract: dict) -> list:
    """真实硬件弃真形状的逐通道取证闸（v1.8.3.4，退出码 122）。

    与 121 的分工：121 管「通道声明齐不齐」，122 管「降级的理由有没有证据」。
    拆开是因为回退动作完全不同——121 回去补通道声明，122 回去补检索记录
    （或者被逼着去补原型）。
    """
    out = []
    ev = contract.get("evidence")
    if not isinstance(ev, dict) or ev.get("status") == "waived":
        return out
    for c in ((contract.get("assembly") or {}).get("components") or []):
        if not isinstance(c, dict):
            continue
        ss = c.get("spec_source") if isinstance(c.get("spec_source"), dict) else {}
        k_spec = str(ss.get("kind") or "").strip()
        if not (k_spec in RESEARCH_KINDS or k_spec == "partlib_measured"):
            continue
        sh = c.get("shape_source")
        if not isinstance(sh, dict):
            continue
        if str(sh.get("kind") or "").strip() != "derived_geometry":
            continue
        if not (sh.get("fallback_reason") or "").strip():
            continue          # 「连理由都没写」由 121 报，这里不重复数落
        out.extend(_probe_gaps(c.get("name"), k_spec, sh.get("probes")))
    return out


def _base_name(name) -> str:
    """零件名归一化：去掉实例后缀（支撑柱_1 → 支撑柱），用于盘点表与零件表对账。"""
    return re.sub(r"[_\-.]?\d+$", "", str(name or "").strip())


def shape_audit_checks(contract: dict) -> list:
    """建模前的全量缺口盘点闸（v1.8.3.4）。W3 的开工许可证。

    病根（用户当场指出）：pc-case-atx-003 首版先挑了「好做的三件」补原型，
    剩下的散热器/显卡直接写 fallback 兜底——工序做反了。用户原话：
    「这两个锻造原型为什么会缺失呢，你不应该在做之前就寻找好原型吗」。
    shape_source 闸管得住「每件都声明了通道」，但管不住「有没有先整体扫一遍」：
    逐件写、边写边定，永远能凑出一份看起来完整的合同。

    本闸把「盘点」这个动作本身变成必须提交的产物，且与零件表**自动对账**：
      · 真硬件清单（real_hardware）必须覆盖合同里所有检索类零件的基名；
      · 设计件清单（derived_design）必须覆盖其余零件的基名；
        两张表并集 ≠ 零件表 → 说明盘点表是抄的旧版，或压根没逐件判过；
      · 真硬件每条必须写 basis（型号/标准号/厂商规格）——「凭什么说它是真硬件」
        这一句正是判断力的落点，写不出来就说明没判过。
    """
    out = []
    ev = contract.get("evidence")
    if not isinstance(ev, dict) or ev.get("status") == "waived":
        return out
    comps = [c for c in ((contract.get("assembly") or {}).get("components") or [])
             if isinstance(c, dict)]
    if not comps:
        return out

    real, design = [], []
    for c in comps:
        ss = c.get("spec_source") if isinstance(c.get("spec_source"), dict) else {}
        k_spec = str(ss.get("kind") or "").strip()
        nm = _base_name(c.get("name"))
        if not nm:
            continue
        if k_spec in RESEARCH_KINDS or k_spec == "partlib_measured":
            real.append(nm)
        else:
            design.append(nm)
    # 纯设计件夹具（教学夹具/自建模结构件）没有真硬件可盘，闸不适用
    if not real:
        return out

    audit = ev.get("shape_audit")
    if not isinstance(audit, dict):
        return [
            "evidence.shape_audit 缺失 —— 本合同有 %d 件真实硬件"
            "（尺寸走检索/实测通道），却没有任何「建模前缺口盘点」记录。\n"
            "      盘点不是事后清点，是 W3 的开工许可证：先把每件判成「真硬件 / "
            "本案设计件」，真硬件再逐件定通道；\n"
            "      查不到通道的当场决定「补原型」还是「取证后降级」，而不是"
            "做着做着再写一句 fallback 兜底。\n"
            "      真机事故：pc-case-atx-003 首版先补了三个好做的原型、"
            "散热器/显卡留到后面写 fallback——顺序反了。" % len(real)]

    rh = audit.get("real_hardware")
    dd = audit.get("derived_design")
    if not isinstance(rh, list) or not isinstance(dd, list):
        return ["evidence.shape_audit 必须同时给出 real_hardware 与 derived_design "
                "两个列表（逐件判断，不许只写一个）"]

    def _names(items):
        got = {}
        for i, it in enumerate(items):
            if isinstance(it, dict):
                nm = _base_name(it.get("name"))
                if nm:
                    got[nm] = it
            elif isinstance(it, str) and it.strip():
                got[_base_name(it)] = {}
            else:
                out.append("evidence.shape_audit 列表第 %d 项不是 {name: ...}" % i)
        return got

    got_real = _names(rh)
    got_des = _names(dd)

    miss_real = sorted(set(real) - set(got_real))
    if miss_real:
        out.append(
            "evidence.shape_audit.real_hardware 漏了 %s —— 这些零件的 spec_source "
            "是检索类，就是真硬件，\n      盘点表里却没有：说明是边做边补的，"
            "不是开工前逐件盘的" % "/".join(miss_real))
    extra_real = sorted(set(got_real) - set(real))
    if extra_real:
        out.append(
            "evidence.shape_audit.real_hardware 里的 %s 在零件表里找不到"
            "（或其 spec_source 不是检索类）——\n      盘点表与合同对不上，"
            "多半是抄了上一版或改名后没同步" % "/".join(extra_real))

    all_names = set(real) | set(design)
    uncovered = sorted(all_names - set(got_real) - set(got_des))
    if uncovered:
        out.append(
            "evidence.shape_audit 没判过 %s —— 每件都必须明确归入"
            "「真硬件」或「本案设计件」，\n      漏判等于默认它可以随便画"
            % "/".join(uncovered))
    stray = sorted((set(got_real) | set(got_des)) - all_names)
    if stray:
        out.append("evidence.shape_audit 里的 %s 不是本合同零件" % "/".join(stray))

    no_basis = sorted(nm for nm, it in got_real.items()
                      if not str(it.get("basis") or "").strip())
    if no_basis:
        out.append(
            "evidence.shape_audit.real_hardware 里 %s 没写 basis ——\n"
            "      「凭什么说它是真硬件」（型号 / 标准号 / 厂商规格）正是判断的落点："
            "写不出来，说明这件没判过，只是被塞进了列表" % "/".join(no_basis))
    return out


def envelope_checks(contract: dict) -> list:
    """整机包络与必装项闸（v1.8.2 / B-SW14）：装得下吗？该有的件都有吗？

    此前七道门禁没有一道核对「整机 ≥ 必装件」。真机事故：机箱整机
    192×320×190，装不进 ATX 主板（305×244）；零件表里根本没有显卡；
    散热器是下压式却被当成塔式。每个零件单看都是对的，整机不成立。

    本闸在**合同层**先拦两件能在纸面上判定的事（几何层由
    `check_envelope.py` 用实测包围盒兑现）：

      1. 必装项（holds）的名字必须真的出现在零件表里 —— 缺显卡立刻见血；
      2. 必装项必须写出检索到的真实尺寸，且必须交代来源（spec_source）；
      3. 整机有一个真实零件（联网/标准/库内实测来源）就必须声明 envelope。

    纯虚构夹具（全部 derived）不强求 —— 否则夹具只能伪造一条包络，
    那才是真的造假（与 spec_source_checks 的豁免口径一致）。
    """
    out = []
    env = contract.get("envelope")
    comps = [c for c in ((contract.get("assembly") or {}).get("components") or [])
             if isinstance(c, dict)]
    names = set()
    base = ((contract.get("assembly") or {}).get("base_component") or "")
    if base:
        names.add(str(base).split(".")[0])
    for c in comps:
        if c.get("name"):
            names.add(str(c["name"]))

    kinds = {((c.get("spec_source") or {}).get("kind") if isinstance(
        c.get("spec_source"), dict) else None) for c in comps}
    has_real = bool(kinds & (RESEARCH_KINDS | {"partlib_measured"}))

    if not isinstance(env, dict):
        if has_real:
            out.append(
                "合同缺 envelope 段：整机里有真实零件（spec_source.kind ∈ %s），"
                "就必须声明整机包络与必装项。\n"
                "      真机事故：机箱整机 192×320×190 装不进 ATX 主板（305×244）、"
                "零件表里没有显卡，\n      七道门禁全绿 —— 它们只验证装配自洽，"
                "不验证「装得下吗」「该有的件都有吗」。"
                % sorted(RESEARCH_KINDS | {"partlib_measured"}))
        return out

    status = env.get("status")
    holds = [h for h in (env.get("holds") or []) if isinstance(h, dict)]
    if status == "waived":
        if not (env.get("waive_reason") or "").strip():
            out.append("envelope.status=waived 必须写 waive_reason")
        return out
    if not holds:
        out.append(
            "envelope.holds 为空：声明了包络闸却不写必装项，等于关闸。\n"
            "      可容纳类装配体（机箱/机架/箱体/外壳）必须列出它该装下的件\n"
            "      （如 ATX 主板 305×244、显卡、电源），并写出检索到的真实尺寸。")
        return out

    for i, h in enumerate(holds):
        name = str(h.get("name") or ("holds[%d]" % i))
        if h.get("must_exist", True) and not any(
                name in n or n in name for n in names):
            out.append(
                "envelope.holds[%d] %r 不在零件表里 —— 装配体里根本没有这个件。\n"
                "      真机事故：机箱零件表缺显卡，七道门禁没有一道问过"
                "「显卡呢？」" % (i, name))
        if not h.get("dims_mm") and not (h.get("dims") or "").strip():
            out.append("envelope.holds[%d] %r 没写 dims_mm：装得下与否无从判断，"
                       "必须写出检索到的真实尺寸（如 [305, 244, 1.6]）" % (i, name))
        ss = h.get("spec_source")
        if isinstance(ss, dict):
            k = (ss.get("kind") or "").strip()
            if k == "design_brief":
                out.append("envelope.holds[%d] %r 的 spec_source.kind=design_brief："
                           "等于声明「这尺寸是编的」，必装项尺寸必须查证"
                           % (i, name))
            if not (ss.get("ref") or "").strip():
                out.append("envelope.holds[%d] %r 的 spec_source.ref 为空" % (i, name))
    return out


def deliverable_checks(contract: dict) -> list:
    """交付物闸（v1.8.1）：合同必须声明「这东西叫什么、交付什么格式」。

    真机事故（2026-10-26 机箱 E2E）：装配体一路迭代存成
    `assembly.SLDASM → _v2 → _v3 → _v4 → _v5`（每轮换名是因为 SW 的 SaveAs3
    对已存在路径静默空操作），最后交到用户手里的文件名就叫 `assembly_v5`，
    格式是只有 SolidWorks 能开的 `.SLDASM`，而用户要的是
    **「包含很多零件组装而成的真实的可编辑的装配体 STEP 文件」**。
    两件事都没对上：名字是过程编号不是产品名，格式是原生格式不是可编辑 STEP。

    闸的内容：
      1. `job.name` 必须写，且不能是过程版本号 / 占位名（assembly_v5、model_3…）；
      2. 声明了 `job.deliverable.formats` 就必须含 `step`——
         只交 SLDASM/STL 等于交了个别人改不动的东西。
    """
    out = []
    job = contract.get("job") or {}
    name = (job.get("name") or "").strip()
    if not name:
        out.append("job.name 为空：合同必须声明交付产品名。\n"
                   "      用户让做个电脑机箱，交付就该叫「电脑机箱」，"
                   "而不是 assembly_v5 —— 后者是迭代编号，用户认不出这是什么。")
    elif _PROCESS_NAME_RE.search(name):
        out.append("job.name=%r 是过程版本号/占位名，不是产品名。\n"
                   "      改成产品名（如「电脑机箱」「ATX中塔机箱」）；"
                   "迭代中间产物留在过程目录，不进交付目录。" % name)
    fmts = [str(x).strip().lower()
            for x in ((job.get("deliverable") or {}).get("formats") or [])]
    if fmts and "step" not in fmts:
        out.append("job.deliverable.formats=%s 不含 step：\n"
                   "      SLDASM 只有 SolidWorks 能开，STL 是三角网格改不动尺寸；\n"
                   "      交付必须是可编辑的 STEP 装配体（含零件树）。" % fmts)
    return out


def semantic_checks(contract: dict, errors: list, forbidden: list):
    # 1) 未知值表达
    params = contract.get("parameters") or {}
    for name, p in params.items():
        if not isinstance(p, dict):
            continue
        has_value = p.get("value", "MISSING") is not None and p.get("value", "MISSING") != "MISSING"
        status = p.get("status")
        if not has_value and status != "unknown":
            forbidden.append("parameters.%s: value 为 null 但未标注 status: unknown" % name)
        if has_value and status == "unknown":
            forbidden.append("parameters.%s: 有具体数值却标注 status: unknown" % name)
        if has_value and not isinstance(p.get("value"), (int, float)):
            errors.append("parameters.%s: value 必须是数值或 null" % name)

    # 2) 硬锁完整性 + 公差非负
    for i, lock in enumerate(contract.get("geometry", {}).get("hard_locks") or []):
        if not isinstance(lock, dict):
            continue
        for f in ("nominal", "tolerance", "unit"):
            if f not in lock:
                errors.append("geometry.hard_locks[%d]: 缺少 %s" % (i, f))
        if isinstance(lock.get("tolerance"), (int, float)) and lock["tolerance"] < 0:
            errors.append("geometry.hard_locks[%d]: tolerance 不能为负" % i)
        # unit 此前是哑字段（schema 放行但无人读）。本技能全程 mm，
        # 写了别的单位不会被换算、只会静默按 mm 处理 → 直接拦。
        u = lock.get("unit")
        if u is not None and str(u).strip().lower() not in ("mm", "毫米"):
            errors.append("geometry.hard_locks[%d]: unit 必须是 mm（本技能全程 mm，"
                          "不做单位换算），当前 %r" % (i, u))

    # 3) 锚点坐标必须是三元
    for i, anc in enumerate(contract.get("geometry", {}).get("anchors") or []):
        if not isinstance(anc, dict):
            continue
        at = anc.get("at")
        if at is not None and (not isinstance(at, list) or len(at) != 3):
            errors.append("geometry.anchors[%d].at: 必须是 [x, y, z] 三元数组" % i)

    # 4) 基座必须在源文件清单里且 role=base
    src = contract.get("source", {})
    files = src.get("files") or []
    base = contract.get("assembly", {}).get("base_component")
    if base:
        hit = [f for f in files if isinstance(f, dict) and f.get("path") == base]
        if not hit:
            errors.append("assembly.base_component: %r 不在 source.files 中" % base)
        elif hit[0].get("role") != "base":
            errors.append("source.files[%r].role: 基座必须为 base" % base)

    # 5) 配合引用的组件必须已定义
    names = {c.get("name") for c in (contract.get("assembly", {}).get("components") or [])
             if isinstance(c, dict)}
    base_stem = os.path.splitext(base)[0] if base else None
    for i, mate in enumerate(contract.get("assembly", {}).get("mates") or []):
        if not isinstance(mate, dict):
            continue
        between = mate.get("between") or []
        if isinstance(between, list) and len(between) != 2:
            errors.append("assembly.mates[%d].between: 必须是两个组件名" % i)
        for who in between:
            if who not in names and who != base_stem:
                errors.append("assembly.mates[%d]: 引用了未定义组件 %r" % (i, who))
        if mate.get("type") == "distance" and mate.get("value") is None:
            errors.append("assembly.mates[%d]: distance 配合必须给 value" % i)

    # 6) v1.6.3：依赖 VBA 宏的两项已随宏链路移除。合同里出现即拒绝，
    #    而不是运行时静默忽略 —— 静默忽略会让用户以为"爆炸视图做了"。
    acc = contract.get("acceptance") or {}
    if (acc.get("exploded_view") or {}).get("steps"):
        errors.append(
            "acceptance.exploded_view: 本技能已移除爆炸视图（实现依赖 VBA 宏，"
            "而本机 RunMacro 恒 False）。请删除该段；需要爆炸图请在 SolidWorks "
            "界面手工创建。")
    if (acc.get("visual") or {}).get("views"):
        errors.append(
            "acceptance.visual: 本技能已移除多视图预览（依赖宏截图）。请删除该段。")



# --------------------------------------------------------------------------
# 装配可装配性 lint（v1.5.0）
#
# 这些判据全部来自四连杆真机事故，每一条都对应一次"门禁全绿但件是错的"：
#   · mates 为空 → 8 个自由浮动刚体，几何对、约束零（PASSED 是假的）
#   · CYL:<半径> 不带坐标 → 一根杆两个同直径孔，选择器只按半径选第一个命中的面
#   · 杆-杆只共轴、无轴向定位 → 沿销轴能滑动，每次重解塌到另一个构型
#   · 销轴无轴向定位 → 光杆销在 0.5mm 间隙配合下会自己滑出
#   · freeze_during_mates=false → 配合期组件绕自身轴自由转动，后续按世界坐标
#     寻址全部落空（CYL_NEAR_MISS best=34.642mm）
# 硬错误只留"必然做错"的；其余给 warning，不阻断但必须显示。
# --------------------------------------------------------------------------
CYL_LINT_RE = re.compile(r"^CYL:\s*([\d.]+)\s*(@|$)", re.I)


def assembly_lint(contract, errors, warnings):
    asm = contract.get("assembly") or {}
    comps = [c for c in (asm.get("components") or []) if isinstance(c, dict)]
    mates = [m for m in (asm.get("mates") or []) if isinstance(m, dict)]
    base = asm.get("base_component")
    base_stem = os.path.splitext(base)[0] if base else None
    all_names = {c.get("name") for c in comps} | ({base_stem} if base_stem else set())

    # L1 零配合（与 validate_assembly_tree 的硬门禁同源，这里只是提前到装配前）
    if len(comps) + 1 > 1 and not mates:
        errors.append(
            "assembly.mates: %d 个组件却没有任何配合 —— 变换矩阵只负责摆位、"
            "不产生约束，装配出来全是自由浮动刚体（SW 里带 (-) 标记）"
            % (len(comps) + 1))

    cyl_no_coord = {}      # component -> [radius...]
    cyl_all = {}           # component -> [radius...]
    axial_pair = set()     # 有 PLANE* 定位的组件对
    axial_comps = set()    # 参与过 PLANE* 定位的组件（轴向已被约束）
    concentric_pairs = set()
    for i, m in enumerate(mates):
        mtype = str(m.get("type") or "")
        between = tuple(m.get("between") or [])
        ents = [e for e in (m.get("entities") or []) if isinstance(e, dict)]
        # v1.8.2：轴向定位不再只看 coincident。B-SW5 之后面贴合一律用
        # `distance value: 0.02`（coincident 被判死），旧代码只认 coincident
        # → 凡是 distance 贴合的组件对都被误报"只有 concentric、没有轴向定位"。
        # 三轴平面（PLANEX/PLANEY/PLANEZ）一律算轴向定位。
        if mtype in ("coincident", "distance"):
            has_plane = any(str(e.get("entity") or "").upper().startswith("PLANE")
                            and ":" in str(e.get("entity") or "")
                            for e in ents)
            if has_plane:
                if len(between) == 2:
                    axial_pair.add(tuple(sorted(between)))
                # 单边有 PLANE* 就说明这些组件自身的轴向已被约束住
                # （销轴常通过"销↔机架底面"来定轴向，而不是与每根杆各来一条）
                axial_comps.update(e.get("component") for e in ents
                                   if isinstance(e, dict))
        if mtype == "concentric":
            if len(between) == 2:
                concentric_pairs.add(tuple(sorted(between)))
            if not m.get("align"):
                warnings.append(
                    "assembly.mates[%d] (%s): 未指定 align —— 默认 aligned 会强迫方向参考"
                    "对齐，在两孔同直径的杆件上容易翻转到对侧解，建议显式 align: closest"
                    % (i, "↔".join(between) or "?"))

        for e in ents:
            comp = str(e.get("component") or "")
            raw = str(e.get("entity") or "").strip()
            mm = CYL_LINT_RE.match(raw)
            if not mm:
                continue
            radius = float(mm.group(1))
            cyl_all.setdefault(comp, []).append(radius)
            if not mm.group(2):          # 没有 @ 坐标
                cyl_no_coord.setdefault(comp, []).append(radius)

    # L2 entity.component 必须是已定义组件（写错名字 = 静默选不中面）
    for i, m in enumerate(mates):
        for e in (m.get("entities") or []):
            if not isinstance(e, dict):
                continue
            comp = str(e.get("component") or "")
            if comp and comp not in all_names:
                errors.append("assembly.mates[%d].entities: 组件 %r 未在 components 中定义"
                              % (i, comp))

    # L3 半径寻址无坐标 → 双孔杆件必选错面
    for comp, radii in cyl_no_coord.items():
        same_r = [r for r in cyl_all.get(comp, []) if r in set(radii)]
        if len(same_r) >= 2:
            errors.append(
                "assembly.mates: 组件 %r 有 %d 处 φ%.2f 圆柱面却只用 'CYL:%.2f'（无 @x,y,z）"
                " 寻址 —— 选择器按半径取第一个命中面，双孔杆件必然选错端。"
                " 改用 'CYL:%.2f@x,y,z' 指定设计孔心"
                % (comp, len(same_r), radii[0], radii[0], radii[0]))

    # W1 杆-杆只共轴、无轴向定位 → 沿销轴可滑，重解会塌构型
    for pair in sorted(concentric_pairs - axial_pair):
        # 两端都还没有任何轴向定位才算风险；单端已由 PLANEZ 压住就不吵
        if any(c in axial_comps for c in pair):
            continue
        warnings.append(
            "assembly.mates: %s 之间只有 concentric、没有轴向(PLANEZ)定位 —— "
            "沿销轴方向自由滑动，求解器每次重解都可能塌到另一个合法构型"
            "（真机实测：连固定机架都会位移 12.7mm）。若为铰接副，请补层间 coincident"
            % " ↔ ".join(pair))

    # W2 销轴/轴类无轴向定位 → 会滑出
    for comp in all_names:
        if not comp or comp == base_stem:
            continue
        if comp not in cyl_all:
            continue
        if not any(comp in p for p in axial_pair):
            warnings.append(
                "assembly.mates: 组件 %r 参与了共轴配合但没有任何轴向(PLANEZ)定位 —— "
                "光杆销在间隙配合下会自己滑出，实物状态不成立" % comp)

    # W3 配合期未冻结
    if mates and not asm.get("freeze_during_mates", True):
        warnings.append(
            "assembly.freeze_during_mates=false: 配合期组件会绕自身轴自由转动，"
            "后续按世界坐标寻址的配合可能整片落空（真机：CYL_NEAR_MISS best=34.642mm）")

def source_checks(contract: dict, contract_dir: str, errors: list, missing: list):
    src = contract.get("source", {})
    base_dir = src.get("base_dir") or ""
    if not os.path.isabs(base_dir):
        base_dir = os.path.normpath(os.path.join(contract_dir, base_dir))

    if not os.path.isdir(base_dir):
        missing.append("source.base_dir 不存在: %s" % base_dir)
        return

    for f in src.get("files") or []:
        if not isinstance(f, dict) or not f.get("path"):
            continue
        p = f["path"]
        full = p if os.path.isabs(p) else os.path.normpath(os.path.join(base_dir, p))
        if not os.path.isfile(full):
            missing.append("源文件缺失: %s" % full)

    std = src.get("standard_library")
    if std:
        if not os.path.isabs(std):
            std = os.path.normpath(os.path.join(contract_dir, std))
        if not os.path.isdir(std):
            missing.append("standard_library 目录不存在或不可读: %s" % std)


# --------------------------------------------------------------------------
# 合同指纹
# --------------------------------------------------------------------------
def fingerprint(contract: dict) -> str:
    payload = {
        "job_id": contract.get("job", {}).get("id"),
        "source_files": sorted(
            (f.get("path"), f.get("role"))
            for f in (contract.get("source", {}).get("files") or [])
            if isinstance(f, dict)
        ),
        "hard_locks": contract.get("geometry", {}).get("hard_locks") or [],
        "assembly": contract.get("assembly", {}),
        "acceptance": contract.get("acceptance", {}),
    }
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def selftest() -> int:
    """正反用例：证明这道闸真能拦住问题（v1.14.0，2026-11-04）。

    为什么必须加：技能里 15 个门禁脚本只有 5 个有 selftest，
    包括本闸在内 8 道「能不能拦住错误」从未被证明过。
    本轮已经实测到一次「判据本身有洞」：freeze_acceptance 第一版
    只检查 dict 子项，把「段里全是标量」整个漏掉——它看起来在检查，
    其实放过了最该拦的那种。

    本自检覆盖本闸自己的 4 个新增判据（闸 125/126 等），
    用的是**最小可复现合同**，不依赖 SW、不依赖磁盘上的项目。
    """
    import tempfile
    ok = True
    tmp = tempfile.mkdtemp(prefix="contract_selftest_")

    def _write(name, data):
        import yaml
        p = os.path.join(tmp, name)
        with open(p, "w", encoding="utf-8") as fh:
            yaml.safe_dump(data, fh, allow_unicode=True, sort_keys=False)
        return p

    # ── 用例 1：配合覆盖率——有零件没进任何配合必须失败 ──
    c_orphan = {
        "job": {"id": "t", "name": "测试件", "deliverable": {"formats": ["step"]}},
        "assembly": {
            "components": [
                {"name": "A", "spec_source": {"kind": "standard", "ref": "x", "url": "http://x"},
                 "shape_source": {"kind": "derived_geometry", "derived_from": "x", "min_faces": 4}},
                {"name": "B", "spec_source": {"kind": "standard", "ref": "x", "url": "http://x"},
                 "shape_source": {"kind": "derived_geometry", "derived_from": "x", "min_faces": 4}},
            ],
            "mates": [],                     # B 完全没配合
        },
    }
    bad = mate_coverage_checks(c_orphan)
    if not any("悬空" in x for x in bad):
        sys.stderr.write("  selftest 反例1失败：无配合的零件没被检出\n")
        ok = False

    # ── 用例 2：配合覆盖率——全覆盖 + 轴向约束必须通过 ──
    # ★ v1.14.0 起闸 125 增加「轴向约束」判据：只给 concentric 已经不算合格
    #   （本轮实测 21 件里 19 件只剩 concentric，轴向全自由）。
    c_ok = {
        "assembly": {
            "components": [{"name": "A"}, {"name": "B"}],
            "mates": [
                {"type": "concentric", "between": ["A", "B"]},
                {"type": "distance", "between": ["A", "B"], "value": 0.5},
            ],
        },
    }
    if mate_coverage_checks(c_ok):
        sys.stderr.write("  selftest 正例2失败：全覆盖+轴向约束却报错\n")
        ok = False

    # ── 用例 2b：只有 concentric（无轴向约束）必须失败 ──
    c_slide = {
        "assembly": {
            "components": [{"name": "A"}, {"name": "B"}],
            "mates": [{"type": "concentric", "between": ["A", "B"]}],
        },
    }
    bad = mate_coverage_checks(c_slide)
    if not any("轴向自由滑动" in x for x in bad):
        sys.stderr.write("  selftest 反例2b失败：只有 concentric 没被判轴向自由\n")
        ok = False

    # ── 用例 2c：显式声明允许滑动后应通过 ──
    c_allow = {
        "assembly": {
            "components": [{"name": "A"}, {"name": "B"}],
            "mates": [{"type": "concentric", "between": ["A", "B"]}],
            "mates_allow_slide": [{"name": "A"},
                                  {"name": "B", "reason": "铰接副"}],
        },
    }
    if mate_coverage_checks(c_allow):
        sys.stderr.write("  selftest 正例2c失败：显式允许滑动却报错\n")
        ok = False

    # ── 用例 3：路径连续性——相邻两环没配合必须失败 ──
    c_gap = {
        "geometry": {"flow_path": ["A", "B", "C"]},
        "assembly": {
            "components": [{"name": "A"}, {"name": "B"}, {"name": "C"}],
            "mates": [{"type": "concentric", "between": ["A", "B"]}],   # B-C 缺
        },
    }
    bad = path_continuity_checks(c_gap)
    if not any("没有直接配合" in x for x in bad):
        sys.stderr.write("  selftest 反例3失败：路径断口没被检出\n")
        ok = False

    # ── 用例 4：路径连续性——bbox 相距过远必须失败（模拟 423mm 大断口）──
    c_far = {
        "geometry": {"flow_path": ["A", "B"], "flow_gap_tol_mm": 5.0},
        "assembly": {
            "components": [
                {"name": "A", "bbox": [0, 0, 0, 100, 100, 100]},
                {"name": "B", "bbox": [523, 0, 0, 623, 100, 100]},   # X 相距 423mm
            ],
            "mates": [{"type": "concentric", "between": ["A", "B"]}],
        },
    }
    bad = path_continuity_checks(c_far)
    if not any("疑似断口" in x for x in bad):
        sys.stderr.write("  selftest 反例4失败：包围盒 423mm 断口没被检出\n")
        ok = False

    # ── 用例 5：路径连续性——首尾相接必须通过 ──
    c_touch = {
        "geometry": {"flow_path": ["A", "B"], "flow_gap_tol_mm": 5.0},
        "assembly": {
            "components": [
                {"name": "A", "bbox": [0, 0, 0, 100, 100, 100]},
                {"name": "B", "bbox": [100, 0, 0, 200, 100, 100]},   # 首尾相接
            ],
            "mates": [{"type": "concentric", "between": ["A", "B"]}],
        },
    }
    if path_continuity_checks(c_touch):
        sys.stderr.write("  selftest 正例5失败：首尾相接却报断口\n")
        ok = False

    # ── 用例 6：没声明 flow_path 时不该误判 ──
    if path_continuity_checks({"assembly": {"components": [{"name": "A"}]}}):
        sys.stderr.write("  selftest 正例6失败：未声明 flow_path 却报错\n")
        ok = False

    # ── 教材方法论四闸（v1.18.0）：证明它们能拦住茶汤装置的三类错误 ──
    def _asm(components, **kw):
        a = {"base_component": "基座", "components": components}
        a.update(kw)
        return {"job": {"assembly_method": kw.pop("_job_method", "bottom_up")},
                "assembly": a}

    # 用例 7（反例）：没声明装配方法 → 闸127必须失败
    if not method_checks({"job": {}, "assembly": {}}):
        sys.stderr.write("  selftest 反例7失败：未声明 method 没被检出\n")
        ok = False

    # 用例 8（反例）：声明 layout_sketch 却没骨架 → 闸127必须失败
    c8 = {"job": {"assembly_method": "layout_sketch"},
          "assembly": {"method": "layout_sketch", "layout": {"axes": []}}}
    if not method_checks(c8):
        sys.stderr.write("  selftest 反例8失败：空骨架没被检出\n")
        ok = False

    # 用例 9（反例）：每对接口只 1 条配合（茶汤装置 19:1 的形状）→ 闸128
    c9 = {"assembly": {
        "base_component": "基座",
        "components": [{"name": "A"}, {"name": "B"}],
        "interface_plan": [
            {"id": "IF1", "between": ["A", "B"],
             "mates": [{"type": "concentric"}]}]}}
    if not any("条配合" in x for x in interface_plan_checks(c9)):
        sys.stderr.write("  selftest 反例9失败：单条配合接口没被检出\n")
        ok = False

    # 用例 10（反例）：无孔件用 concentric → 闸128（教材技术要点）
    c10 = {"assembly": {
        "base_component": "基座",
        "components": [{"name": "A"}, {"name": "B"}],
        "interface_plan": [
            {"id": "IF1", "between": ["A", "B"], "has_hole": False,
             "mates": [{"type": "concentric"}, {"type": "coincident"}]}]}}
    if not any("无孔" in x for x in interface_plan_checks(c10)):
        sys.stderr.write("  selftest 反例10失败：无孔件用 concentric 没被检出\n")
        ok = False

    # 用例 11（正例）：合法的两条配合接口必须放行
    c11 = {"assembly": {
        "base_component": "基座",
        "components": [{"name": "A"}, {"name": "B"}],
        "interface_plan": [
            {"id": "IF1", "between": ["A", "B"], "has_hole": True,
             "mates": [{"type": "concentric"}, {"type": "coincident"}]}]}}
    if interface_plan_checks(c11):
        sys.stderr.write("  selftest 正例11失败：合法接口被误判\n")
        ok = False

    # 用例 12（反例）：转动件写 target_removed=6（应 5）→ 闸129
    c12 = {"assembly": {
        "base_component": "基座",
        "components": [{"name": "轴"}],
        "dof_plan": [{"component": "轴", "motion_class": "revolute",
                      "target_removed": 6}]}}
    if not dof_plan_checks(c12):
        sys.stderr.write("  selftest 反例12失败：自由度数不匹配没被检出\n")
        ok = False

    # 用例 13（反例）：8 件全平铺 → 闸130
    c13 = {"assembly": {
        "base_component": "基座",
        "components": [{"name": "P%d" % i} for i in range(7)],
        "subassemblies": [{"name": "top", "members": []}]}}
    if not subassembly_checks(c13):
        sys.stderr.write("  selftest 反例13失败：大装配全平铺没被检出\n")
        ok = False

    # 用例 14（正例）：分子装配、成员齐全 → 闸130放行
    names = ["P%d" % i for i in range(7)]
    c14 = {"assembly": {
        "base_component": "基座",
        "components": [{"name": n} for n in names],
        "subassemblies": [
            {"name": "M1", "members": names[:4]},
            {"name": "M2", "members": names[4:] + ["基座"]}]}}
    if subassembly_checks(c14):
        sys.stderr.write("  selftest 正例14失败：合法分层被误判\n")
        ok = False

    # 用例 15（正例）：motion_after 只约束接口的从动件（第二件），
    # 主动件/固定座不该被要求同运动类别。回归锁定 2026-11-04 修过的 bug。
    c15 = {"assembly": {
        "base_component": "基座",
        "components": [{"name": "轴"}, {"name": "轴承座"}],
        "interface_plan": [{
            "id": "IF1", "between": ["轴承座", "轴"],
            "motion_after": "revolute",
            "mates": [{"type": "concentric"}, {"type": "coincident"}]}],
        "dof_plan": [
            {"component": "轴承座", "motion_class": "fixed",
             "target_removed": 6},
            {"component": "轴", "motion_class": "revolute",
             "target_removed": 5}]}}
    if dof_plan_checks(c15):
        sys.stderr.write("  selftest 正例15失败：motion_after 误约束了固定件\n")
        ok = False

    if ok:
        sys.stdout.write("CONTRACT_SELFTEST_OK (6 正例 + 8 反例)\n")
        return EXIT_VALID
    sys.stdout.write("CONTRACT_SELFTEST_FAILED\n")
    return 1


def main(argv: list) -> int:
    if argv and "--selftest" in argv:
        return selftest()
    if not argv:
        sys.stderr.write("用法: validate_contract.py <cad_job.yaml> "
                         "[--fingerprint-out <path>] [--skip-source-check]\n"
                         "      validate_contract.py --selftest\n")
        return EXIT_CLI_USAGE

    contract_path = argv[0]
    fp_out = None
    skip_source = False
    i = 1
    while i < len(argv):
        if argv[i] == "--fingerprint-out" and i + 1 < len(argv):
            fp_out = argv[i + 1]
            i += 2
        elif argv[i] == "--skip-source-check":
            skip_source = True
            i += 1
        else:
            sys.stderr.write("未知参数: %s\n" % argv[i])
            return EXIT_SCHEMA_INVALID

    if not os.path.isfile(contract_path):
        fail("CONTRACT_SCHEMA_INVALID", EXIT_SCHEMA_INVALID,
             "合同文件不存在: %s" % contract_path)

    contract = load_yaml(contract_path)

    errors: list = []
    walk(SCHEMA, contract, "contract", errors)

    forbidden: list = []
    semantic_checks(contract, errors, forbidden)

    warnings: list = []
    assembly_lint(contract, errors, warnings)

    if forbidden:
        for line in forbidden:
            sys.stderr.write("  - %s\n" % line)
        fail("CONTRACT_UNKNOWN_VALUE_FORBIDDEN", EXIT_UNKNOWN_VALUE_FORBIDDEN,
             "共 %d 处未知值表达违规" % len(forbidden))

    ev_bad = evidence_checks(contract)
    if ev_bad:
        for line in ev_bad:
            sys.stderr.write("  - %s\n" % line)
        fail("CONTRACT_EVIDENCE_MISSING", EXIT_EVIDENCE_MISSING,
             "结构取证不完整：本技能曾把轴承画成两个悬空光环并通过全部门禁，"
             "取证是唯一能拦住这类错误的闸")

    spec_bad = spec_source_checks(contract)
    if spec_bad:
        for line in spec_bad:
            sys.stderr.write("  - %s\n" % line)
        fail("CONTRACT_SPEC_UNSOURCED", EXIT_SPEC_UNSOURCED,
             "有零件的形状/尺寸没有检索来源：每个零件建模前都必须联网查真实规格，"
             "不许用拍脑袋的整数值（本技能曾据此画出装不进 ATX 主板的机箱）")

    shape_bad = shape_source_checks(contract)
    if shape_bad:
        for line in shape_bad:
            sys.stderr.write("  - %s\n" % line)
        fail("CONTRACT_SHAPE_UNSOURCED", EXIT_SHAPE_UNSOURCED,
             "有零件的尺寸查了真实规格、形状却没走取形通道（或通道证据为空）：\n"
             "尺寸真不等于形状真——本技能曾据此画出「每个零件都是长方体」的机箱"
             "（主板/电源/散热器全方块，七道门禁与 spec 闸全绿）")

    probe_bad = shape_probe_checks(contract)
    if probe_bad:
        for line in probe_bad:
            sys.stderr.write("  - %s\n" % line)
        fail("CONTRACT_SHAPE_FALLBACK_UNPROVEN", EXIT_SHAPE_FALLBACK_UNPROVEN,
             "有真实硬件「写了一句理由」就降级成近似几何，但没有逐通道查无取证：\n"
             "fallback_reason 不是免责声明，是检索结论——结论要有检索记录撑着。\n"
             "本技能实测教训：写了「无原型可锻造」，其实原型只是还没写；"
             "T0 库里那个「散热器」是水冷冷排，品类都不对")

    audit_bad = shape_audit_checks(contract)
    if audit_bad:
        for line in audit_bad:
            sys.stderr.write("  - %s\n" % line)
        fail("CONTRACT_SHAPE_AUDIT_MISSING", EXIT_SHAPE_AUDIT_MISSING,
             "建模前没有先把零件全量盘一遍（真硬件 / 本案设计件 逐件判定）：\n"
             "逐件声明 shape_source 不等于盘过——边做边定，永远能凑出看起来完整的合同。\n"
             "本技能实测教训：先补了三个好做的原型，散热器/显卡留到后面写 fallback 兜底，"
             "工序反了")

    env_bad = envelope_checks(contract)
    if env_bad:
        for line in env_bad:
            sys.stderr.write("  - %s\n" % line)
        fail("CONTRACT_ENVELOPE_UNDECLARED", EXIT_ENVELOPE_UNDECLARED,
             "整机包络/必装项没声明清楚：装配可以自洽却根本不成立（本技能曾据此"
             "画出装不进 ATX 主板、零件表里没有显卡的机箱）")

    dl_bad = deliverable_checks(contract)
    if dl_bad:
        for line in dl_bad:
            sys.stderr.write("  - %s\n" % line)
        fail("CONTRACT_DELIVERABLE_UNDECLARED", EXIT_DELIVERABLE_UNDECLARED,
             "交付物没声明清楚：合同必须写 job.name（产品中文名）并以可编辑的 "
             "STEP 装配体交付（SLDASM 只有 SW 能开、STL 改不动尺寸）")

    # ── 闸 125：配合覆盖率（v1.13.0）──
    mate_bad = mate_coverage_checks(contract)
    if mate_bad:
        for line in mate_bad:
            sys.stderr.write("  - %s\n" % line)
        fail("CONTRACT_MATE_COVERAGE", EXIT_MATE_COVERAGE,
             "有零件悬空：七道门禁全绿也证明不了「零件被约束住了」。"
             "本技能实测教训（2026-11-04）：20 个组件只写 4 条配合，"
             "13 个零件完全没进任何配合，全靠 origin 硬摆位——用户一眼看出"
             "「很多部件都是悬空的」。每个零件至少要和相邻件建一条配合。")

    # ── 闸 126：物料路径连续性（v1.13.0）──
    path_bad = path_continuity_checks(contract)
    if path_bad:
        for line in path_bad:
            sys.stderr.write("  - %s\n" % line)
        fail("CONTRACT_PATH_CONTINUITY", EXIT_PATH_CONTINUITY,
             "物料路径上有断口：宣布交付前必须确认「管道真的连得上」。"
             "本技能实测教训（2026-11-04）：路径上有 423mm 与 519mm 两处大断口，"
             "设备根本连不起来，而当时七门禁全绿、STEP 已交付。")

    # ── 闸 127~130：教材方法论四闸（v1.18.0）──
    # 清华社《SolidWorks 2021》第5章：装配方法、接口计划、自由度规划、
    # 子装配划分。四者必须在 W3 取形之前定好（教材 5.1.2/5.1.3/5.2/5.3）。
    textbook_gates = [
        ("CONTRACT_ASSEMBLY_METHOD", EXIT_ASSEMBLY_METHOD,
         method_checks(contract),
         "装配方法是设计前决策，必须在 W0/W2 声明；"
         "layout_sketch 还必须写出顶层布局骨架"),
        ("CONTRACT_INTERFACE_PLAN", EXIT_INTERFACE_PLAN,
         interface_plan_checks(contract),
         "教材 5.2 台虎钳案例：每对接口 2 条配合（同轴心+重合/距离），"
         "有孔件才许 concentric，无孔件不许"),
        ("CONTRACT_DOF_PLAN", EXIT_DOF_PLAN,
         dof_plan_checks(contract),
         "教材 5.1.2：每零件 6 自由度，固定消6/转动消5/滑动消4，"
         "dof_plan 与 interface_plan.motion_after 必须自洽"),
        ("CONTRACT_SUBASSEMBLY", EXIT_SUBASSEMBLY,
         subassembly_checks(contract),
         "教材 5.2：大装配按功能模块分子装配再插总装，不许全平铺"),
    ]
    for code, ec, bad, why in textbook_gates:
        if bad:
            for line in bad:
                sys.stderr.write("  - %s\n" % line)
            fail(code, ec, why)

    if errors:
        for line in errors:
            sys.stderr.write("  - %s\n" % line)
        fail("CONTRACT_SCHEMA_INVALID", EXIT_SCHEMA_INVALID,
             "共 %d 处 schema 违规" % len(errors))

    missing: list = []
    if not skip_source:
        source_checks(contract, os.path.dirname(os.path.abspath(contract_path)),
                      errors, missing)
    if missing:
        for line in missing:
            sys.stderr.write("  - %s\n" % line)
        fail("CONTRACT_SOURCE_MISSING", EXIT_SOURCE_MISSING,
             "共 %d 处源文件问题" % len(missing))

    if warnings:
        for line in warnings:
            sys.stdout.write("WARN  %s\n" % line)

    fp = fingerprint(contract)
    out = fp_out or os.path.join(os.path.dirname(os.path.abspath(contract_path)),
                                 "contract_fingerprint.json")
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump({"contract_fingerprint": fp,
                   "job_id": contract.get("job", {}).get("id"),
                   "source": os.path.abspath(contract_path)},
                  fh, ensure_ascii=False, indent=2)

    sys.stdout.write("CONTRACT_VALID %s\n" % fp)
    return EXIT_VALID


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
