# -*- coding: utf-8 -*-
"""check_dof.py — 机构能动性验证的执行器（原生 COM，不经过宏）

判定逻辑在 `dof_judge.py`（纯函数 + 五分支离线夹具），本文件只负责「驱动」：

    SetTransformAndSolve2 驱动 → GetTotalTransform 直读位姿 → 交给 dof_judge 判

位姿是直接读出来的，不经过"写日志再正则解析"那一层。

## 判定（退出码 70-79 号段）

    DOF_OK / DOF_NO_TRANSMIT / DOF_NO_RESPONSE / DOF_SOLVE_UNSTABLE /
    DOF_DRIVER_FIXED / DOF_NO_PARAM / DOF_EXEC_FAILED

## 用法

    python scripts/check_dof.py <assembly.SLDASM> <cad_job.yaml>
                               [--out-dir DIR] [--angle 10]
                               [--skip-control] [--report out.json]

    python scripts/check_dof.py --selftest      # 不连 SW
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import sw_native as N  # noqa: E402
import logio  # noqa: E402  证据文件名的唯一真源
import dof_judge as C  # noqa: E402  纯判定逻辑复用，避免两套判据漂移

EXIT_OK = C.EXIT_OK
EXIT_NO_TRANSMIT = C.EXIT_NO_TRANSMIT
EXIT_NO_RESPONSE = C.EXIT_NO_RESPONSE
EXIT_DRIVER_FIXED = C.EXIT_DRIVER_FIXED
EXIT_NO_PARAM = C.EXIT_NO_PARAM
EXIT_EXEC_FAILED = C.EXIT_EXEC_FAILED

SW_DOC_ASSEMBLY = 2


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------
def rot_axis_row(idx: int, angle_deg: float):
    """绕坐标轴旋转的 3x3（行主序）。"""
    t = math.radians(float(angle_deg))
    c, s = math.cos(t), math.sin(t)
    if idx == 0:      # x
        return [[1, 0, 0], [0, c, -s], [0, s, c]]
    if idx == 1:      # y
        return [[c, 0, s], [0, 1, 0], [-s, 0, c]]
    return [[c, -s, 0], [s, c, 0], [0, 0, 1]]   # z


def _matmul3(A, B):
    return [[sum(A[i][k] * B[k][j] for k in range(3)) for j in range(3)]
            for i in range(3)]


def _matvec3(A, v):
    return [sum(A[i][k] * v[k] for k in range(3)) for i in range(3)]


def rotate_transform(a16, idx: int, angle_deg: float, pivot_mm):
    """把 16 元位姿数组绕「过 pivot 的轴」转 angle 度，返回新的 16 元数组。

    R_new = R_axis · R_cur
    t_new = pivot + R_axis · (t_cur − pivot)

    全程在**数学矩阵**层面做，序列化交给 `matrix_to_array`——
    数组的旋转块是列主序（`array_to_matrix` 的注释），直接按下标拼矩阵必错。
    """
    Rax = rot_axis_row(idx, angle_deg)
    Rcur, t = N.array_to_matrix(a16)
    Rnew = _matmul3(Rax, Rcur)
    p = [float(pivot_mm[0]) / 1000.0, float(pivot_mm[1]) / 1000.0,
         float(pivot_mm[2]) / 1000.0]
    d = _matvec3(Rax, [t[i] - p[i] for i in range(3)])
    scale = float(a16[12]) if a16[12] else 1.0
    return N.matrix_to_array(Rnew, [p[i] + d[i] for i in range(3)], scale)


def rz_of(a16) -> float:
    """从位姿数组取绕 Z 的角度（度）。列主序读法，与宏模板一致。"""
    return N.rot_z_deg(a16)


def snapshot(comps):
    """[(name, comp)] → {name: {t, rz, fixed}}。名字带 -N 后缀，与宏版日志一致。"""
    out = {}
    for name, comp in comps:
        a = N.comp_total(comp)
        if not a:
            continue
        t = N.translation_mm(a)
        if not N._finite(t):
            continue
        fixed = N._prop(comp, "IsFixed")
        if fixed is None:
            try:
                fixed = bool(comp.IsFixed())
            except Exception:
                fixed = False
        out[str(name)] = {"t": tuple(round(v, 4) for v in t),
                          "rz": round(rz_of(a), 4), "fixed": bool(fixed)}
    return out


def diff_mm(before, after):
    """两组快照之间每个组件的最大位移（毫米）。"""
    rows = {}
    for name, b in before.items():
        a = after.get(name)
        if not a:
            continue
        d = C._dist(b["t"], a["t"])
        if d > 1e-9:
            rows[name] = round(d, 4)
    return rows


# ---------------------------------------------------------------------------
# 一次探针（原生）
# ---------------------------------------------------------------------------
def _open_asm(sw, path):
    """打开装配体并返回 (doc, asm)。用 IActiveDoc2 确认，不信返回值。"""
    try:
        sw.OpenDoc6(path, SW_DOC_ASSEMBLY, 1, "", 0, 0)
    except Exception as exc:
        raise RuntimeError("OpenDoc6 失败：%s" % exc)
    doc = sw.IActiveDoc2
    if doc is None:
        raise RuntimeError("打开后拿不到 IActiveDoc2")
    if doc.GetType() != SW_DOC_ASSEMBLY:
        raise RuntimeError("打开的不是装配体（GetType=%s）" % doc.GetType())
    return doc, doc.QueryInterface(N.load_typelib().IAssemblyDoc)


def run_once(sw, params, asm_src, probe_dir, tag, angle, tol):
    """跑一次探针，返回与 check_dof.parse_log 同形的字典。"""
    os.makedirs(probe_dir, exist_ok=True)
    copy = os.path.join(probe_dir, "asm_%s_%s.SLDASM"
                        % (tag, time.strftime("%H%M%S")))
    shutil.copy2(asm_src, copy)

    doc, asm = _open_asm(sw, copy)
    N.activate_doc(sw, N.doc_title(doc))
    N.resolve_lightweight(doc)
    N.rebuild(doc)

    cl = N.components(asm, doc=doc)
    comps = []
    for c in cl:
        comps.append((str(N._prop(c, "Name2") or ""), c))

    driver_base = str(params.get("driver") or "")
    target = None
    for name, comp in comps:
        if name == driver_base or N.comp_base(name) == N.comp_base(driver_base):
            target = (name, comp)
            break

    out = {"before": {}, "after": {}, "summary": None, "applied": None,
           "fatal": [], "copy": copy, "angle": angle, "tag": tag}
    if target is None:
        out["fatal"].append("驱动件 %r 不在组件清单里（现有：%s）"
                            % (driver_base, ", ".join(n for n, _ in comps)))
        return out

    before = snapshot(comps)
    out["before"] = before
    dname, dcomp = target

    if before.get(dname, {}).get("fixed"):
        out["fatal"].append("驱动件 %s 是固定件（DOF_DRIVER_FIXED）" % dname)
        out["driver_fixed"] = True
        out["after"] = before
        return out

    a16 = N.comp_total(dcomp)
    if not a16:
        out["fatal"].append("驱动件 %s 读不到位姿" % dname)
        return out

    idx = C.axis_index(params.get("axis", "z"))
    if idx is None:
        out["fatal"].append("axis 必须是 x/y/z 或非零三元向量")
        return out
    pivot = params.get("pivot") or [0.0, 0.0, 0.0]
    if len(pivot) != 3:
        out["fatal"].append("pivot 必须是 [x, y, z] 三元数组")
        return out

    new16 = rotate_transform(a16, idx, angle, pivot)
    xf = N.make_transform(sw, new16)
    if xf is None:
        out["fatal"].append("CreateTransform 返回 None")
        return out
    moved = False
    for name, fn in (("SetTransformAndSolve2",
                      lambda: dcomp.SetTransformAndSolve2(xf)),
                     ("Transform2", lambda: setattr(dcomp, "Transform2", xf))):
        try:
            fn()
            moved = True
            out["applied"] = "%s angle=%.3f axis=%d pivot=%s" % (
                name, angle, idx, ",".join("%.2f" % v for v in pivot))
            break
        except Exception as exc:
            out["fatal"].append("%s 失败：%s" % (name, exc))
    if not moved:
        return out

    # ★ 这里**不能**再 ForceRebuild3（宏版 diag2 实验的同一条教训）：
    #   SetTransformAndSolve2 自己已经解过配合了；再补一次重建，求解器会从零
    #   重解并直接退回装配体里保存的参考构型——驱动等于白做。实测：加了重建
    #   → 只有驱动件动、其余纹丝不动（假 DOF_NO_TRANSMIT）；去掉 → 全体跟动。
    after = snapshot(comps)
    out["after"] = after
    out["moved"] = diff_mm(before, after)
    out["summary"] = "DOF_NATIVE tag=%s driver=%s angle=%.3f" % (tag, dname, angle)

    try:
        N.activate_doc(sw, N.doc_title(doc))
    except Exception:
        pass
    return out


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("asm", nargs="?")
    ap.add_argument("contract", nargs="?")
    ap.add_argument("--out-dir")
    ap.add_argument("--report")
    ap.add_argument("--angle", type=float)
    ap.add_argument("--skip-control", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()
    if not args.asm or not args.contract:
        sys.stderr.write(__doc__ or "")
        return EXIT_NO_PARAM
    if not os.path.isfile(args.asm):
        # B-SW7 根治：装配体缺失也落盘，而不是裸 return（下游会误读为「没跑」）
        logio.write_judge_absent(
            logio.review_report_path(args.contract, logio.EVIDENCE_DOF)
            if args.contract else None,
            "DOF_ASM_MISSING", "DOF_ASM_MISSING",
            "装配体不存在：%s" % args.asm, kind="evidence",
            missing={"artifact": "assembly_sldasm"})
        sys.stderr.write("ERROR 装配体不存在：%s\n" % args.asm)
        return EXIT_EXEC_FAILED
    if not os.path.isfile(args.contract):
        logio.write_judge_absent(
            logio.review_report_path(args.contract, logio.EVIDENCE_DOF),
            "DOF_CONTRACT_MISSING", "DOF_CONTRACT_MISSING",
            "合同不存在：%s" % args.contract, kind="tooling",
            missing={"artifact": "cad_job"})
        sys.stderr.write("ERROR 合同不存在：%s\n" % args.contract)
        return EXIT_NO_PARAM
    if not args.report:
        # 不传也落盘：这份报告是 assemble_report 的能动性证据。
        args.report = logio.review_report_path(args.contract, logio.EVIDENCE_DOF)

    params, err = C.load_params(args.contract)
    if err:
        # B-SW7 根治：配置读不出也落盘，而不是裸 return
        logio.write_judge_absent(args.report, "DOF_PARAM_MISSING",
                                 "DOF_PARAM_MISSING", str(err), kind="tooling",
                                 missing={"artifact": "cad_job"})
        sys.stderr.write("ERROR %s\n" % err)
        return EXIT_EXEC_FAILED
    if not params or not params.get("driver"):
        logio.write_judge_absent(args.report, "DOF_NO_PARAM",
                                 "DOF_NO_PARAM",
                                 "合同未声明 acceptance.dof_probe.driver，无从校验",
                                 kind="tooling",
                                 missing={"missing_config": "acceptance.dof_probe.driver"})
        print("DOF_NO_PARAM 合同未声明 acceptance.dof_probe.driver，无从校验")
        return EXIT_NO_PARAM

    angle = args.angle if args.angle is not None else float(params.get("angle_deg", 10))
    tol = float(params.get("tol_mm", 0.05))
    probe_dir = args.out_dir or os.path.join(
        os.path.dirname(os.path.abspath(args.asm)), "dof_probe_native")

    try:
        sw, how = N.connect()
    except Exception as exc:
        # B-SW7 根治：连不上 SW 也落盘，而不是裸 return
        logio.write_judge_absent(args.report, "DOF_EXEC_FAILED", "DOF_EXEC_FAILED",
                                 "连不上 SW：%s" % exc, kind="tooling")
        print("DOF_EXEC_FAILED 连不上 SW：%s" % exc)
        return EXIT_EXEC_FAILED
    print("CONNECTED how=%s probe_dir=%s angle=%s tol=%s"
          % (how, probe_dir, angle, tol))

    try:
        drive = run_once(sw, params, args.asm, probe_dir, "drive", angle, tol)
        if drive["fatal"] and not drive.get("after"):
            for f in drive["fatal"]:
                print("FATAL %s" % f)
            print("DOF_EXEC_FAILED 驱动组没跑成")
            # B-SW7 根治：驱动组跑不成也落盘，而不是裸 return
            logio.write_judge_absent(
                args.report, "DOF_DRIVE_FAILED", "DOF_DRIVE_FAILED",
                "；".join(drive["fatal"]), kind="evidence",
                missing={"fatal": drive["fatal"]})
            return EXIT_DRIVER_FIXED if drive.get("driver_fixed") else EXIT_EXEC_FAILED

        control = None
        if not args.skip_control:
            control = run_once(sw, params, args.asm, probe_dir, "control", 0.0, tol)
            if control["fatal"] and not control.get("after"):
                for f in control["fatal"]:
                    print("FATAL %s" % f)
                print("DOF_EXEC_FAILED 对照组没跑成")
                return EXIT_EXEC_FAILED
    except Exception as exc:
        print("DOF_EXEC_FAILED %s" % exc)
        return EXIT_EXEC_FAILED

    for tag, res in (("drive", drive), ("control", control)):
        if not res:
            continue
        print("[%s] angle=%.3f applied=%s" % (tag, res["angle"], res.get("applied")))
        for name in sorted(res["after"]):
            e = res["after"][name]
            print("  %-14s t=%s rz=%s fixed=%s"
                  % (name, ",".join("%.3f" % v for v in e["t"]), e["rz"], e["fixed"]))
        mm = res.get("moved") or {}
        if mm:
            print("  Δ(组内前后)=%s" % ", ".join("%s:%.3fmm" % (k, v)
                                            for k, v in sorted(mm.items())))

    result = C.judge_motion(
        drive, control, str(params.get("driver") or ""), tol,
        tol_deg=float(params.get("tol_deg", 1.0)),
        require_transmit=bool(params.get("require_transmit", True)),
        commanded_deg=angle)

    print()
    print("驱动件响应 = %.3fmm / %.3f°（命令 %.3f°）   其他件最大 %.3fmm / %.3f°"
          % (result["driver_response_mm"], result["driver_response_deg"],
             angle, result["max_other_mm"], result["max_other_deg"]))
    print("跟动=%s   模式=%s（require_transmit=%s）"
          % (result["moved_others"], result["mode"],
             result["require_transmit"]))
    for w in result["warnings"]:
        print("WARN %s" % w)
    print("VERDICT %s" % result["verdict"])

    if args.report:
        os.makedirs(os.path.dirname(os.path.abspath(args.report)), exist_ok=True)
        with open(args.report, "w", encoding="utf-8") as fh:
            json.dump({"params": params, "angle": angle, "tol_mm": tol,
                       "drive": drive, "control": control, "result": result},
                      fh, ensure_ascii=False, indent=2)
        print("REPORT %s" % args.report)

    return C.EXIT_BY_VERDICT.get(result["verdict"], EXIT_EXEC_FAILED)


# ---------------------------------------------------------------------------
# 离线自检
# ---------------------------------------------------------------------------
def selftest() -> int:
    fails = []

    def check(label, cond, extra=""):
        print(("  ✓ " if cond else "  ✗ ") + label + (("  " + extra) if extra else ""))
        if not cond:
            fails.append(label)

    print("[1] 绕轴旋转不改变刚体形状（两点距离守恒）")
    a16 = N.matrix16((0, 0, 60), (10, 17.321, 8))
    new = rotate_transform(a16, 2, 25.0, (0, 0, 0))
    p1 = N.to_world_mm(a16, (-0.02, 0.0, 0.0))
    p2 = N.to_world_mm(a16, (0.02, 0.0, 0.0))
    q1 = N.to_world_mm(new, (-0.02, 0.0, 0.0))
    q2 = N.to_world_mm(new, (0.02, 0.0, 0.0))
    check("AB 长度守恒", abs(N.dist3(p1, p2) - N.dist3(q1, q2)) < 1e-9,
          "d0=%.6f d1=%.6f" % (N.dist3(p1, p2), N.dist3(q1, q2)))

    print("[2] 绕 pivot 旋转：pivot 上的点不动")
    piv = (10.0, 17.321, 8.0)
    r2 = rotate_transform(a16, 2, 30.0, piv)
    check("pivot 处位移为 0",
          N.dist3(N.translation_mm(r2), piv) < 1e-9,
          "%s" % (N.translation_mm(r2),))

    print("[3] 角度叠加：转 30° 再转 30° == 一次转 60°")
    once = rotate_transform(a16, 2, 60.0, (0, 0, 0))
    twice = rotate_transform(rotate_transform(a16, 2, 30.0, (0, 0, 0)),
                             2, 30.0, (0, 0, 0))
    check("位姿一致",
          max(abs(once[i] - twice[i]) for i in range(16)) < 1e-9,
          "maxΔ=%.2e" % max(abs(once[i] - twice[i]) for i in range(16)))

    print("[4] rz 读回")
    check("rz=60", abs(rz_of(a16) - 60.0) < 1e-6, "%.6f" % rz_of(a16))
    check("rz=90", abs(rz_of(rotate_transform(a16, 2, 30.0, (0, 0, 0))) - 90.0) < 1e-6)

    print("[5] 判定表与 check_dof 完全一致（同一个门禁，不能两套判据）")
    for k in ("DOF_OK", "DOF_NO_TRANSMIT", "DOF_NO_RESPONSE",
              "DOF_SOLVE_UNSTABLE", "DOF_DRIVER_FIXED"):
        check("EXIT_BY_VERDICT 覆盖 %s" % k, k in C.EXIT_BY_VERDICT)
    check("DOF_OK → 0", C.EXIT_BY_VERDICT["DOF_OK"] == 0)

    print("[6] 快照差分")
    b = {"a": {"t": (0, 0, 0), "rz": 0, "fixed": False}}
    af = {"a": {"t": (0, 0, 3), "rz": 0, "fixed": False}}
    check("差分 3mm", abs(diff_mm(b, af)["a"] - 3.0) < 1e-9)
    check("无变化不出行", diff_mm(b, b) == {})

    print()
    if fails:
        print("DOF_NATIVE_SELFTEST_FAILED %d 项" % len(fails))
        return 1
    print("DOF_NATIVE_SELFTEST_OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
