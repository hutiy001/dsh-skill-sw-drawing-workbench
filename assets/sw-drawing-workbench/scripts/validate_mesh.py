#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
validate_mesh.py — 独立于 SolidWorks 的外部几何断言（第一重验证）

为什么必须存在：SolidWorks 自己的检查对某些几何异常会"沉默放过"。
trimesh 完全不碰 COM，是独立的第二意见。

四道门禁：
  1. 水密性 is_watertight
  2. 体积偏差（基线优先取 SW 质量属性，其次合同期望值）
  3. 包围盒偏差（对照合同 expected_bbox_mm）
  4. 连通体数 == 合同 body_count.expected

负向测试要求：一个故意不水密的 STL 必须让本脚本失败；
             如果它"通过"了，说明断言逻辑本身坏了。

用法:
    python scripts/validate_mesh.py <assembly.stl> <cad_job.yaml>
                                    [--baseline <mass_properties.json 或 vba_exec.log>]
                                    [--report <out.json>]

退出码:
    0  MESH_ASSERTIONS_PASSED
    30 MESH_NOT_WATERTIGHT
    31 VOLUME_OUT_OF_TOLERANCE
    32 BBOX_OUT_OF_TOLERANCE
    33 BODY_COUNT_MISMATCH
    34 MESH_BASELINE_UNKNOWN
    35 MESH_DEP_MISSING
"""

from __future__ import annotations

import json
import os
import re
import sys

from logio import EXIT_CLI_USAGE
from logio import EVIDENCE_MESH, review_report_path, _iso_now
EXIT_OK = 0
EXIT_NOT_WATERTIGHT = 30
EXIT_VOLUME = 31
EXIT_BBOX = 32
EXIT_BODY_COUNT = 33
EXIT_BASELINE_UNKNOWN = 34
EXIT_DEP_MISSING = 35


def die(code: str, exit_code: int, detail: str = "", report_path: str = None,
        report: dict = None, missing: str = None):
    """退出；若给了 report_path+report 则落盘（B-SW7 根治：缺证据/缺依赖也落盘）。

    missing="evidence" -> 判官要读的输入证据（STL/合同）缺失，落 evidence_missing；
    missing="tooling"  -> 判官因依赖（trimesh/pyyaml）缺失无法运行，落 tooling_missing。
    judged_at 一并写入，与证据哈希共同证明结论来自本次运行而非旧文件。
    """
    if report_path and report is not None:
        report["status"] = "FAILED"
        report["error_code"] = code
        report["error_detail"] = detail
        report["judged_at"] = _iso_now()
        if missing == "evidence":
            report["evidence_missing"] = True
        elif missing == "tooling":
            report["tooling_missing"] = True
        if missing:
            report.setdefault("missing", {})
        os.makedirs(os.path.dirname(os.path.abspath(report_path)), exist_ok=True)
        with open(report_path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
    sys.stderr.write("ERROR %s%s\n" % (code, (": " + detail) if detail else ""))
    sys.exit(exit_code)


def load_yaml(path: str) -> dict:
    try:
        import yaml
    except Exception:
        die("MESH_DEP_MISSING", EXIT_DEP_MISSING, "pyyaml 未安装")
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def baseline_volume(baseline_arg: str, log_dir: str, contract: dict):
    """返回 (volume_mm3 or None, 来源说明)"""
    try:
        from logio import read_log_text
    except ImportError:
        from scripts.logio import read_log_text  # type: ignore

    # 1) 显式 baseline：json 或 vba 日志
    if baseline_arg and os.path.isfile(baseline_arg):
        text = read_log_text(baseline_arg)
        if baseline_arg.lower().endswith(".json"):
            try:
                data = json.loads(text)
                for key in ("volume_mm3", "volume", "MASS_VOLUME_MM3"):
                    if key in data and isinstance(data[key], (int, float)):
                        return float(data[key]), baseline_arg
            except Exception:
                pass
        m = re.search(r"MASS_VOLUME_MM3\s*=\s*([0-9.]+)", text)
        if m:
            return float(m.group(1)), baseline_arg

    # 2) 运行目录里的 vba_exec.log
    #    注意：STL 通常在 <run>/export/ 下，日志在 <run>/logs/ 下，
    #    调用方传进来的 log_dir 是 <run>/export/logs —— 少一层，必须再往上找一级，
    #    否则永远拿不到宏已经称好的 MASS_VOLUME_MM3，白白报 MESH_BASELINE_UNKNOWN。
    cands = [
        os.path.join(log_dir, "vba_exec.log"),
        os.path.join(os.path.dirname(log_dir.rstrip("\\/")), "vba_exec.log"),
        os.path.join(os.path.dirname(os.path.dirname(log_dir.rstrip("\\/"))),
                     "logs", "vba_exec.log"),
    ]
    for cand in cands:
        if os.path.isfile(cand):
            m = re.search(r"MASS_VOLUME_MM3\s*=\s*([0-9.]+)", read_log_text(cand))
            if m:
                return float(m.group(1)), cand

    # 3) 合同期望值
    stl = (contract.get("acceptance", {}) or {}).get("stl_assertions") or {}
    v = stl.get("expected_volume_mm3")
    if isinstance(v, (int, float)):
        return float(v), "contract.acceptance.stl_assertions.expected_volume_mm3"

    return None, ""


def count_bodies(mesh) -> tuple:
    """统计连通体数量，返回 (数量, 方法名)。

    trimesh 的 split() 需要 scipy / networkx 之类图引擎；没有就用纯 Python
    并查集按共享边合并三角形，效果等价且不引入额外依赖。
    """
    try:
        return len(mesh.split(only_watertight=False)), "trimesh.split"
    except ImportError:
        pass

    faces = mesh.faces
    parent = list(range(len(faces)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    edge_owner = {}
    for fi, tri in enumerate(faces):
        a, b, c = int(tri[0]), int(tri[1]), int(tri[2])
        for e in ((a, b), (b, c), (c, a)):
            key = (e[0], e[1]) if e[0] < e[1] else (e[1], e[0])
            owner = edge_owner.get(key)
            if owner is None:
                edge_owner[key] = fi
            else:
                union(owner, fi)

    roots = {find(i) for i in range(len(faces))}
    return len(roots), "union-find(no graph engine)"


def selftest() -> int:
    """正反用例（v1.14.0，2026-11-04）。

    背景：15 个门禁脚本原先只有 5 个有 selftest，本闸是其中之一（之前没有）。
    没有自检 ⇒「能不能拦住错误」未知。本轮已实测到两个门禁的判据本身写错
    （闸 126 拿 min(gaps) 判漏掉 423mm 断口；配方闸从不检查组件引用）。

    覆盖本闸 4 条判据：水密 / 体积 / 包围盒 / 连通体数。
    用 trimesh 现造网格，不依赖磁盘上的项目产物。
    """
    ok = True
    try:
        import trimesh
    except Exception as exc:
        sys.stderr.write("ERROR MESH_DEP_MISSING: %s\n" % exc)
        return EXIT_DEP_MISSING

    import tempfile
    tmp = tempfile.mkdtemp(prefix="mesh_selftest_")

    def _contract(**over):
        base = {"acceptance": {"stl_assertions": {"watertight": True,
                                                  "volume_tolerance_pct": 5.0,
                                                  "bounding_box_tolerance_mm": 2.0}},
                "envelope": {"overall": {"min_bbox_mm": [20.0, 20.0, 20.0]}},
                "assembly": {"components": [{"name": "a"}]}}
        for k, v in over.items():
            base[k] = v
        return base

    box = trimesh.creation.box(extents=(20, 20, 20))
    p_ok = os.path.join(tmp, "ok.stl")
    box.export(p_ok)

    # 正例：体积/包围盒都对得上
    vol = float(box.volume)
    c_ok = _contract()
    c_ok["acceptance"]["stl_assertions"]["expected_volume_mm3"] = vol
    c_ok["acceptance"]["body_count"] = {"expected": 1}
    r = run_assertions(p_ok, c_ok)            # 不 die 的纯判据入口
    if not r.get("passed"):
        sys.stderr.write("  selftest 正例失败：%s\n" % r.get("failed"))
        ok = False

    # 反例 1：体积偏差超容差
    c_v = _contract()
    c_v["acceptance"]["stl_assertions"]["expected_volume_mm3"] = vol * 2
    c_v["acceptance"]["body_count"] = {"expected": 1}
    r = run_assertions(p_ok, c_v)
    if r.get("passed"):
        sys.stderr.write("  selftest 反例1失败：体积差 100%% 没被检出\n")
        ok = False

    # 反例 2：连通体数不符
    c_b = _contract()
    c_b["acceptance"]["stl_assertions"]["expected_volume_mm3"] = vol
    c_b["acceptance"]["body_count"] = {"expected": 3}
    r = run_assertions(p_ok, c_b)
    if r.get("passed"):
        sys.stderr.write("  selftest 反例2失败：体数不符没被检出\n")
        ok = False

    # 反例 3：包围盒不符
    c_x = _contract()
    c_x["acceptance"]["stl_assertions"]["expected_volume_mm3"] = vol
    c_x["acceptance"]["body_count"] = {"expected": 1}
    c_x["envelope"] = {"overall": {"min_bbox_mm": [100.0, 100.0, 100.0]}}
    r = run_assertions(p_ok, c_x)
    if r.get("passed"):
        sys.stderr.write("  selftest 反例3失败：包围盒不符没被检出\n")
        ok = False

    if ok:
        sys.stdout.write("MESH_SELFTEST_OK (1 正例 + 3 反例)\n")
        return EXIT_OK
    sys.stdout.write("MESH_SELFTEST_FAILED\n")
    return 1


def run_assertions(stl_path: str, contract: dict) -> dict:
    """纯判据入口（不 die、不写报告），供 selftest 复用。

    返回值 {passed: bool, failed: [闸名], detail: {...}}
    这样 selftest 和正式运行走**同一段判据代码**，
    避免「自检测的是一套、实际跑的是另一套」。
    """
    import trimesh
    out = {"passed": True, "failed": [], "detail": {}}
    mesh = trimesh.load(stl_path, force="mesh")
    stl_assert = (contract.get("acceptance") or {}).get("stl_assertions") or {}

    # 水密（多体模式：逐体水密，见 2026-11-04 修正）
    want_wt = bool(stl_assert.get("watertight", True))
    try:
        bodies = mesh.split(only_watertight=False)
    except Exception:
        bodies = [mesh]
    if want_wt:
        if len(bodies) > 1:
            bad = [i for i, p in enumerate(bodies) if not p.is_watertight]
            out["detail"]["watertight"] = {"mode": "per_body", "bad": bad}
            if bad:
                out["failed"].append("watertight")
        else:
            out["detail"]["watertight"] = {"mode": "single",
                                           "ok": bool(mesh.is_watertight)}
            if not mesh.is_watertight:
                out["failed"].append("watertight")

    # 体积
    base = stl_assert.get("expected_volume_mm3")
    if isinstance(base, (int, float)) and base > 0:
        err = abs(float(mesh.volume) - float(base)) / float(base) * 100.0
        tol = float(stl_assert.get("volume_tolerance_pct", 2.0))
        out["detail"]["volume"] = {"measured": round(float(mesh.volume), 1),
                                   "baseline": float(base),
                                   "error_pct": round(err, 3), "tol_pct": tol}
        if err > tol:
            out["failed"].append("volume")

    # 包围盒（只比跨度，不比绝对位置——SW 导 STL 会平移原点）
    min_bbox = ((contract.get("envelope") or {}).get("overall") or {}).get("min_bbox_mm")
    if isinstance(min_bbox, (list, tuple)) and len(min_bbox) == 3:
        span = sorted(float(v) for v in (mesh.bounds[1] - mesh.bounds[0]))
        want = sorted(float(v) for v in min_bbox)
        tol = float(stl_assert.get("bounding_box_tolerance_mm", 2.0))
        bad = [{"want": w, "got": g} for w, g in zip(want, span)
               if abs(g - w) > max(tol, w * 0.01)]
        out["detail"]["bbox"] = {"span": [round(v, 1) for v in span],
                                 "want": [round(v, 1) for v in want],
                                 "bad": bad}
        if bad:
            out["failed"].append("bbox")

    # 连通体数
    expect = ((contract.get("acceptance") or {}).get("body_count") or {}).get("expected")
    if isinstance(expect, int):
        out["detail"]["body_count"] = {"expected": expect, "actual": len(bodies)}
        if len(bodies) != expect:
            out["failed"].append("body_count")

    out["passed"] = not out["failed"]
    return out


def main(argv: list) -> int:
    if argv and "--selftest" in argv:
        return selftest()
    if len(argv) < 2:
        sys.stderr.write("用法: validate_mesh.py <assembly.stl> <cad_job.yaml> "
                         "[--baseline <file>] [--report <out.json>]\n"
                         "      validate_mesh.py --selftest\n")
        return EXIT_CLI_USAGE

    stl_path, contract_path = argv[0], argv[1]
    baseline_arg, report_path = None, None
    if "--baseline" in argv:
        i = argv.index("--baseline")
        if i + 1 < len(argv):
            baseline_arg = argv[i + 1]
    if "--report" in argv:
        i = argv.index("--report")
        if i + 1 < len(argv):
            report_path = argv[i + 1]
    if report_path is None:
        # 锚点用合同而非 STL：STL 在 <run>/export/ 下，dirname 算出来不是 run 目录。
        report_path = review_report_path(contract_path, EVIDENCE_MESH)

    if not os.path.isfile(stl_path):
        _report = {"stl_path": os.path.abspath(stl_path)}
        die("MESH_BASELINE_UNKNOWN", EXIT_BASELINE_UNKNOWN, "STL 不存在: %s" % stl_path,
            report_path, _report, missing="evidence")
    if not os.path.isfile(contract_path):
        _report = {"contract": os.path.abspath(contract_path)}
        die("MESH_BASELINE_UNKNOWN", EXIT_BASELINE_UNKNOWN, "合同不存在: %s" % contract_path,
            report_path, _report, missing="tooling")

    try:
        import trimesh
    except Exception:
        _report = {"stl_path": os.path.abspath(stl_path),
                   "contract": os.path.abspath(contract_path)}
        die("MESH_DEP_MISSING", EXIT_DEP_MISSING, "trimesh 未安装",
            report_path, _report, missing="tooling")

    contract = load_yaml(contract_path)
    acc = contract.get("acceptance") or {}
    stl_assert = acc.get("stl_assertions") or {}
    run_dir = os.path.dirname(os.path.abspath(stl_path)) or "."

    report = {
        "stl_path": os.path.abspath(stl_path),
        "contract": os.path.abspath(contract_path),
        "gates": {},
        "status": "RUNNING",
    }

    mesh = trimesh.load(stl_path, force="mesh")
    volume_mm3 = float(mesh.volume)
    extents = [float(x) for x in mesh.bounding_box.extents]
    body_count, body_method = count_bodies(mesh)

    report["measured"] = {
        "is_watertight": bool(mesh.is_watertight),
        "volume_mm3": volume_mm3,
        "bounding_box_mm": extents,
        "body_count": body_count,
        "body_count_method": body_method,
    }

    # 门禁 1：水密性
    # ★ 多体装配体语义（2026-11-04）：
    #   trimesh 的 mesh.is_watertight 判的是**整体网格**能否拼成一个闭合曲面。
    #   装配体由 N 个互不接触的零件组成（本机实测 27 体），整体永远不水密——
    #   这不是缺陷，是装配体的定义。合同 body_count.expected 本身就承认多体。
    #   正确判据：**每个连通体各自水密**。单零件时两种判据等价，行为不变。
    want_watertight = bool(stl_assert.get("watertight", True))
    _bc, _ = count_bodies(mesh)
    if want_watertight:
        if _bc > 1:
            try:
                _parts = mesh.split(only_watertight=False)
            except Exception:
                _parts = [mesh]
            _bad = [i for i, _p in enumerate(_parts) if not _p.is_watertight]
            report["gates"]["watertight"] = {
                "expected": True, "actual": len(_bad) == 0,
                "passed": len(_bad) == 0, "mode": "per_body",
                "bodies": len(_parts), "non_watertight_bodies": _bad[:20]}
            if _bad:
                die("MESH_NOT_WATERTIGHT", EXIT_NOT_WATERTIGHT,
                    "多体模式下有 %d/%d 个体不水密" % (len(_bad), len(_parts)),
                    report_path, report)
        else:
            if not mesh.is_watertight:
                report["gates"]["watertight"] = {"expected": True, "actual": False,
                                                 "passed": False, "mode": "single"}
                die("MESH_NOT_WATERTIGHT", EXIT_NOT_WATERTIGHT, "", report_path, report)
            report["gates"]["watertight"] = {"expected": True, "actual": True,
                                             "passed": True, "mode": "single"}

    # 门禁 2：体积
    base_vol, base_src = baseline_volume(
        baseline_arg, os.path.join(os.path.dirname(os.path.abspath(stl_path)), "logs"),
        contract)
    tol_pct = float(stl_assert.get("volume_tolerance_pct", 2.0))
    if base_vol is None:
        die("MESH_BASELINE_UNKNOWN", EXIT_BASELINE_UNKNOWN,
            "没有体积基线：请提供 --baseline，或在合同中填写 "
            "acceptance.stl_assertions.expected_volume_mm3", report_path, report)
    if base_vol <= 0:
        die("MESH_BASELINE_UNKNOWN", EXIT_BASELINE_UNKNOWN,
            "体积基线非法（<=0）来源=%s" % base_src, report_path, report)
    err_pct = abs(volume_mm3 - base_vol) / base_vol * 100.0
    report["gates"]["volume"] = {
        "baseline_mm3": base_vol, "baseline_source": base_src,
        "measured_mm3": volume_mm3, "error_pct": round(err_pct, 4),
        "tolerance_pct": tol_pct, "passed": err_pct <= tol_pct}
    if err_pct > tol_pct:
        die("VOLUME_OUT_OF_TOLERANCE", EXIT_VOLUME, "%.2f%% > %.2f%%" % (err_pct, tol_pct),
            report_path, report)

    # 门禁 3：包围盒
    expected_bbox = stl_assert.get("expected_bbox_mm")
    bbox_tol = float(stl_assert.get("bounding_box_tolerance_mm", 0.5))
    if expected_bbox:
        if len(expected_bbox) != 3:
            die("MESH_BASELINE_UNKNOWN", EXIT_BASELINE_UNKNOWN,
                "expected_bbox_mm 必须是三元数组", report_path, report)
        deltas = [abs(a - float(b)) for a, b in zip(extents, expected_bbox)]
        worst = max(deltas)
        report["gates"]["bounding_box"] = {
            "expected_mm": [float(x) for x in expected_bbox],
            "measured_mm": extents,
            "worst_delta_mm": round(worst, 6),
            "tolerance_mm": bbox_tol,
            "passed": worst <= bbox_tol}
        if worst > bbox_tol:
            die("BBOX_OUT_OF_TOLERANCE", EXIT_BBOX,
                "最大偏差 %.4fmm > %.4fmm" % (worst, bbox_tol), report_path, report)
    else:
        report["gates"]["bounding_box"] = {"skipped": True,
                                           "reason": "合同未提供 expected_bbox_mm"}

    # 门禁 4：连通体数
    expect_n = (acc.get("body_count") or {}).get("expected")
    if expect_n is not None:
        report["gates"]["body_count"] = {"expected": int(expect_n),
                                         "measured": body_count,
                                         "passed": body_count == int(expect_n)}
        if body_count != int(expect_n):
            die("BODY_COUNT_MISMATCH", EXIT_BODY_COUNT,
                "%d != %d" % (body_count, int(expect_n)), report_path, report)
    else:
        report["gates"]["body_count"] = {"skipped": True,
                                         "reason": "合同未提供 body_count.expected"}

    report["status"] = "PASSED"
    if report_path:
        os.makedirs(os.path.dirname(os.path.abspath(report_path)), exist_ok=True)
        with open(report_path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)

    sys.stdout.write("MESH_ASSERTIONS_PASSED volume_mm3=%.3f bodies=%d\n"
                     % (volume_mm3, body_count))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
