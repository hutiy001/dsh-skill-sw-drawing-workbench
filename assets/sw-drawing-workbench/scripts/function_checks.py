#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
function_checks.py — W3.5 功能验算闸（v1.14.0，2026-11-04）

## 为什么必须存在

本轮（茶汤在线混合装置）我把几何画出来了、门禁跑绿了、STEP 也交付了，
但**一个工艺参数都没算过**：

    · 粉料 600 kg/h 对应的螺旋填充系数？ 未验算
    · 文丘里喉部 11 m/s 流速？          只画了 φ22，没算
    · 腔体停留时间 25 s？               容积/流量没算
    · 喷淋球 R1.5m×2 覆盖 3600mm？      没验

`dim_check` 关掉了事，合同里写段「由两道间接门禁约束」的理由——那是自证。

**结果：这个模型可能根本干不了它标称的活。**

## 这道闸做什么

把设计意图写成**可代入的公式**，用模型的实际几何尺寸算一遍，对不上就失败。

合同写法（`function_checks[]`）：

    function_checks:
      - name: 螺旋输送能力
        formula: "pi/4*(D^2-d^2)*S*n*fill*rho*3600"
        inputs:
          D:    {from: component_bbox, component: 输送管, axis: diameter, scale: 1e-3}
          d:    {value: 0.060}
          S:    {value: 0.150}
          n:    {from: parameters, key: convey_speed_rpm, scale: 1/60}
          fill: {value: 0.42}
          rho:  {value: 532}
        expect: {value: 600, unit: kg/h, tol_pct: 12}

`inputs` 三种来源：
  · `value`              —— 直接给数
  · `from: parameters`   —— 取合同 parameters[key].value
  · `from: component_bbox` —— 从零件 STEP 的包围盒取尺寸（能抓「画小了」）

## 安全

`formula` 用**受限 eval**：只允许数字、四则、幂、括号、和 math 里的白名单函数。
禁止 `__`、属性访问、import、调用任意对象。这不是沙箱，是「防手滑」，
但足以挡住「公式里塞了代码」。

用法:
    python scripts/function_checks.py <cad_job.yaml> [--parts-dir <目录>]
                                      [--report <out.json>] [--selftest]

退出码:
    0   全部验算通过
    140 有验算不通过（FUNCTION_CHECK_FAILED）
    141 合同没声明 function_checks（FUNCTION_CHECK_MISSING）
    142 公式/输入非法（FUNCTION_CHECK_INVALID）
    143 依赖缺失
"""

from __future__ import annotations

import json
import math
import os
import re
import sys

EXIT_OK = 0
EXIT_FAILED = 140
EXIT_MISSING = 141
EXIT_INVALID = 142
EXIT_DEP = 143

# 白名单函数（受限 eval 用）
_SAFE = {
    "pi": math.pi, "e": math.e,
    "sqrt": math.sqrt, "sin": math.sin, "cos": math.cos, "tan": math.tan,
    "asin": math.asin, "acos": math.acos, "atan": math.atan, "atan2": math.atan2,
    "radians": math.radians, "degrees": math.degrees,
    "log": math.log, "log10": math.log10, "exp": math.exp,
    "hypot": math.hypot, "fabs": math.fabs,
    "abs": abs, "min": min, "max": max, "round": round, "pow": pow,
}

# 允许出现在公式里的字符（先粗筛，再逐 token 校验）
_ALLOWED_TOKEN = re.compile(r"^[A-Za-z_][A-Za-z_0-9]*$")


def _safe_eval(expr: str, env: dict) -> float:
    """受限表达式求值。

    只允许：数字、变量名（来自 env 或 _SAFE）、+ - * / ** % ( ) . ,
    拒绝：下划线开头或含 __ 的名字、属性访问（a.b）、下标、lambda 等。
    """
    if not isinstance(expr, str) or not expr.strip():
        raise ValueError("公式为空")
    s = expr.strip()
    if "__" in s:
        raise ValueError("公式含 __（禁止）")
    # 收集所有标识符，逐个校验
    for tok in re.findall(r"[A-Za-z_][A-Za-z_0-9]*", s):
        if tok.startswith("_"):
            raise ValueError("标识符不得以 _ 开头: %s" % tok)
        if tok not in env and tok not in _SAFE:
            raise ValueError("未知标识符: %s" % tok)
    # 只允许安全字符
    if re.search(r"[^0-9A-Za-z_\s\+\-\*/%\(\)\.,]", s):
        bad = re.findall(r"[^0-9A-Za-z_\s\+\-\*/%\(\)\.,]", s)
        raise ValueError("公式含非法字符: %r" % bad[:5])
    scope = dict(_SAFE)
    scope.update({k: float(v) for k, v in env.items()})
    return float(eval(s, {"__builtins__": {}}, scope))


def _read_yaml(path: str) -> dict:
    import yaml
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _component_dims(parts_dir: str, name: str) -> dict:
    """取零件 STEP 的包围盒，返回 {x,y,z,diameter,maxdim,volume}。

    diameter 取「最大两轴的平均」，用于圆筒类零件的直径估算。
    """
    import glob
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from build123d import import_step

    base = str(name).split("_")[0]
    cand = None
    for ext in ("*.STEP", "*.STP", "*.step", "*.stp"):
        for p in glob.glob(os.path.join(parts_dir, ext)):
            if p.upper().endswith(".PREV"):
                continue
            stem = os.path.splitext(os.path.basename(p))[0]
            if stem == base or stem.startswith(base):
                cand = p
                break
        if cand:
            break
    if not cand:
        raise ValueError("找不到零件 STEP: %s（目录 %s）" % (base, parts_dir))
    sh = import_step(cand)
    bb = sh.bounding_box()
    dims = sorted([bb.size.X, bb.size.Y, bb.size.Z])
    return {"x": bb.size.X, "y": bb.size.Y, "z": bb.size.Z,
            "diameter": (dims[1] + dims[0]) / 2.0,
            "maxdim": dims[2], "minortwo": dims[0],
            "volume": float(sh.volume)}


def resolve_inputs(spec: dict, contract: dict, parts_dir: str) -> dict:
    """把 inputs 声明解析成数值。"""
    env = {}
    for key, item in (spec.get("inputs") or {}).items():
        if not isinstance(item, dict):
            env[key] = float(item)
            continue
        if "value" in item:
            env[key] = float(item["value"]) * float(item.get("scale", 1.0))
            continue
        src = str(item.get("from") or "")
        scale = float(item.get("scale", 1.0))
        if src == "parameters":
            k = item.get("key")
            p = (contract.get("parameters") or {}).get(k)
            if not isinstance(p, dict) or "value" not in p:
                raise ValueError("parameters.%s 不存在或无 value" % k)
            env[key] = float(p["value"]) * scale
            continue
        if src == "component_bbox":
            if not parts_dir:
                raise ValueError("需要 --parts-dir 才能读 component_bbox")
            d = _component_dims(parts_dir, item.get("component"))
            ax = str(item.get("axis") or "diameter")
            if ax not in d:
                raise ValueError("未知 axis=%s（可选 %s）" % (ax, sorted(d)))
            env[key] = float(d[ax]) * scale
            continue
        raise ValueError("未知输入来源 from=%r" % src)
    return env


def run_checks(contract: dict, parts_dir: str = None) -> dict:
    """返回 {status, checks[], errors[]}。不抛异常。"""
    out = {"status": "PASSED", "checks": [], "errors": []}
    specs = contract.get("function_checks")
    if not isinstance(specs, list) or not specs:
        out["status"] = "MISSING"
        return out

    for i, spec in enumerate(specs):
        name = str(spec.get("name") or "check#%d" % i)
        rec = {"name": name}
        try:
            env = resolve_inputs(spec, contract, parts_dir)
            rec["inputs"] = {k: round(v, 6) for k, v in env.items()}
            expr = spec.get("formula")
            got = _safe_eval(expr, env)
            rec["formula"] = expr
            rec["computed"] = round(got, 6)
        except Exception as exc:
            rec["passed"] = False
            rec["error"] = "%s: %s" % (type(exc).__name__, exc)
            out["checks"].append(rec)
            out["errors"].append("%s -> %s" % (name, rec["error"]))
            out["status"] = "INVALID"
            continue

        exp = spec.get("expect") or {}
        try:
            want = float(exp.get("value"))
        except (TypeError, ValueError):
            rec["passed"] = False
            rec["error"] = "expect.value 缺失或非数值"
            out["checks"].append(rec)
            out["errors"].append("%s -> expect.value 非法" % name)
            out["status"] = "INVALID"
            continue

        tol = float(exp.get("tol_pct", 10.0))
        err = abs(got - want) / abs(want) * 100.0 if want else abs(got)
        rec.update({"expect": want, "unit": exp.get("unit", ""),
                    "tol_pct": tol, "error_pct": round(err, 3),
                    "passed": err <= tol})
        out["checks"].append(rec)
        if not rec["passed"]:
            out["errors"].append(
                "%s: 算得 %.4g %s，设计要求 %.4g，偏差 %.2f%% > %.1f%%"
                % (name, got, exp.get("unit", ""), want, err, tol))
            if out["status"] == "PASSED":
                out["status"] = "FAILED"

    return out


def selftest() -> int:
    """正反用例：证明这道闸真能拦住「模型干不了活」。"""
    ok = True

    # 正例：简单公式，输入直接给
    c_ok = {"function_checks": [{
        "name": "流量验算",
        "formula": "Q/A",
        "inputs": {"Q": {"value": 15 / 3600.0}, "A": {"value": math.pi / 4 * 0.022 ** 2}},
        "expect": {"value": 10.96, "unit": "m/s", "tol_pct": 2.0},
    }]}
    r = run_checks(c_ok, None)
    if r["status"] != "PASSED":
        sys.stderr.write("  selftest 正例失败: %s\n" % r["errors"])
        ok = False

    # 反例 1：结果对不上（模拟「喉部画成 φ30，流速只有 5.9 m/s」）
    c_bad = {"function_checks": [{
        "name": "喉部流速",
        "formula": "Q/A",
        "inputs": {"Q": {"value": 15 / 3600.0}, "A": {"value": math.pi / 4 * 0.030 ** 2}},
        "expect": {"value": 10.96, "unit": "m/s", "tol_pct": 5.0},
    }]}
    r = run_checks(c_bad, None)
    if r["status"] == "PASSED":
        sys.stderr.write("  selftest 反例1失败：流速偏差没被检出\n")
        ok = False

    # 反例 2：公式里有代码注入必须被拒
    c_inj = {"function_checks": [{
        "name": "注入测试",
        "formula": "__import__('os').system('echo hi')",
        "inputs": {},
        "expect": {"value": 1},
    }]}
    r = run_checks(c_inj, None)
    if r["status"] != "INVALID":
        sys.stderr.write("  selftest 反例2失败：代码注入没被拒\n")
        ok = False

    # 反例 3：引用不存在的参数
    c_param = {"function_checks": [{
        "name": "缺参数",
        "formula": "x*2",
        "inputs": {"x": {"from": "parameters", "key": "不存在的键"}},
        "expect": {"value": 10},
    }]}
    r = run_checks(c_param, None)
    if r["status"] != "INVALID":
        sys.stderr.write("  selftest 反例3失败：缺参数没被检出\n")
        ok = False

    # 反例 4：合同没声明 function_checks → MISSING（不能静默通过）
    r = run_checks({"acceptance": {}}, None)
    if r["status"] != "MISSING":
        sys.stderr.write("  selftest 反例4失败：未声明验算却判通过\n")
        ok = False

    if ok:
        sys.stdout.write("FUNCTION_SELFTEST_OK (1 正例 + 4 反例)\n")
        return EXIT_OK
    sys.stdout.write("FUNCTION_SELFTEST_FAILED\n")
    return 1


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        return selftest()
    if not argv:
        sys.stderr.write(__doc__ or "")
        return EXIT_INVALID

    contract_path = None
    parts_dir = None
    report = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--parts-dir" and i + 1 < len(argv):
            parts_dir = argv[i + 1]; i += 2
        elif a == "--report" and i + 1 < len(argv):
            report = argv[i + 1]; i += 2
        elif a.startswith("--"):
            sys.stderr.write("未知参数: %s\n" % a); return EXIT_INVALID
        else:
            contract_path = a; i += 1

    if not contract_path or not os.path.isfile(contract_path):
        sys.stderr.write("ERROR 合同不存在: %s\n" % contract_path)
        return EXIT_INVALID

    contract = _read_yaml(contract_path)
    res = run_checks(contract, parts_dir)

    if report:
        os.makedirs(os.path.dirname(os.path.abspath(report)) or ".", exist_ok=True)
        with open(report, "w", encoding="utf-8") as fh:
            json.dump(res, fh, ensure_ascii=False, indent=2)

    for c in res["checks"]:
        flag = "OK  " if c.get("passed") else "FAIL"
        if c.get("error"):
            print("  %s %-22s %s" % (flag, c["name"], c["error"]))
        else:
            print("  %s %-22s 算得 %10.4f %-6s 要求 %8.4f  偏差 %6.2f%% (容差 %.1f%%)"
                  % (flag, c["name"], c.get("computed", 0), c.get("unit", ""),
                     c.get("expect", 0), c.get("error_pct", 0),
                     c.get("tol_pct", 0)))

    if res["status"] == "PASSED":
        sys.stdout.write("FUNCTION_CHECKS_OK 共 %d 项全部通过\n" % len(res["checks"]))
        return EXIT_OK
    if res["status"] == "MISSING":
        sys.stderr.write(
            "ERROR FUNCTION_CHECK_MISSING: 合同没声明 function_checks。\n"
            "  这意味着「模型能不能干这个活」从未被验证过——\n"
            "  只证明了它能装配起来，没证明它能工作。\n"
            "  如果你的项目确实是纯结构件（无流体/传动/工艺要求），"
            "在合同里写 function_checks: [] 并说明理由。\n")
        return EXIT_MISSING
    if res["status"] == "INVALID":
        sys.stderr.write("ERROR FUNCTION_CHECK_INVALID: %d 项公式/输入非法\n"
                         % len(res["errors"]))
        return EXIT_INVALID
    sys.stderr.write("ERROR FUNCTION_CHECK_FAILED: %d 项不通过\n" % len(res["errors"]))
    return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
