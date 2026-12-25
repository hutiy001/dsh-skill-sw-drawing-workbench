#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
w5_detection.py — W5 装配体检测三件套统一入口（v1.19.0，2026-11-04）

## 教材依据

清华社《SolidWorks 2021》5.1.4 的顺序是：

    1. 间隙验证  (check_clearance.py)
    2. 干涉检查  (validate_interference.py — 已有)
    3. 孔对齐    (check_hole_alignment.py)

**顺序不是随意的**：间隙是「该贴上的没贴上」，干涉是「不该碰的碰了」，
孔对齐是「贴上了但螺栓穿不过」。三者查的是三种不同的失败模式，
教材把它们并列且按此顺序。

茶汤装置只做了第 2 件，于是 423mm/519mm 断口（间隙）漏检到交付。

## 为什么需要统一入口

三个闸分散调用时，容易只跑一两个就宣布「检测通过」——正是本工作台
过去的毛病。统一入口强制三件全跑，缺一即 FAIL，并落一份汇总报告。

用法:
    python scripts/w5_detection.py <cad_job.yaml> --run-dir <run>
                                   [--evidence <geometry_evidence.json>]
                                   [--interference-log <vba_exec.log>]
                                   [--report <json>]
    python scripts/w5_detection.py --selftest

退出码:
    0   W5_DETECTION_OK（三件全过）
    190 W5_DETECTION_FAILED（至少一件失败）
    191 W5_DETECTION_INCOMPLETE（有件没跑 / 证据缺失）
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable

EXIT_OK = 0
EXIT_FAILED = 190
EXIT_INCOMPLETE = 191

# 教材 5.1.4 的固有顺序，不许调换
TRIPLET = [
    ("clearance", "check_clearance.py", "间隙验证"),
    ("interference", "validate_interference.py", "干涉检查"),
    ("hole_alignment", "check_hole_alignment.py", "孔对齐"),
]


def _run(script, args, timeout=300):
    try:
        r = subprocess.run([PY, os.path.join(HERE, script)] + args,
                           capture_output=True, text=True, timeout=timeout)
        out = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()
        return {"rc": r.returncode, "last": out[-1] if out else "",
                "all": out[-3:]}
    except subprocess.TimeoutExpired:
        return {"rc": -1, "last": "TIMEOUT", "all": []}
    except Exception as exc:
        return {"rc": -1, "last": "%s: %s" % (type(exc).__name__, str(exc)[:60]),
                "all": []}


def run_all(contract_path: str, run_dir: str, evidence: str = None,
            interference_log: str = None, report: str = None) -> dict:
    """按教材顺序跑三件套。返回 {status, items[], missing[]}。"""
    out = {"status": "PASSED", "items": [], "missing": [],
           "order": [x[0] for x in TRIPLET]}

    # 证据文件（间隙验证用）
    ev = evidence or os.path.join(run_dir, "review", "geometry_evidence.json")
    asm = os.path.join(run_dir, "assembly.SLDASM")
    log = interference_log or os.path.join(run_dir, "logs", "vba_exec.log")

    for key, script, label in TRIPLET:
        if key == "clearance":
            if not os.path.isfile(ev):
                out["items"].append({"key": key, "label": label,
                                     "status": "MISSING",
                                     "reason": "缺几何证据 %s" % ev})
                out["missing"].append(key)
                continue
            args = [contract_path, "--evidence", ev]
        elif key == "interference":
            # ★ 2026-11-04 真实项目实测：probe_interference.py 用
            #   ExportResults 绕过 VBA 日志，把结论写在
            #   review/interference_probe.json（如 count=0 / max_volume=0）。
            #   而 validate_interference.py 只认 vba_exec.log 的两行文本——
            #   茶汤装置的 vba_exec.log 是空的，于是同一个装配体被判
            #   INTERFERENCE_RESULT_MISSING（证据源断裂）。
            #   统一入口优先采信 JSON 证据；没有 JSON 再退回日志文本。
            probe_json = os.path.join(run_dir, "review",
                                      "interference_probe.json")
            if os.path.isfile(probe_json):
                try:
                    with open(probe_json, "r", encoding="utf-8") as fh:
                        pd = json.load(fh)
                    cnt = int(pd.get("count") or 0)
                    mx = float(pd.get("max_volume_mm3") or 0.0)
                    st = "OK" if cnt == 0 and mx == 0.0 else "FAILED"
                    out["items"].append({
                        "key": key, "label": label, "status": st,
                        "rc": 0 if st == "OK" else 16,
                        "detail": "JSON证据 count=%d max=%.3f (%s)"
                                  % (cnt, mx, pd.get("volume_source", "?")),
                        "source": "interference_probe.json"})
                    if st != "OK":
                        out["status"] = "FAILED"
                    continue
                except Exception as exc:
                    out["items"].append({"key": key, "label": label,
                                         "status": "MISSING",
                                         "reason": "JSON证据解析失败 %s"
                                                   % str(exc)[:50]})
                    out["missing"].append(key)
                    continue
            if not os.path.isfile(log):
                out["items"].append({"key": key, "label": label,
                                     "status": "MISSING",
                                     "reason": "缺干涉日志 %s 且无 JSON 证据"
                                               % log})
                out["missing"].append(key)
                continue
            args = [asm, contract_path, "--log", log]
        else:
            args = [contract_path]

        r = _run(script, args)
        # 188 = CLEARANCE_NO_PAIRS（未声明该查哪些对）→ 归 INCOMPLETE，
        # 不是 FAILED：这是「检测没跑起来」，不是「检测不通过」。
        if r["rc"] == 188:
            st = "INCOMPLETE"
        else:
            st = "OK" if r["rc"] == 0 else "FAILED"
        out["items"].append({"key": key, "label": label, "status": st,
                             "rc": r["rc"], "detail": r["last"][:120]})
        if st != "OK":
            out["status"] = "FAILED"

    if out["missing"]:
        out["status"] = "INCOMPLETE"
    elif any(it["status"] == "INCOMPLETE" for it in out["items"]):
        # 有件没跑起来（如 clearance NO_PAIRS），也算 INCOMPLETE
        out["status"] = "INCOMPLETE"
        out["missing"].extend([it["key"] for it in out["items"]
                               if it["status"] == "INCOMPLETE"])

    if report:
        os.makedirs(os.path.dirname(os.path.abspath(report)) or ".", exist_ok=True)
        with open(report, "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
    return out


def selftest() -> int:
    """正反用例：证明三件套的顺序、缺件处理、汇总判定都有效。"""
    ok = True
    import tempfile
    import yaml

    tmp = tempfile.mkdtemp(prefix="w5_det_")
    # 造一份最小合同 + 假证据
    c = {
        "acceptance": {
            "clearance": {"max_gap_mm": 5.0, "min_gap_mm": 1.0,
                          "pairs": [["A", "B"]]},
            "hole_alignment": {"max_offset_mm": 0.2, "groups": [
                {"name": "G1", "expect_aligned": True, "holes": [
                    {"component": "A", "center": [0, 0, 0], "dia": 8.0},
                    {"component": "B", "center": [0, 0, 0], "dia": 8.0}]}]},
        },
    }
    cp = os.path.join(tmp, "c.yaml")
    with open(cp, "w", encoding="utf-8") as fh:
        yaml.safe_dump(c, fh, allow_unicode=True)

    # 正例：两个孔/包围盒都对齐的假证据
    ev = {"components": [
        {"name": "A", "bbox_mm": [0, 0, 0, 10, 10, 10], "holes": []},
        {"name": "B", "bbox_mm": [10, 0, 0, 20, 10, 10], "holes": []},
    ]}
    ep = os.path.join(tmp, "ev.json")
    with open(ep, "w", encoding="utf-8") as fh:
        json.dump(ev, fh)

    # 干涉日志（0 干涉）
    logp = os.path.join(tmp, "vba_exec.log")
    with open(logp, "w", encoding="utf-8") as fh:
        fh.write("INTERFERENCE_COUNT=0\nINTERFERENCE_MAX_VOLUME_MM3=0.000000\n")

    # 用 --run-dir 指向 tmp，但 assembly.SLDASM 不存在——干涉闸会因为
    # 找不到装配体而失败。这里只验证「缺件」与「顺序」两条逻辑，
    # 不追求三件全绿（那需要真 SW 装配体，属在线自检）。
    r = run_all(cp, tmp, evidence=ep, interference_log=logp)
    if r["order"] != ["clearance", "interference", "hole_alignment"]:
        sys.stderr.write("  selftest 用例1失败：教材顺序被改\n")
        ok = False
    if len(r["items"]) != 3:
        sys.stderr.write("  selftest 用例2失败：三件没全跑\n")
        ok = False

    # 反例 1：证据缺失 → 必须 INCOMPLETE（不能算通过）
    r2 = run_all(cp, tmp, evidence=os.path.join(tmp, "nope.json"),
                 interference_log=logp)
    if r2["status"] != "INCOMPLETE" or "clearance" not in r2["missing"]:
        sys.stderr.write("  selftest 反例1失败：缺证据没被标 INCOMPLETE\n")
        ok = False

    # 反例 2：间隙违规（423mm 断口）→ 必须 FAILED
    ev2 = {"components": [
        {"name": "A", "bbox_mm": [0, 0, 0, 100, 100, 100], "holes": []},
        {"name": "B", "bbox_mm": [523, 0, 0, 623, 100, 100], "holes": []},
    ]}
    ep2 = os.path.join(tmp, "ev2.json")
    with open(ep2, "w", encoding="utf-8") as fh:
        json.dump(ev2, fh)
    r3 = run_all(cp, tmp, evidence=ep2, interference_log=logp)
    if r3["status"] == "PASSED":
        sys.stderr.write("  selftest 反例2失败：423mm 断口被判通过\n")
        ok = False

    # 反例 3：干涉日志缺失 → INCOMPLETE
    r4 = run_all(cp, tmp, evidence=ep,
                 interference_log=os.path.join(tmp, "nope.log"))
    if r4["status"] != "INCOMPLETE" or "interference" not in r4["missing"]:
        sys.stderr.write("  selftest 反例3失败：缺干涉日志没被标出\n")
        ok = False

    if ok:
        sys.stdout.write("W5_DETECTION_SELFTEST_OK (2 正例 + 3 反例)\n")
        return EXIT_OK
    sys.stdout.write("W5_DETECTION_SELFTEST_FAILED\n")
    return 1


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        return selftest()
    contract_p = run_dir = evidence = ilog = report = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--run-dir" and i + 1 < len(argv):
            run_dir = argv[i + 1]; i += 2
        elif a == "--evidence" and i + 1 < len(argv):
            evidence = argv[i + 1]; i += 2
        elif a == "--interference-log" and i + 1 < len(argv):
            ilog = argv[i + 1]; i += 2
        elif a == "--report" and i + 1 < len(argv):
            report = argv[i + 1]; i += 2
        elif a.startswith("--"):
            sys.stderr.write("未知参数: %s\n" % a); return EXIT_INCOMPLETE
        else:
            contract_p = a; i += 1
    if not contract_p or not run_dir:
        sys.stderr.write(__doc__ or ""); return EXIT_INCOMPLETE

    res = run_all(contract_p, run_dir, evidence, ilog, report)
    print("=" * 68)
    print("W5 装配体检测三件套（教材 5.1.4 顺序）")
    print("=" * 68)
    for it in res["items"]:
        # 纯 ASCII 标记：GBK 终端编不了 emoji（2026-11-05 交接前实测崩溃）
        mark = {"OK": "OK  ", "FAILED": "FAIL", "MISSING": "MISS",
                "INCOMPLETE": "INCP"}.get(it["status"], "?   ")
        print("  %s %-12s %-10s %s" % (mark, it["key"], it["label"],
                                        it.get("detail", it.get("reason", ""))[:64]))
    print()
    if res["status"] == "PASSED":
        sys.stdout.write("W5_DETECTION_OK 三件全过\n")
        return EXIT_OK
    if res["status"] == "INCOMPLETE":
        sys.stderr.write("ERROR W5_DETECTION_INCOMPLETE: 缺件 %s —— "
                         "三件套没跑全，不能算检测通过\n" % res["missing"])
        return EXIT_INCOMPLETE
    sys.stderr.write("ERROR W5_DETECTION_FAILED: 至少一件不通过\n")
    return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
