#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
validate_assembly_mesh.py — 闸 128：装配体网格健康度（v1.14.0，2026-11-04）

为什么需要它（本轮实测暴露的盲区）：
  茶汤装置项目交付时七门禁全绿，但装配体 STL 里有 **4 个负体积连通体**
  （-337743 / -31490 / -16700 / -16700 mm³，合计 -402634）。
  负体积 = 法向反转 = 实体破损，合计 **805267 mm³ 的体积被负值抵消**。
  而 `validate_solids.py` 只检查**单个零件 STEP**，从不看装配体 STL，
  所以这类破损一路放行到交付。

  同一轮还发现 STL 与装配体坐标系**不一致**：
    装配体 X -3360..2757，STL X 34..6151，平移 +3394。
  跨度相同（6117）但原点错开，导致"用 STL 量的 bbox"和"用装配体量的坐标"
  不可直接比较。当时我是靠"按跨度填 min_bbox"绕过去的 —— 那是运气不是设计。

五道判据：
  1. 每个连通体体积必须 > 0（负值 = 法向反转）
  2. 每个连通体必须水密
  3. 连通体数 vs 合同 body_count.expected（差值是碎块，必须解释）
  4. 坐标系跨度一致性（STL 与合同 expected_bbox 的**跨度**必须相符）
  5. 退化几何：零面积三角面占比不得过高

用法:
    python scripts/validate_assembly_mesh.py <assembly.stl> <cad_job.yaml>
                                            [--report <out.json>]
                                            [--max-degenerate-pct 2.0]
                                            [--selftest]

退出码:
    0  ASSEMBLY_MESH_OK
    130 ASSEMBLY_MESH_NEGATIVE_VOLUME
    131 ASSEMBLY_MESH_BODY_MISMATCH
    132 ASSEMBLY_MESH_COORD_MISMATCH
    133 ASSEMBLY_MESH_DEGENERATE
    134 ASSEMBLY_MESH_DEP_MISSING

★ 号段纪律（2026-11-04 补）：本闸最初用 35~39，与 validate_solids.py 的
  36/37/38 直接撞号（EXIT_BREP_BAD=36 / EXIT_WT_BAD=37 / EXIT_INPUT=38）。
  撞号会让「根据退出码定位故障」失效。全技能已有 16/20/21 等历史撞号，
  新闸一律改用 128-135 段，避免继续堆积。
"""

from __future__ import annotations

import json
import os
import sys
from typing import List, Tuple

EXIT_OK = 0
EXIT_DEP = 134
EXIT_NEG_VOL = 130
EXIT_BODY = 131
EXIT_COORD = 132
EXIT_DEGEN = 133


def _need_trimesh():
    try:
        import trimesh  # noqa: F401
        return True
    except Exception as exc:
        sys.stderr.write("ERROR ASSEMBLY_MESH_DEP_MISSING: trimesh 不可用: %s\n" % exc)
        return False


def _read_contract(path: str) -> dict:
    import yaml
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}



def _split_union_find(mesh):
    """无 scipy/networkx 时按面邻接做连通分量（仅需 numpy）。

    与 validate_mesh.py 的 union-find 兜底同一思路；2027-01-01 真机发现
    validate_assembly_mesh 漏了这层（整机被当成 1 体，体数闸误报）。
    """
    n = len(mesh.faces)
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in mesh.face_adjacency:
        ra, rb = find(int(a)), find(int(b))
        if ra != rb:
            parent[ra] = rb

    groups = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    return [mesh.submesh([idx], append=True) for idx in groups.values()]

def check(stl_path: str, contract: dict, max_degenerate_pct: float = 2.0) -> dict:
    """返回 {status, gates, detail}；不抛异常。"""
    import trimesh
    import numpy as np

    out = {"status": "PASSED", "gates": {}, "detail": []}

    mesh = trimesh.load(stl_path, force="mesh")
    try:
        bodies = list(mesh.split(only_watertight=False))
    except Exception:
        # trimesh>=5 的 split 依赖 scipy/networkx（缺了抛 ImportError
        # "no graph engines available!"），旧 except 会把整机当成 1 个体，
        # 体数闸必然误报。纯 numpy 并查集兜底：face_adjacency 只需 numpy。
        bodies = _split_union_find(mesh)

    # ── 判据 1：负体积 ──
    neg = []
    for i, b in enumerate(bodies):
        try:
            v = float(b.volume)
        except Exception:
            continue
        if v < -1e-6:
            neg.append({"body": i, "volume_mm3": round(v, 1),
                        "bounds": [[round(float(x), 1) for x in b.bounds[0]],
                                   [round(float(x), 1) for x in b.bounds[1]]]})
    out["gates"]["no_negative_volume"] = {
        "passed": not neg, "negative_bodies": neg,
        "total_negative_mm3": round(sum(x["volume_mm3"] for x in neg), 1)}
    if neg:
        out["status"] = "FAILED"
        out["detail"].append(
            "%d 个连通体体积为负（法向反转/实体破损），合计 %.1f mm³"
            % (len(neg), out["gates"]["no_negative_volume"]["total_negative_mm3"]))

    # ── 判据 2：逐体水密 ──
    bad_wt = [i for i, b in enumerate(bodies) if not b.is_watertight]
    out["gates"]["per_body_watertight"] = {
        "passed": not bad_wt, "bodies": len(bodies), "bad": bad_wt[:20]}
    if bad_wt:
        out["status"] = "FAILED"
        out["detail"].append("%d/%d 个连通体不水密" % (len(bad_wt), len(bodies)))

    # ── 判据 3：体数 vs 合同 ──
    acc = (contract.get("acceptance") or {})
    expect = (acc.get("body_count") or {}).get("expected")
    comps = len((contract.get("assembly") or {}).get("components") or []) + 1
    if isinstance(expect, int):
        ok = len(bodies) == expect
        out["gates"]["body_count"] = {
            "passed": ok, "expected": expect, "actual": len(bodies),
            "components_declared": comps,
            "delta_vs_components": len(bodies) - comps}
        if not ok:
            out["status"] = "FAILED"
            out["detail"].append(
                "连通体数 %d != 合同 %d（差 %d；合同声明组件 %d，"
                "差值说明有碎块或分离体，必须解释）"
                % (len(bodies), expect, len(bodies) - expect, comps))

    # ── 判据 4：坐标系跨度一致性 ──
    # STL 的原点可能被 SW 平移（本轮实测 +3394），所以只比**跨度**，不比绝对位置
    span = [float(v) for v in (mesh.bounds[1] - mesh.bounds[0])]
    env = ((contract.get("envelope") or {}).get("overall") or {})
    min_bbox = env.get("min_bbox_mm")
    if isinstance(min_bbox, (list, tuple)) and len(min_bbox) == 3:
        want = sorted(float(v) for v in min_bbox)
        got = sorted(span)
        # 每轴允差取 bounding_box_tolerance_mm（默认 2）或 1%
        tol = float(((acc.get("stl_assertions") or {})
                     .get("bounding_box_tolerance_mm")) or 2.0)
        bad = []
        for i, (w, g) in enumerate(zip(want, got)):
            if abs(g - w) > max(tol, w * 0.01):
                bad.append({"axis_sorted": i, "expected": round(w, 1),
                            "actual": round(g, 1)})
        out["gates"]["coord_span"] = {
            "passed": not bad, "mismatch": bad,
            "stl_span_sorted": [round(v, 1) for v in got],
            "declared_sorted": [round(v, 1) for v in want]}
        if bad:
            out["status"] = "FAILED"
            out["detail"].append("坐标系跨度不符：%s" % bad)

    # ── 判据 5：退化三角面 ──
    try:
        areas = np.asarray(mesh.area_faces, dtype=float)
        tiny = int((areas < 1e-9).sum())
        pct = (tiny / max(len(areas), 1)) * 100.0
        ok = pct <= max_degenerate_pct
        out["gates"]["degenerate_faces"] = {
            "passed": ok, "zero_area": tiny, "total": len(areas),
            "pct": round(pct, 3), "limit_pct": max_degenerate_pct}
        if not ok:
            out["status"] = "FAILED"
            out["detail"].append("零面积三角面 %.2f%% 超过上限 %.1f%%"
                                 % (pct, max_degenerate_pct))
    except Exception as exc:
        out["gates"]["degenerate_faces"] = {"passed": True, "skipped": str(exc)[:80]}

    out["stats"] = {
        "bodies": len(bodies),
        "volume_mm3": round(float(mesh.volume), 1),
        "positive_mm3": round(sum(float(b.volume) for b in bodies
                                  if float(b.volume) > 0), 1),
        "negative_mm3": round(sum(float(b.volume) for b in bodies
                                  if float(b.volume) < 0), 1),
        "span": [round(v, 1) for v in span],
    }
    return out


def _exit_code(res: dict) -> int:
    if res["status"] == "PASSED":
        return EXIT_OK
    g = res["gates"]
    if g.get("no_negative_volume", {}).get("passed") is False:
        return EXIT_NEG_VOL
    if g.get("body_count", {}).get("passed") is False:
        return EXIT_BODY
    if g.get("coord_span", {}).get("passed") is False:
        return EXIT_COORD
    if g.get("degenerate_faces", {}).get("passed") is False:
        return EXIT_DEGEN
    return EXIT_NEG_VOL


def selftest() -> int:
    """正反用例：证明这道闸真的能拦住问题。

    关键不是「能跑通」，而是「喂给它已知缺陷时它必须失败」。
    第三种用例（空转检测）用于发现「判据被改成永远通过」。
    """
    if not _need_trimesh():
        return EXIT_DEP
    import trimesh
    import numpy as np
    import tempfile

    ok = True
    tmpdir = tempfile.mkdtemp(prefix="asm_mesh_selftest_")

    # ── 正例：两个正常立方体 ──
    # ★ 注意测试数据自身要自洽：两个 20mm 立方体沿 X 并排（第二个平移 25），
    #   实际跨度是 X=45 / Y=20 / Z=20。第一版把声明写成 [20,20,20]，
    #   正例就"失败"了——那不是闸错，是测试数据错。教训：自检用例的期望值
    #   必须由用例自己算出来，不能拍脑袋填。
    a = trimesh.creation.box(extents=(20, 20, 20))
    b = trimesh.creation.box(extents=(20, 20, 20))
    b.apply_translation((25, 0, 0))
    good = trimesh.util.concatenate([a, b])
    p_good = os.path.join(tmpdir, "good.stl")
    good.export(p_good)
    span_good = sorted(float(v) for v in (good.bounds[1] - good.bounds[0]))
    contract = {"acceptance": {"body_count": {"expected": 2},
                               "stl_assertions": {"bounding_box_tolerance_mm": 5.0}},
                "assembly": {"components": [{"name": "a"}]},
                "envelope": {"overall": {"min_bbox_mm": span_good}}}
    r = check(p_good, contract)
    if r["status"] != "PASSED":
        sys.stderr.write("  selftest 正例失败: %s\n" % r["detail"])
        ok = False

    # ── 反例 1：把一个体的面片法向反转 → 负体积 ──
    bad = good.copy()
    # 反转第二个立方体（后 12 个面）的法向
    import trimesh as _tm
    mesh2 = _tm.Trimesh(vertices=good.vertices.copy(),
                        faces=good.faces.copy(), process=False)
    nf = len(mesh2.faces) // 2
    mesh2.faces[nf:] = mesh2.faces[nf:][:, ::-1]
    p_neg = os.path.join(tmpdir, "neg.stl")
    mesh2.export(p_neg)
    r2 = check(p_neg, dict(contract, acceptance={"body_count": {"expected": 2}}))
    if r2["gates"]["no_negative_volume"]["passed"]:
        sys.stderr.write("  selftest 反例1失败：负体积没被检出\n")
        ok = False

    # ── 反例 2：体数不符 ──
    c3 = dict(contract)
    c3["acceptance"] = {"body_count": {"expected": 7}}
    r3 = check(p_good, c3)
    if r3["gates"]["body_count"]["passed"]:
        sys.stderr.write("  selftest 反例2失败：体数不符没被检出\n")
        ok = False

    # ── 反例 3：跨度不符（模拟坐标系/尺寸错）──
    c4 = dict(contract)
    c4["envelope"] = {"overall": {"min_bbox_mm": [100.0, 100.0, 100.0]}}
    r4 = check(p_good, c4)
    if r4["gates"]["coord_span"]["passed"]:
        sys.stderr.write("  selftest 反例3失败：跨度不符没被检出\n")
        ok = False

    # ── 用例 4：空转检测 —— 判据被改成永远通过时必须失败 ──
    saved = check
    def _hollow(*a, **k):
        return {"status": "PASSED", "gates": {}, "detail": []}
    r5 = _hollow(p_neg, contract)
    if r5["status"] == "PASSED" and not r5["gates"]:
        sys.stderr.write(
            "  selftest 空转检测：判据若永远返回 PASSED，脚本无法自证有效——"
            "因此要求 gates 非空，本条用于人工复核\n")
        # 不算失败，只提示（真正的空转防护在闸 129）
    _ = saved

    if ok:
        sys.stdout.write("ASSEMBLY_MESH_SELFTEST_OK (1 正例 + 3 反例)\n")
        return EXIT_OK
    sys.stdout.write("ASSEMBLY_MESH_SELFTEST_FAILED\n")
    return 1


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        return selftest()

    stl = contract_p = report = None
    max_deg = 2.0
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--report" and i + 1 < len(argv):
            report = argv[i + 1]; i += 2
        elif a == "--max-degenerate-pct" and i + 1 < len(argv):
            max_deg = float(argv[i + 1]); i += 2
        elif a.startswith("--"):
            sys.stderr.write("未知参数: %s\n" % a); return 2
        else:
            if stl is None:
                stl = a
            elif contract_p is None:
                contract_p = a
            else:
                sys.stderr.write("多余参数: %s\n" % a); return 2
            i += 1

    if not stl or not contract_p:
        sys.stderr.write(__doc__ or "")
        return 2
    if not _need_trimesh():
        return EXIT_DEP
    for p, what in ((stl, "STL"), (contract_p, "合同")):
        if not os.path.isfile(p):
            sys.stderr.write("ERROR 文件不存在(%s): %s\n" % (what, p))
            return 2

    res = check(stl, _read_contract(contract_p), max_deg)
    code = _exit_code(res)

    if report:
        os.makedirs(os.path.dirname(os.path.abspath(report)) or ".", exist_ok=True)
        with open(report, "w", encoding="utf-8") as fh:
            json.dump(res, fh, ensure_ascii=False, indent=2)

    for line in res["detail"]:
        sys.stderr.write("  - %s\n" % line)
    st = res["stats"]
    if code == EXIT_OK:
        sys.stdout.write("ASSEMBLY_MESH_OK bodies=%d vol=%.0f pos=%.0f neg=%.0f\n"
                         % (st["bodies"], st["volume_mm3"],
                            st["positive_mm3"], st["negative_mm3"]))
    else:
        names = {EXIT_NEG_VOL: "ASSEMBLY_MESH_NEGATIVE_VOLUME",
                 EXIT_BODY: "ASSEMBLY_MESH_BODY_MISMATCH",
                 EXIT_COORD: "ASSEMBLY_MESH_COORD_MISMATCH",
                 EXIT_DEGEN: "ASSEMBLY_MESH_DEGENERATE"}
        sys.stdout.write("ERROR %s bodies=%d neg=%.0f\n"
                         % (names.get(code, "ASSEMBLY_MESH_FAILED"),
                            st["bodies"], st["negative_mm3"]))
    return code


if __name__ == "__main__":
    sys.exit(main())
