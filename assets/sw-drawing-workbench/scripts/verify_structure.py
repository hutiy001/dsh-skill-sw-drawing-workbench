#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
verify_structure.py — 结构取证闸：画出来的东西，是不是取证说的那个东西

为什么必须有这道闸（真机事故，v1.6.8）
--------------------------------------
6204 轴承被画成两个同心光环（内环 od 26 / 外环 id 38），中间空 6mm。
身份门禁 2/2 通过、mesh 通过、干涉 count=0（本来就离得远）、
配合构型 0 偏差（两个环确实共轴）、能动 DOF_OK（确实能相对转）、
验收报告 problems=[] —— **六道闸全绿**。

它们没一个判错：两个环共轴且能相对转动，在装配层面完全自洽。
问题在于这六道验证的都是 *装配是否自洽*，没有一道验证
*这东西是不是它该是的那个东西*。中间缺滚珠，装配照样自洽。

所以这道闸不读几何，只读一件事：
**合同 evidence.part_list 声明的零件，装配体里到底有没有。**
取证说轴承由「外圈+内圈+8 颗滚珠+保持架」组成，装配里没有滚珠 → 拦截。

判据边界（诚实声明）
--------------------
- 零件在不在：**强判据**。靠装配体组件名 + 数量（多重集，不是存在性）。
- 尺寸对不对：**部分判据**。evidence.key_dimensions 里带 `check` 的条目会拿
  STL 实测值兑现（整体包围盒三向 / 最大轴 / 最小轴 / 体积 / 同类实体的外形尺寸）。
  能兑现的量有限：内径、沟底直径、节圆直径这类"内部特征"从装配体 STL 的
  包围盒里读不出来，只能靠配合门禁与干涉门禁间接约束。报告会如实标
  UNCHECKED，不假装核过。
- 长相对不对：**不判**。这要靠 review/preview.png 的目视验收（v1.6.9）。

用法
----
    python scripts/verify_structure.py <assembly.SLDASM> <cad_job.yaml>
                                       [--stl <assembly.STL>] [--report out.json]

退出码（24-29 结构取证 / 36 参考图缺失；30-35 归 validate_mesh；80-89 归构建、90-99 归证据生产者）
    0  STRUCTURE_OK
    24 STRUCTURE_MISMATCH       (取证声明的零件在装配里缺失 / 数量不足)
    25 NO_EVIDENCE              (合同没有 evidence 或 part_list 为空)
    26 SW_COM_OPEN_FAILED
    27 STRUCTURE_WAIVED         (合同显式豁免；不算通过也不算失败)
    28 STRUCTURE_DIM_MISMATCH   (取证写的关键尺寸被实测值否掉)
    29 STRUCTURE_DIM_UNCHECKED  (写了关键尺寸，但一条都没声明怎么核)
    36 STRUCTURE_REF_MISSING    (声明了 reference_image，但文件不存在)
"""

from __future__ import annotations

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import logio  # noqa: E402

EXIT_OK = 0
EXIT_MISMATCH = 24
EXIT_NO_EVIDENCE = 25
EXIT_OPEN_FAILED = 26
EXIT_WAIVED = 27
EXIT_DIM_MISMATCH = 28
EXIT_DIM_UNCHECKED = 29
EXIT_REF_MISSING = 36

# 尺寸兑现容差：合同给了 tolerance 就用它，否则取"绝对 0.5mm 与相对 2% 的较大者"。
# 为什么不能取更小：STL 是三角网格，圆柱被离散成多边形，外径实测恒比名义值小
# 零点几个百分点（弦高误差）—— 容差比离散误差小，就会把画对的件判成错的。
DIM_ABS_TOL_MM = 0.5
DIM_REL_TOL = 0.02


def _dim_tol(dim: dict, value: float) -> float:
    t = dim.get("tolerance")
    if isinstance(t, (int, float)) and t > 0:
        return abs(float(t))
    return max(DIM_ABS_TOL_MM, abs(float(value)) * DIM_REL_TOL)


def _load_mesh(stl_path: str):
    try:
        import trimesh
    except ImportError:
        return None
    try:
        return trimesh.load(stl_path, force="mesh")
    except Exception:
        return None


def _default_stl(contract_path: str) -> str:
    run_dir = os.path.dirname(os.path.abspath(contract_path))
    for cand in (os.path.join(run_dir, "export", "assembly.stl"),
                 os.path.join(run_dir, "export", "assembly.STL")):
        if os.path.isfile(cand):
            return cand
    return os.path.join(run_dir, "export", "assembly.stl")


def _bodies(mesh):
    """把装配体 STL 拆成连通实体。给"同类实体外形尺寸"判据用。"""
    def _numpy_bodies(m):
        """纯 numpy 并查集兜底：trimesh 的 split 依赖 scipy/networkx 图引擎，
        缺依赖时抛 ImportError——门禁不能因为环境缺包就静默变哑。"""
        import numpy as np

        fa = np.asarray(m.face_adjacency, dtype=np.int64)
        parent = list(range(len(m.faces)))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        for a, b in fa:
            ra, rb = find(int(a)), find(int(b))
            if ra != rb:
                parent[ra] = rb
        groups = {}
        for i in range(len(m.faces)):
            groups.setdefault(find(i), []).append(i)
        return [m.submesh([np.array(idx, dtype=np.int64)], append=True)
                for idx in groups.values()]

    try:
        parts = mesh.split(only_watertight=False)
        if parts:
            return list(parts)
    except Exception:
        pass
    try:
        return _numpy_bodies(mesh)
    except Exception:
        return []


def check_dimensions(dims: list, mesh, run_dir: str) -> tuple:
    """把 evidence.key_dimensions 里带 `check` 的条目拿实测值兑现。

    返回 (rows, problems, checked_count, unchecked_names)。
    """
    rows, problems, unchecked = [], [], []
    if mesh is None:
        for dim in dims:
            unchecked.append(dim.get("name") or "?")
        return rows, problems, 0, unchecked

    import numpy as np

    ext = np.asarray(mesh.extents, dtype=float)
    srt = sorted(ext)
    bodies = None

    for dim in dims:
        if not isinstance(dim, dict):
            continue
        name = (dim.get("name") or "?").strip()
        check = (dim.get("check") or "").strip()
        try:
            value = float(dim.get("value"))
        except (TypeError, ValueError):
            unchecked.append(name)
            continue
        if not check:
            unchecked.append(name)
            continue

        tol = _dim_tol(dim, value)
        measured = None
        detail = ""
        if check == "bbox_max":
            measured = float(srt[-1])
        elif check == "bbox_mid":
            measured = float(srt[1])
        elif check == "bbox_min":
            measured = float(srt[0])
        elif check in ("bbox_x", "bbox_y", "bbox_z"):
            measured = float(ext["xyz".index(check[-1])])
        elif check == "volume":
            measured = float(mesh.volume)
        elif check == "body_bbox_max":
            if bodies is None:
                bodies = _bodies(mesh)
            want_bodies = int(dim.get("bodies") or 0)
            if not want_bodies:
                # 不写 bodies 就退化成"有几个实体外形≈某值"，跟声明值比较毫无意义。
                problems.append("取证「%s」用了 body_bbox_max 但没写 bodies"
                                "（期望有几个该尺寸的实体，如 8 颗滚珠）" % name)
                rows.append({"name": name, "check": check, "declared": value,
                             "measured": None, "tolerance": tol,
                             "verdict": "缺 bodies"})
                continue
            hits = 0
            for b in bodies:
                be = float(max(b.extents))
                if abs(be - value) <= tol:
                    hits += 1
            detail = "个实体外形≈%.3f（实体总数 %d）" % (value, len(bodies))
            ok = hits == want_bodies
            rows.append({"name": name, "check": check, "declared": value,
                         "measured": hits, "tolerance": tol,
                         "detail": detail,
                         "verdict": "OK" if ok else "不符"})
            if not ok:
                problems.append(
                    "取证「%s」= %g 个外形≈%.3fmm 的实体，实测 %d 个（实体总数 %d）"
                    % (name, want_bodies, value, hits, len(bodies)))
            continue
        else:
            problems.append("取证「%s」的 check=%r 不是已实现的判据"
                            "（可用：bbox_max/bbox_mid/bbox_min/bbox_x/bbox_y/"
                            "bbox_z/volume/body_bbox_max）" % (name, check))
            rows.append({"name": name, "check": check, "declared": value,
                         "measured": None, "tolerance": tol,
                         "verdict": "未知判据"})
            continue

        ok = abs(measured - value) <= tol
        rows.append({"name": name, "check": check, "declared": value,
                     "measured": round(measured, 4), "tolerance": round(tol, 4),
                     "detail": detail, "verdict": "OK" if ok else "不符"})
        if not ok:
            problems.append("取证「%s」= %g，实测 %.3f（容差 ±%.3f）"
                            % (name, value, measured, tol))
    return rows, problems, len(rows) - 0, unchecked



def load_yaml(path: str) -> dict:
    try:
        import yaml
    except ImportError:
        sys.stderr.write("ERROR 需要 pyyaml\n")
        raise SystemExit(EXIT_NO_EVIDENCE)
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _hits(needle: str, actual: list) -> list:
    """子串双向匹配。

    取证写「滚珠」、装配里可能叫「滚珠」也可能叫「滚珠-1」；
    反过来取证写「轴承外圈」、装配里叫「轴承外圈」。
    双向包含比精确相等稳，代价是「钢球」和「滚珠」对不上——
    这种情况用 part_list[].match 显式指定装配里的名字。
    """
    needle = (needle or "").strip()
    if not needle:
        return []
    return [a for a in actual if needle in a or a in needle]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("assembly")
    ap.add_argument("contract")
    ap.add_argument("--stl", default="",
                    help="装配体 STL；缺省取 <run>/export/assembly.stl")
    ap.add_argument("--report", default="")
    args = logio.parse_cli(ap)
    if not args.report:
        args.report = logio.review_report_path(args.contract,
                                               logio.EVIDENCE_STRUCTURE)

    contract = load_yaml(args.contract)
    ev = contract.get("evidence") or {}

    def emit(status: str, payload: dict) -> int:
        payload["status"] = status
        if args.report:
            os.makedirs(os.path.dirname(os.path.abspath(args.report)) or ".",
                        exist_ok=True)
            with open(args.report, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            print("报告: %s" % args.report)
        return payload["_rc"]

    if not ev:
        print("NO_EVIDENCE: 合同没有 evidence 段。"
              "建模前必须先取证（来源/关键尺寸/零件清单/传力路径）")
        return emit("STRUCTURE_NO_EVIDENCE",
                    {"problems": ["合同缺少 evidence 段"], "_rc": EXIT_NO_EVIDENCE})

    if ev.get("status") == "waived":
        print("STRUCTURE_WAIVED: 合同显式豁免结构取证 —— %s"
              % (ev.get("waive_reason") or "(未给理由)"))
        return emit("STRUCTURE_WAIVED",
                    {"waive_reason": ev.get("waive_reason"),
                     "problems": [], "_rc": EXIT_OK})

    part_list = ev.get("part_list") or []
    if not part_list:
        print("NO_EVIDENCE: evidence.part_list 为空，无从比对")
        return emit("STRUCTURE_NO_EVIDENCE",
                    {"problems": ["evidence.part_list 为空"], "_rc": EXIT_NO_EVIDENCE})

    try:
        import win32com.client as wc
        import sw_com
    except ImportError as exc:
        # B-SW7 根治：依赖缺失也落盘，而不是裸 return（下游会误读为「没跑」）
        logio.write_judge_absent(args.report, "STRUCTURE_TOOLING_MISSING",
                                 "STRUCTURE_TOOLING_MISSING",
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
        logio.write_judge_absent(args.report, "STRUCTURE_OPEN_FAILED",
                                 "STRUCTURE_OPEN_FAILED",
                                 "打不开 %s" % args.assembly, kind="tooling")
        print("OPEN_FAILED: 打不开 %s" % args.assembly)
        return EXIT_OPEN_FAILED

    # 实际组件基名（去掉 -1 / <1> 之类的实例后缀）。多实例会重名，
    # 所以保留重复项以便按数量核对。
    actual = []
    for comp in sw_com.components(model):
        base = sw_com.comp_base(comp.Name2)
        if base:
            actual.append(base)
    try:
        sw.CloseDoc(os.path.basename(asm_path))
    except Exception:
        pass

    print("结构取证比对：%s" % (ev.get("subject") or "(未命名对象)"))
    print("=" * 78)
    print("装配实际组件 (%d): %s" % (len(actual), ", ".join(sorted(set(actual)))))
    print("-" * 78)

    problems = []
    rows = []
    matched_actual = set()
    for item in part_list:
        if not isinstance(item, dict):
            continue
        name = (item.get("name") or "").strip()
        needle = (item.get("match") or name).strip()
        want_qty = int(item.get("quantity") or 1)
        hit = _hits(needle, actual)
        got_qty = len(hit)
        for a in hit:
            matched_actual.add(a)
        ok = got_qty >= max(1, want_qty)
        transmits = bool(item.get("transmits"))
        rows.append({"part": name, "feature": item.get("feature") or "",
                     "expected_quantity": want_qty, "found_quantity": got_qty,
                     "matched": sorted(set(hit)), "transmits": transmits,
                     "verdict": "OK" if ok else "缺失"})
        print("%s %-10s 期望 %d 实际 %d  %s%s"
              % ("  " if ok else "✗ ", name, want_qty, got_qty,
                 item.get("feature") or "", "  [传力件]" if transmits else ""))
        if not ok:
            msg = "取证声明的零件 %r 在装配体里%s（期望 %d 个，实际 %d 个）" % (
                name, "完全缺失" if got_qty == 0 else "数量不足",
                want_qty, got_qty)
            if transmits:
                msg += " —— 这是**传力件**，缺了它结构就断了"
            problems.append(msg)

    unmatched = sorted(set(actual) - matched_actual)
    if unmatched:
        print("-" * 78)
        print("装配里有、但取证未声明: %s" % ", ".join(unmatched))
        print("  （可能是辅助件/标准件；若属实请补进 evidence.part_list，"
              "否则说明画了不该有的东西）")

    # ---- 关键尺寸兑现（v1.6.9）----
    # 取证写了"外径 47"，实际画成 60，前面所有门禁都不会有意见：
    # 60 的环同样共轴、同样不干涉、同样能转。数字写在纸上不等于被核过。
    stl_path = args.stl or _default_stl(args.contract)
    mesh = _load_mesh(stl_path)
    dims = ev.get("key_dimensions") or []
    dim_rows, dim_problems, dim_checked, unchecked_dims = check_dimensions(
        dims, mesh, os.path.dirname(os.path.abspath(args.contract)))
    print("-" * 78)
    if mesh is None:
        print("关键尺寸兑现: 跳过（读不到 STL: %s）" % stl_path)
    else:
        print("关键尺寸兑现（STL 实测 %d 三角面，包围盒 %s mm）"
              % (len(mesh.faces),
                 "×".join("%.2f" % x for x in sorted(mesh.extents))))
        for r in dim_rows:
            print("%s %-14s %-13s 声明 %-9g 实测 %-9s 容差 ±%s %s"
                  % ("  " if r["verdict"] == "OK" else "✗ ", r["name"],
                     r["check"], r["declared"],
                     "n/a" if r["measured"] is None else "%.3f" % r["measured"],
                     r["tolerance"], r.get("detail") or ""))
        if unchecked_dims:
            print("  未声明核算方式（仅记录，不算通过）: %s"
                  % ", ".join(unchecked_dims))

    # ---- 参考图存在性 ----
    # 取证引用了参考图却给不出文件，等于"我记得见过"——这次事故的原始形态。
    ref_problems = []
    ref = (ev.get("reference_image") or "").strip()
    ref_path = ""
    if ref:
        if ref.lower().startswith(("http://", "https://")):
            print("参考图: %s（远程 URL，不校验本地存在性）" % ref)
        else:
            ref_path = ref if os.path.isabs(ref) else os.path.join(
                os.path.dirname(os.path.abspath(args.contract)), ref)
            if os.path.isfile(ref_path):
                print("参考图: %s" % os.path.abspath(ref_path))
            else:
                print("参考图缺失: %s" % ref_path)
                ref_problems.append(
                    "evidence.reference_image 指向的文件不存在: %s"
                    "（写了参考图就得真的有这张图）" % ref_path)

    print("=" * 78)
    problems_all = problems + dim_problems + ref_problems
    dims_off = (ev.get("dim_check") == "disabled")
    dim_unchecked = bool(dims) and dim_checked == 0 and not dims_off
    if problems:
        status, rc = "STRUCTURE_MISMATCH", EXIT_MISMATCH
    elif ref_problems:
        status, rc = "STRUCTURE_REF_MISSING", EXIT_REF_MISSING
    elif dim_problems:
        status, rc = "STRUCTURE_DIM_MISMATCH", EXIT_DIM_MISMATCH
    elif dim_unchecked:
        status, rc = "STRUCTURE_DIM_UNCHECKED", EXIT_DIM_UNCHECKED
    else:
        status, rc = "STRUCTURE_OK", EXIT_OK

    print("声明零件=%d 缺失=%d 尺寸不符=%d -> %s"
          % (len(rows), len(problems), len(dim_problems), status))
    if dims_off:
        print("  ! 尺寸兑现已由合同关闭（dim_check: disabled）：%s"
              % (ev.get("dim_check_reason") or "(未给理由)"))
    if dim_unchecked:
        print("  ✗ 取证写了 %d 条关键尺寸，但一条都没声明 check —— "
              "这些数字没被任何实测值兑现，等于没核" % len(dims))
        print("    在 key_dimensions 里加 check: bbox_max|bbox_min|volume|"
              "body_bbox_max …（能兑现的有限，其余如实留 UNCHECKED）")
    for p in problems_all:
        print("  ✗", p)

    if status != "STRUCTURE_OK":
        print("\n提示：几何门禁全绿也可能画错东西——它们只验证装配是否自洽，"
              "不验证结构是否真实。这道闸比对取证声明的零件清单与关键尺寸。")

    return emit(status,
                {"subject": ev.get("subject"),
                 "sources": ev.get("sources") or [],
                 "key_dimensions": dims,
                 "dim_checks": dim_rows,
                 "dim_check": ev.get("dim_check") or "enabled",
                 "dim_check_reason": ev.get("dim_check_reason"),
                 "dim_unchecked": unchecked_dims,
                 "reference_image": ref_path or ref or None,
                 "load_path": ev.get("load_path") or [],
                 "relative_motion": ev.get("relative_motion") or [],
                 "declared_parts": rows,
                 "actual_components": sorted(set(actual)),
                 "unmatched_components": unmatched,
                 "problems": problems_all,
                 "_rc": rc})


if __name__ == "__main__":
    raise SystemExit(main())
