# -*- coding: utf-8 -*-
"""不用宏，原生 COM 建装配体。

输入是 `vba_recipe.json`（和宏路径同一份中间产物），输出是装配体 + 与宏**完全
相同词汇**的 `logs/vba_exec.log`，下游门禁（树校验 / 干涉 / 报告聚合）不用改。

## 为什么需要这条路径

2026-10-23 真机确认本机 SW 宏引擎整段失效：任意 `.swb` 的 `RunMacro` 恒 False、
日志零字，而 COM 全部正常。本脚本用 comtypes 直接调 `IAssemblyDoc`，等价复现宏：

    新建装配体 → 插基座 → 逐个插组件并精确摆位 → 冻结 → 加配合 → 解冻
    → 重建 → 保存

## 与宏路径的关键差异（都是真机钉出来的）

1. **组件句柄一律来自插入返回值**，不用 `IGetComponents` 枚举——真机上它
   **忽略下标**，连取 1..8 全返同一个组件，继续取还会把服务端打崩。需要按名字
   找组件时用 `GetComponentByName`，需要整表时用 `sw_native.components()`
   （特征树遍历）。
2. **插组件前先 `OpenDoc6` 打开零件、并确保装配体是活动文档**，否则
   `AddComponent5` 静默返回 None。
3. **摆位后立刻落盘一次**：配合阶段 SW 有崩过的记录（heap corruption），
   存过一次至少不丢已完成的部分。
4. 保存看文件是否存在，新建文档看 `GetType()`——不信 API 返回值。
5. **`AddMate5` 只看当前选中集**：调之前必须核 `SelectionManager` 的选中数
   等于挑中的实体数，否则等于白调（旧版 16 条配合就是这样静默全灭的）。
   `swAddMateError_NoError = 1`，不是 0。

## 用法

    python scripts/build_assembly.py C:/cad/run/fourbar_v6/vba_recipe.json

    python scripts/build_assembly.py --selftest      # 不连 SW
"""

from __future__ import annotations

import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import sw_native as N

# 退出码：80-89 号段归本脚本
EXIT_OK = 0
EXIT_CONNECT_FAILED = 80
EXIT_NEWDOC_FAILED = 81
EXIT_COMPONENT_FAILED = 82
EXIT_PLACEMENT_FAILED = 83
EXIT_MATE_FAILED = 84
EXIT_SAVE_FAILED = 85
EXIT_RECIPE_INVALID = 86
EXIT_HOST_CRASHED = 87

# 本构建器实现的配合类型（v1.6.11 显式声明）。
# ★ 表外类型一律判死，**不许静默回落 coincident**。历史版本用
#   .get(type, MATE_COINCIDENT)：合同写 lock/tangent/angle/gear，实际建了
#   重合配合，而日志打印的是合同里的类型 —— 配合数照绿、机构行为全错，
#   且从日志里看不出任何异常。schema / compile_ir / validate_recipe 三层放行
#   9 种类型是给通用配方格式留的空间；本引擎只实现 4 种，其余必须在构建前
#   显式死亡。这是技能自己的规矩：拒绝而不是静默忽略。
MATE_TYPES = {
    "concentric": N.MATE_CONCENTRIC,
    "distance": N.MATE_DISTANCE,
    "perpendicular": N.MATE_PERPENDICULAR,
    "parallel": N.MATE_PARALLEL,
}


def resolve_mate_type(mtype):
    """配合类型 -> swAddMateType_e 常量；表外返回 None（调用方必须判死）。"""
    return MATE_TYPES.get(str(mtype))


class Log:
    """与宏同格式。同时写文件与 stdout。"""

    def __init__(self, path: str | None):
        self.path = path
        self.lines = []
        if path:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("NATIVE_BUILD engine=comtypes-no-macro\n")

    def __call__(self, msg: str):
        line = str(msg)
        self.lines.append(line)
        print(line, flush=True)
        if self.path:
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")


CYL_KINDS = ("CYL", "CYLX", "CYLY", "CYLZ")
PLANE_KINDS = ("PLANEX", "PLANEY", "PLANEZ")


def split_kind_axis(kind: str):
    """`PLANEX` → ('PLANE','X')；`CYL` → ('CYL', None)；`CYLZ` → ('CYL','Z')。

    不带轴后缀的 `CYL` 是 v1.8.2 之前的旧写法（隐含竖直孔），保持不限轴
    以兼容历史合同。
    """
    k = (kind or "").upper()
    if k in ("CYL", "PLANE"):
        return k, None
    if k in CYL_KINDS[1:]:
        return "CYL", k[-1]
    if k in PLANE_KINDS:
        return "PLANE", k[-1]
    return k, None


def parse_entity(text: str):
    """实体地址 → (kind, value, world)；非法返回 None。

    v1.8.2 起支持三轴：
      `CYL:4.25@0,0,4`   竖直孔（旧写法，不限轴）
      `CYLX:4.25@0,0,4`  **轴向 X** 的圆柱面（卧式轴孔）
      `CYLY:...` / `CYLZ:...`
      `PLANEX:-105` / `PLANEY:430` / `PLANEZ:450`  法向为该轴、定位值 = value

    没有这三个轴，立式塔一律装不起来：主板/侧板是竖直面（法向 X），
    前后板法向 Y，只有顶底板法向 Z。
    """
    s = (text or "").strip()
    if s.startswith("CYL") and ":" in s:
        kind, _, rest = s.partition(":")
        kind = kind.upper()
        if kind not in CYL_KINDS:
            return None
        if "@" not in rest:
            return None
        r_s, _, xyz = rest.partition("@")
        try:
            r = float(r_s)
            p = [float(v) for v in xyz.split(",")]
        except ValueError:
            return None
        if len(p) != 3:
            return None
        return (kind, r, tuple(p))
    if s.startswith("PLANE") and ":" in s:
        kind, _, v = s.partition(":")
        kind = kind.upper()
        if kind not in PLANE_KINDS:
            return None
        try:
            return (kind, float(v), None)
        except ValueError:
            return None
    return None


def entity_part_anchor(comp, spec):
    """把实体声明的**世界**坐标换算成**零件**坐标，插入后立刻算。

    之后配合阶段再用当前位姿算回世界坐标，组件被前序配合拖走也追得上。
    返回 (kind, value, part_pt_m) / None。
    """
    parsed = parse_entity(spec.get("entity", ""))
    if parsed is None or comp is None:
        return None
    a = N.comp_total(comp)
    if not a:
        return None
    kind, val, world = parsed
    base, axis = split_kind_axis(kind)
    if base == "CYL":
        return (kind, val, N.to_part_mm(a, world))
    # 平面：取该轴上的定位点（另两轴给 0），再换算到零件坐标
    pt = [0.0, 0.0, 0.0]
    pt["XYZ".index(axis or "Z")] = val
    return (kind, val, N.to_part_mm(a, tuple(pt)))


def _stem(name: str) -> str:
    """剥掉实例序号后缀：滚珠-3 / 滚珠_3 -> 滚珠。"""
    return re.sub(r"[-_]\d+$", "", name or "")


def resolve_comp(handles, cname):
    """按配方里的组件基名取句柄。

    ★ 基名匹配必须把 `-N` / `_N` 实例后缀**两头都剥掉**：配方里多数量组件
      的 label 是 滚珠_1..滚珠_8（generate_recipe 的命名），而配合实体按
      合同组件名引用（滚珠）。只剥一种后缀 → 按基名引用的配合全部解析不到，
      报「组件句柄缺失（插入阶段未拿到）」——纯属误导，句柄一直都在
      （v1.6.11 修复）。精确名优先；基名引用取第一个实例。
    """
    if not cname:
        return None
    comp = handles.get(cname)
    if comp is not None:
        return comp
    want = _stem(cname)
    for k, v in handles.items():
        if _stem(k) == want:
            return v
    return None


def _live_pick(asm, comp, want_r, axis, log=None):
    """实时扫描该组件**当前**的圆柱面，按半径+轴向挑最匹配的。

    v1.9.2（2026-11-03）：配合之间**有顺序依赖**——
      前面建立的配合会移动零件，后面配合拿着的「实测坐标」立刻过期。
      实测：一次性写全部配合时，best 偏差 4.5~27.5mm，24 条里 12 条失败。
    修法：坐标寻址失败时退回「按半径+轴向实时扫描」——
      不依赖任何绝对坐标，只要求这个零件上存在该规格的孔/轴。
    这才是 SW 原生配合的本意（配合绑定**面**，不是坐标）。
    """
    best = None
    try:
        cands = list(N.cylinders(comp, want_r, 0.6, axis=axis))
    except Exception:
        return None, None
    for face, r, w in cands:
        dr = abs(r - want_r)
        if best is None or dr < best[0]:
            best = (dr, face, r, w)
    if best is None:
        return None, None
    dr, face, r, w = best
    if log is not None:
        log("LIVE_PICK: r=%.2f (需 %.2f, 差 %.3f) axis=%s"
            % (r, want_r, dr, axis or "不限"))
    return face, (r, w)


def select_entity_for_mate(asm, comp, spec, anchor, log, tol_cyl, tol_plane):
    parsed = parse_entity(spec.get("entity", ""))
    base = spec.get("component", "")
    if parsed is None:
        return False, "无法解析的实体声明 %r" % spec.get("entity"), []
    if comp is None:
        return False, "组件句柄缺失（插入阶段未拿到）", []

    kind, val, _ = parsed
    base_k, axis = split_kind_axis(kind)
    # 有锚点就用当前位姿重投影，否则退回静态世界坐标
    a = N.comp_total(comp)
    if anchor is not None and a:
        kind, val, part_pt = anchor
        world = N.to_world_mm(a, part_pt)
    else:
        world = parsed[2]

    if base_k == "CYL":
        ok, best, cands = N.pick_cyl_near_comp(asm, comp, val, world,
                                               tol_mm=tol_cyl, axis=axis)
        if ok:
            log("CYL_NEAR_HIT: %s %s r=%s d=%.3fmm at=%s" % (
                base, kind, val, best, ",".join("%.2f" % v for v in world)))
            return True, "%s d=%.3fmm" % (kind, best), cands
        # ★ v1.9.2（2026-11-03）：坐标寻址失败 → 实时按半径+轴向重挑。
        #   配合之间有顺序依赖：前面建立的配合会移动零件，后面配合拿着的
        #   「实测坐标」立刻过期（实测偏差 4.5~27.5mm，24 条里 12 条失败）。
        #   退回"按规格实时扫描"不依赖任何绝对坐标，只要该零件上有这个孔/轴。
        face, info = _live_pick(asm, comp, val, axis, log=log)
        if face is not None and N.select_entity(asm, comp, face):
            r, w = info
            log("LIVE_HIT: %s %s r=%.2f at=%s（坐标失败后改按规格匹配）"
                % (base, kind, r, ",".join("%.2f" % v for v in w)))
            return True, "%s live r=%.2f" % (kind, r), []
        detail = ("最近 %.3fmm 超容差 %smm" % (best, tol_cyl)) if best is not None \
            else "该组件上没有半径 %s±0.6（轴 %s）的圆柱面" % (val, axis or "不限")
        log("CYL_NEAR_MISS: %s %s r=%s best=%s at=%s" % (
            base, kind, val, best, ",".join("%.2f" % v for v in world)))
        return False, detail, cands

    axis = axis or "Z"
    idx = "XYZ".index(axis)
    ok, best = N.pick_plane_at_comp(asm, comp, axis, world[idx], tol_mm=tol_plane)
    if ok:
        log("PLANE_HIT: %s %s=%.3f d=%.3fmm" % (base, axis.lower(), world[idx], best))
        return True, "%s d=%.3fmm" % (kind, best), []
    # ★ 平面同理：坐标失败 → 实时挑该轴上**面积最大/最靠近**的平面。
    #   配合顺序依赖会让静态坐标过期（实测 PLANE_MISS best=6.0/132.0）。
    try:
        pls = list(N.planes(comp, axis=axis))
    except Exception:
        pls = []
    if pls:
        pick = None
        for face, w, wa in pls:
            d = abs(w[idx] - world[idx])
            if pick is None or d < pick[0]:
                pick = (d, face, w)
        if pick is not None and N.select_entity(asm, comp, pick[1]):
            log("LIVE_PLANE_HIT: %s %s=%.3f（坐标 %.3f 差 %.3f，改按最近平面）"
                % (base, axis.lower(), pick[2][idx], world[idx], pick[0]))
            return True, "%s live plane d=%.3f" % (kind, pick[0]), []
    log("PLANE_MISS: %s %s=%.3f best=%s" % (base, axis.lower(), world[idx], best))
    return False, "%s=%.3f 附近找不到平面（最近差 %s）" % (axis.lower(), world[idx], best), []


def count_mates(doc) -> int:
    """数 MateGroup 下的配合特征。0 就是"配合根本没进装配体"。"""
    n = 0
    f = N._prop(doc, "FirstFeature")
    guard = 0
    while f is not None and guard < 600:
        guard += 1
        if N._prop(f, "GetTypeName2") == "MateGroup":
            child = N._prop(f, "GetFirstSubFeature")
            while child is not None and n < 400:
                n += 1
                child = N._prop(child, "GetNextSubFeature")
        f = N._prop(f, "GetNextFeature")
    return n


def verify_saved(sw, path, expect_components, expect_mates, log,
                 expect_base_label=None) -> bool:
    """**回读落盘文件**核对组件数与配合数，返回是否一致。

    ★ 这道门禁专治「日志说存好了、磁盘上是旧内容」（api_quirks §23）：
      `SaveAs3` 到已存在路径会静默失败，日志照样打 `ASSEMBLY_SAVED size=...`。
      真机上曾因此交付过一个 0 配合、基座未固定的半成品，而所有日志都是绿的。
      唯一可靠的判定是**重新打开那个文件数一遍**。

    ★★ 但不能对原路径 `OpenDoc6`：那个文档此刻就在内存里，SW 会把同一个
      in-memory 对象直接还给你（只是切了下窗口），一个字节都没从磁盘读。
      门禁如果写成那样，就变成"永远通过"——比没有门禁更坏。所以这里先
      **把落盘文件复制成另一个名字再打开**，路径不同 → 必然是真实磁盘读取。
    """
    import shutil

    probe = os.path.join(os.path.dirname(os.path.abspath(path)),
                         "_verify_copy.SLDASM")
    try:
        shutil.copyfile(path, probe)
    except Exception as exc:
        log("SAVED_VERIFY_FAILED copy: %s" % exc)
        return False

    try:
        sw.OpenDoc6(probe, 2, 1, "", 0, 0)
    except Exception as exc:
        log("SAVED_VERIFY_FAILED open: %s" % exc)
        return False

    doc = sw.IActiveDoc2
    ok = False
    try:
        if doc is None or doc.GetType() != 2:
            log("SAVED_VERIFY_FAILED 打开后不是装配体（type=%s）"
                % (doc.GetType() if doc is not None else None))
            return False
        asm = doc.QueryInterface(N.load_typelib().IAssemblyDoc)
        clist = N.components(asm, doc=doc)
        ncomp = len(clist)
        nmate = count_mates(doc)
        fixed = sum(1 for c in clist if N._prop(c, "IsFixed"))
        ok = (ncomp == expect_components and nmate == expect_mates and fixed == 1)
        log("SAVED_VERIFY comps=%d/%d mates=%d/%d fixed=%d/1 -> %s"
            % (ncomp, expect_components, nmate, expect_mates, fixed,
               "PASS" if ok else "MISMATCH"))
        if not ok:
            log("SAVED_VERIFY_DETAIL names=%s"
                % "|".join(str(N._prop(c, "Name2")) for c in clist))
    finally:
        # 关掉副本，别在会话里留文档（CloseDoc 按标题，副本未被改动不会弹框）
        try:
            sw.CloseDoc(N.doc_title(doc))
        except Exception:
            pass
        try:
            os.remove(probe)
        except Exception:
            pass
    return ok


def run(recipe_path, out_override, log_dir, template, freeze_override,
        tol_cyl=12.0, tol_plane=0.5) -> int:
    t0 = time.time()
    if not os.path.isfile(recipe_path):
        sys.stderr.write("ERROR 配方不存在：%s\n" % recipe_path)
        return EXIT_RECIPE_INVALID
    with open(recipe_path, encoding="utf-8") as fh:
        recipe = json.load(fh)

    run_dir = os.path.dirname(os.path.abspath(recipe_path))
    ldir = log_dir or os.path.join(run_dir, "logs")
    log = Log(os.path.join(ldir, "vba_exec.log"))

    out_path = out_override or recipe.get("output_path") or \
        os.path.join(run_dir, "assembly.SLDASM")

    base = recipe.get("base") or {}
    comps = recipe.get("components") or []
    mates = recipe.get("mates") or []
    if not base.get("path"):
        log("FATAL RECIPE_INVALID: base.path 缺失")
        return EXIT_RECIPE_INVALID
    base_label = os.path.splitext(os.path.basename(base.get("path") or ""))[0]

    # ---- 连接 ----
    try:
        sw, how = N.connect()
        try:
            rev = sw.RevisionNumber()
        except Exception:
            rev = "?"
        try:
            docs = sw.GetDocumentCount()
        except Exception:
            docs = "?"
        log("NATIVE_CONNECTED how=%s rev=%s docs=%s" % (how, rev, docs))
    except Exception as exc:
        log("FATAL NATIVE_CONNECT_FAILED: %s" % exc)
        return EXIT_CONNECT_FAILED

    # ---- 新建装配体 ----
    try:
        doc, asm = N.new_assembly(sw, template)
        log("ASM_CREATED title=%s template=%s"
            % (N.doc_title(doc), template or N.pick_template()))
    except Exception as exc:
        log("FATAL NEW_DOC_FAILED: %s" % exc)
        return EXIT_NEWDOC_FAILED

    handles = {}
    placements = []
    comp_failures = 0
    place_failures = 0

    def insert(label, spec):
        nonlocal comp_failures, place_failures
        path = spec.get("path") or ""
        if not os.path.isfile(path):
            log("COMPONENT_FILE_MISSING: %s" % path)
            comp_failures += 1
            return None
        comp, route = N.add_component(sw, asm, doc, path, spec.get("config") or "",
                                      log=log, label=label)
        if comp is None:
            log("ADD_COMPONENT_FAILED: %s（三级回退全部失败）" % path)
            comp_failures += 1
            return None
        if route != "direct":
            log("COMPONENT_ADDED_VIA: %s route=%s" % (label, route))

        name = ""
        try:
            name = str(comp.Name2)
        except Exception:
            pass
        log("COMPONENT_ADDED: %s -> %s" % (label, name))

        arr = N.matrix16(spec.get("rotation") or (0, 0, 0),
                         spec.get("origin") or (0, 0, 0))
        ok, detail = N.set_placement(sw, comp, arr, asm=asm, log=log)
        if ok:
            log("COMPONENT_POSITIONED: %s -><OK> %s" % (label, detail))
            pos = N.comp_pos_mm(comp) or (0, 0, 0)
            log("XFORM_OK name=%s total_mm=%s"
                % (name, ",".join("%.2f" % v for v in pos)))
        else:
            log("COMPONENT_POSITION_FAILED: %s (%s)" % (label, detail))
            place_failures += 1
        handles[label] = comp
        placements.append({"label": label, "name": name,
                           "want_mm": list(spec.get("origin") or (0, 0, 0)),
                           "rot": list(spec.get("rotation") or (0, 0, 0)),
                           "got_mm": [round(v, 3) for v in (N.comp_pos_mm(comp) or (0, 0, 0))],
                           "placement_ok": ok})
        return comp

    insert(base_label or "BASE", base)
    for c in comps:
        label = c.get("name") or os.path.splitext(os.path.basename(c.get("path", "")))[0]
        insert(label, c)

    N.resolve_lightweight(doc)
    log("REBUILD_AFTER_INSERT=%s" % N.rebuild(doc))

    # ---- 组件清单（供 validate_assembly_tree.py 读取）----
    bases = [N.comp_base(p["name"]) for p in placements if p["name"]]
    log("COMPONENT_COUNT=%d" % len(bases))
    log("COMPONENT_LIST=%s" % "|".join(bases))

    # ---- 先存一次盘：配合阶段 SW 有崩过的记录 ----
    # ★ 不能存到最终路径：SaveAs 一旦把文档路径设成 out_path，后面就再也没法
    #   覆盖它了（SaveAs3 到已存在/同路径必失败）。存到旁边，最终落盘才是一次
    #   干净的 SaveAs。
    early_path = os.path.join(ldir, "_early.SLDASM")
    saved_early = N.save_as(doc, early_path)
    log("ASSEMBLY_SAVED_EARLY path=%s ok=%s" % (early_path, saved_early))

    # ---- 冻结策略 ----
    # ★ 默认**只固定基座**。全量冻结（旧默认）会让每个组件先损失 6 个自由度，
    #   再叠 concentric(4 约束) + coincident(3 约束) 必然过定义——真机上 7 条
    #   concentric 全部报 OverDefinedAssembly，装配体是死的。防漂移改由
    #   「实体锚定到零件坐标」解决，不需要靠冻住来固化位姿。
    #   `--freeze-all` 保留旧行为，仅在调试寻址时用。
    freeze_mode = "base"
    if freeze_override is True:
        freeze_mode = "all"
    elif freeze_override is False:
        freeze_mode = "none"
    elif recipe.get("freeze_during_mates") is False:
        # 合同显式要求配合期不冻结（validate_contract 已就此告警：组件会绕
        # 自身轴自由转动）。CLI 优先，合同次之，构建器默认 base 兜底。
        # 历史版本配方不携带这个字段 → 合同写 false 只产一条 WARN、构建器
        # 行为照旧，半个哑字段（v1.6.11 接通）。
        freeze_mode = "none"
    log("FREEZE_MODE=%s" % freeze_mode)

    frozen = []
    to_fix = [base_label] if freeze_mode != "none" else []
    if freeze_mode == "all":
        to_fix = list(handles.keys())
    for label in to_fix:
        found, now = N.set_fixed_comp(asm, doc, handles.get(label), True)
        log("FIXSET: %s want=True now=%s found=%s" % (label, now, found))
        if found:
            frozen.append(label)

    # ---- 实体锚定：配方世界坐标 → 零件坐标（此刻位姿 = 插入位姿）----
    anchors = {}
    for m in mates:
        for spec in (m.get("entities") or [])[:2]:
            key = (m.get("label"), spec.get("component"), spec.get("entity"))
            comp = resolve_comp(handles, spec.get("component"))
            anchors[key] = entity_part_anchor(comp, spec)
    log("ENTITY_ANCHORS=%d/%d" % (
        sum(1 for v in anchors.values() if v is not None), len(anchors)))

    # ---- 配合 ----
    mate_ok, mate_fail = 0, 0
    mate_rows = []
    for m in mates:
        label = m.get("label") or "%s_%s_%s" % (m.get("type"), m.get("component_a"),
                                                m.get("component_b"))
        try:
            doc.ClearSelection2(True)
        except Exception as exc:
            log("FATAL HOST_LOST: ClearSelection2 %s" % exc)
            log("MATE_FAILURES=%d" % mate_fail)
            log("COMPONENT_FAILURES=%d" % comp_failures)
            log("NATIVE_ABORTED stage=mates")
            return EXIT_HOST_CRASHED

        picked, details = 0, []
        log("MATE_BEGIN: %s type=%s" % (label, m.get("type")))
        for spec in (m.get("entities") or [])[:2]:
            cname = spec.get("component")
            comp = resolve_comp(handles, cname)
            anchor = anchors.get((m.get("label"), cname, spec.get("entity")))
            ok, detail, cands = select_entity_for_mate(asm, comp, spec, anchor, log,
                                                       tol_cyl, tol_plane)
            details.append({"component": cname, "entity": spec.get("entity"),
                            "ok": ok, "detail": detail, "candidates": cands[:6]})
            if ok:
                picked += 1

        # 门禁：AddMate5 只看当前选中集，选中数不对就是白调（旧版因此静默失败）
        nsel = N.selected_count(doc)
        log("MATE_SELECTION: %s picked=%d nsel=%d" % (label, picked, nsel))
        if picked < 2 or nsel != picked:
            log("MATE_FAILED: %s (实体未选中，picked=%d 选中数=%d)"
                % (label, picked, nsel))
            mate_fail += 1
            mate_rows.append({"label": label, "ok": False,
                              "reason": "实体未选中 picked=%d nsel=%d" % (picked, nsel),
                              "entities": details})
            try:
                doc.ClearSelection2(True)
            except Exception:
                pass
            continue

        mtype = resolve_mate_type(m.get("type"))
        if mtype is None:
            # 表外类型显式死亡：不许偷偷建成 coincident（见 MATE_TYPES 注释）。
            # 日志打的必须是**实际要建的类型**，不是合同里写的类型。
            log("FATAL MATE_TYPE_UNSUPPORTED: %s type=%s（本构建器只实现 %s；"
                "其余类型必须显式失败，不得静默建成 coincident）"
                % (label, m.get("type"), "/".join(sorted(MATE_TYPES))))
            log("MATE_FAILURES=%d" % mate_fail)
            log("COMPONENT_FAILURES=%d" % comp_failures)
            log("NATIVE_ABORTED stage=mates")
            return EXIT_RECIPE_INVALID
        align = {"closest": N.MATE_ALIGN_CLOSEST,
                 "aligned": N.MATE_ALIGN_ALIGNED,
                 "anti_aligned": N.MATE_ALIGN_ANTI_ALIGNED}.get(
                     str(m.get("align") or "closest"), N.MATE_ALIGN_CLOSEST)
        dist_m = float(m.get("value") or 0.0) / 1000.0

        try:
            mate, err = N.add_mate(asm, mtype, align, dist_m,
                                   bool(m.get("lock_rotation")))
        except Exception as exc:
            log("MATE_FAILED: %s EXC %s" % (label, exc))
            mate, err = None, exc
        if mate is None:
            log("MATE_FAILED: %s %s" % (label, N.mate_err_name(err)))
            mate_fail += 1
            mate_rows.append({"label": label, "ok": False,
                              "reason": "AddMate5 返回 None %s"
                                        % N.mate_err_name(err),
                              "entities": details})
        else:
            log("MATE_OK: %s type=%s %s" % (label, m.get("type"),
                                            N.mate_err_name(err)))
            mate_ok += 1
            mate_rows.append({"label": label, "ok": True,
                              "err": N.mate_err_name(err), "entities": details})
        try:
            doc.ClearSelection2(True)
        except Exception:
            pass

    # ---- 解冻（基座保持固定）----
    for label in frozen:
        if label == base_label:
            continue
        found, now = N.set_fixed_comp(asm, doc, handles.get(label), False)
        log("FIXSET: %s want=False now=%s found=%s" % (label, now, found))

    log("REBUILD_AFTER_MATES=%s" % N.rebuild(doc))

    saved = N.save_as(doc, out_path)
    if saved:
        log("ASSEMBLY_SAVED path=%s size=%d dirty=%s"
            % (out_path, os.path.getsize(out_path), N.is_dirty(doc)))
    else:
        log("FATAL SAVE_FAILED path=%s dirty=%s（SaveAs 到同一路径会静默空操作，"
            "必须走 Save3）" % (out_path, N.is_dirty(doc)))

    log("MATE_FAILURES=%d" % mate_fail)
    log("COMPONENT_FAILURES=%d" % comp_failures)
    log("MATE_COUNT=%d" % (mate_ok + mate_fail))
    log("NATIVE_DONE elapsed=%.1fs" % (time.time() - t0))

    # ---- 终局门禁：回读落盘文件 ----
    verified = False
    if saved:
        try:
            verified = verify_saved(sw, out_path, len(placements), mate_ok, log, base_label)
        except Exception as exc:
            log("SAVED_VERIFY_FAILED %s" % exc)
        if not verified:
            log("FATAL SAVED_CONTENT_MISMATCH path=%s（磁盘内容与本次构建不符）"
                % out_path)

    summary = {
        "engine": "comtypes-no-macro",
        "recipe": recipe_path,
        "output": out_path,
        "elapsed_s": round(time.time() - t0, 1),
        "components_inserted": len(placements),
        "component_failures": comp_failures,
        "placement_failures": place_failures,
        "mates_ok": mate_ok,
        "mates_failed": mate_fail,
        "freeze_mode": freeze_mode,
        "saved": saved,
        "saved_verified": verified,
        "placements": placements,
        "mates": mate_rows,
    }
    # ★ 摘要跟**产物**走，不跟配方走：`--out` 指到别的运行目录时，把
    #   native_build.json 写进配方目录会覆盖上一轮的记录（真机踩过：
    #   v12 的摘要落进了 v6，v12 自己一个文件都没有）。
    rev_dir = os.path.join(os.path.dirname(os.path.abspath(out_path)), "review")
    os.makedirs(rev_dir, exist_ok=True)
    with open(os.path.join(rev_dir, "native_build.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)

    if comp_failures or place_failures:
        return EXIT_COMPONENT_FAILED if comp_failures else EXIT_PLACEMENT_FAILED
    if mate_fail:
        return EXIT_MATE_FAILED
    if not saved:
        return EXIT_SAVE_FAILED
    # ★ 落盘内容与本次构建不符 = 保存失败（磁盘上是旧/半成品文件）。
    #   这一条必须进退出码，否则又是个"只写日志的门禁"，下游照样当成功。
    if not verified:
        return EXIT_SAVE_FAILED
    return EXIT_OK


def selftest() -> int:
    fails = []

    def check(label, cond, extra=""):
        print(("  ✓ " if cond else "  ✗ ") + label + (("  " + extra) if extra else ""))
        if not cond:
            fails.append(label)

    print("[1] 实体声明解析")
    check("CYL:4.25@0,0,4", parse_entity("CYL:4.25@0,0,4") == ("CYL", 4.25, (0.0, 0.0, 4.0)))
    check("负坐标", parse_entity("CYL:4.0@-20,0,8") == ("CYL", 4.0, (-20.0, 0.0, 8.0)))
    check("PLANEZ:8", parse_entity("PLANEZ:8") == ("PLANEZ", 8.0, None))
    check("无 @ 判非法", parse_entity("CYL:no-at-sign") is None)
    check("空串判非法", parse_entity("") is None)
    check("4 个坐标判非法", parse_entity("CYL:4.25@0,0,4,1") is None)
    # v1.8.2 三轴寻址（立式塔前置条件）
    check("CYLX", parse_entity("CYLX:4.25@0,0,4") == ("CYLX", 4.25, (0.0, 0.0, 4.0)))
    check("CYLY", parse_entity("CYLY:60@-100,55,220") == ("CYLY", 60.0, (-100.0, 55.0, 220.0)))
    check("CYLZ", parse_entity("CYLZ:60@0,0,220") == ("CYLZ", 60.0, (0.0, 0.0, 220.0)))
    check("PLANEX 负值", parse_entity("PLANEX:-105") == ("PLANEX", -105.0, None))
    check("PLANEY", parse_entity("PLANEY:430") == ("PLANEY", 430.0, None))
    check("PLANE 无轴判非法", parse_entity("PLANE:8") is None)
    check("CYLW 判非法", parse_entity("CYLW:4@0,0,0") is None)
    check("split_kind_axis PLANEX", split_kind_axis("PLANEX") == ("PLANE", "X"))
    check("split_kind_axis CYL", split_kind_axis("CYL") == ("CYL", None))

    # ---- 假特征树：给 count_mates / verify_saved 做离线负向控制 ----
    class _Node:
        def __init__(self, tname, subs=()):
            self._t = tname
            self._subs = list(subs)
            self._next = None
            self._next_sub = None

        def GetTypeName2(self):
            return self._t

        def GetFirstSubFeature(self):
            return self._subs[0] if self._subs else None

        def GetNextSubFeature(self):
            return self._next_sub

        def GetNextFeature(self):
            return self._next

    def _chain(nodes):
        for a, b in zip(nodes, nodes[1:]):
            a._next = b
        return nodes[0] if nodes else None

    def _subchain(nodes):
        for a, b in zip(nodes, nodes[1:]):
            a._next_sub = b
        return nodes[0] if nodes else None

    class _Doc:
        def __init__(self, first):
            self.FirstFeature = first

    print()
    print("[2] 配合计数（count_mates）")
    # 3 条配合 + 1 个 Reference 组件特征
    subs = _subchain([_Node("Concentric1"), _Node("Coincident1"), _Node("Coincident2")])
    tree = _chain([_Node("Comments"), _Node("MateGroup", [subs]),
                   _Node("Reference")])
    check("3 条配合 → 3", count_mates(_Doc(tree)) == 3,
          "got=%s" % count_mates(_Doc(tree)))
    check("空树 → 0（不是恒真）", count_mates(_Doc(None)) == 0)
    check("无 MateGroup → 0",
          count_mates(_Doc(_chain([_Node("Comments"), _Node("Reference")]))) == 0)

    print()
    print("[3] 终局门禁不会「永远通过」（verify_saved 负向控制）")
    import tempfile

    class _FakeSW:
        def __init__(self):
            self.opened = []

        def OpenDoc6(self, p, t, o, c, e, w):
            self.opened.append((p, t))
            return None

        @property
        def IActiveDoc2(self):
            return None

        def CloseDoc(self, title):
            pass

    tmpdir = tempfile.mkdtemp(prefix="natverify_")
    target = os.path.join(tmpdir, "assembly.SLDASM")
    with open(target, "wb") as fh:
        fh.write(b"fake-solidworks-binary")
    fsw = _FakeSW()
    seen = []
    got = verify_saved(fsw, target, 8, 16, lambda m: seen.append(m))
    check("打不开 → 判失败（不误判通过）", got is False, "got=%r" % (got,))
    check("打开的是副本而非原路径",
          bool(fsw.opened) and fsw.opened[0][0] != target
          and os.path.basename(fsw.opened[0][0]) == "_verify_copy.SLDASM",
          "opened=%s" % (fsw.opened[0][0] if fsw.opened else None))
    check("打开类型是装配体(2)",
          bool(fsw.opened) and fsw.opened[0][1] == 2)
    check("副本用完即删", not os.path.exists(os.path.join(tmpdir, "_verify_copy.SLDASM")))
    check("失败有日志", any("SAVED_VERIFY_FAILED" in s for s in seen),
          "|".join(seen)[:80])
    try:
        os.remove(target)
        os.rmdir(tmpdir)
    except OSError:
        pass

    print()
    if fails:
        print("NATIVE_BUILDER_SELFTEST_FAILED %d 项" % len(fails))
        return 1
    print("NATIVE_BUILDER_SELFTEST_OK")
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        return selftest()
    if not argv or argv[0].startswith("-"):
        sys.stderr.write(__doc__ or "")
        return EXIT_RECIPE_INVALID

    recipe = argv[0]
    out = log_dir = template = None
    freeze = None
    tol_cyl, tol_plane = 12.0, 0.5
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == "--out" and i + 1 < len(argv):
            out = argv[i + 1]; i += 2
        elif a == "--log-dir" and i + 1 < len(argv):
            log_dir = argv[i + 1]; i += 2
        elif a == "--template" and i + 1 < len(argv):
            template = argv[i + 1]; i += 2
        elif a in ("--freeze", "--freeze-all"):
            freeze = True; i += 1
        elif a == "--freeze-none":
            freeze = False; i += 1
        elif a == "--tol-cyl" and i + 1 < len(argv):
            tol_cyl = float(argv[i + 1]); i += 2
        elif a == "--tol-plane" and i + 1 < len(argv):
            tol_plane = float(argv[i + 1]); i += 2
        else:
            sys.stderr.write("未知参数：%s\n" % a)
            return EXIT_RECIPE_INVALID
    return run(recipe, out, log_dir, template, freeze, tol_cyl, tol_plane)


if __name__ == "__main__":
    sys.exit(main())
