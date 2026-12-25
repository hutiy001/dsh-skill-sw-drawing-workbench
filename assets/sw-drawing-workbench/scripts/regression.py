#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
regression.py — 回归用例库（v1.15.0，2026-11-04）

## 为什么必须存在

这轮（v1.13 ~ v1.14）我改了 6 个 skill 脚本、加了 3 道闸、补了 8 个 selftest。
**如果这些改动引入新 bug，没有任何机制能发现。**

selftest 只能证明「每道闸对合成数据有效」，证明不了
**「改完之后，历史上真正跑成功的项目还跑得通」**。
这正是「修 A 坏 B」的盲区。

## 用例库里存什么（关键设计）

**不存大文件。** 茶汤装置项目的产物 13MB+（21 个零件 STEP + 4MB STL），
整个存进 skill 目录会让技能臃肿、也无法 review。

存的是「**可重放的判据 + 指纹**」：

    cases/tea_mixer/
      ├─ case.json          ← 用例元信息 + 期望值 + 产物 sha256
      ├─ inputs/
      │    ├─ cad_job.yaml          ← 合同（判据的真正来源）
      │    └─ feature_graph.json    ← IR
      └─ NOTES.md           ← 这个用例在防什么

**指纹的作用**：如果改动让合同/IR/配方的内容变了，指纹失配会立刻报出来，
提醒你「这个用例的前提变了，期望值可能该更新」——而不是静默通过。
如果改动只影响脚本逻辑、不动输入，指纹不变，回归结果应当完全一致。

## 三层判据

| 层 | 验什么 | 需要什么 |
|---|---|---|
| L1 离线 | 合同校验 / 配方 / 功能验算 / 阈值审计 / 自检 | 只要 `inputs/` 里的文本文件 |
| L2 几何 | 网格健康度 / 形状兑现 / 实体有效性 | 需要零件 STEP（可选，不随库分发） |
| L3 端到端 | 重建装配 + 干涉 + DOF | 需要 SW（只在有 SW 的机器上跑） |

默认只跑 L1（任何机器都能跑）；`--level 2/3` 逐层加深。

用法:
    python scripts/regression.py --list
    python scripts/regression.py --run                    # 跑 L1
    python scripts/regression.py --run --level 2 --parts-dir <目录>
    python scripts/regression.py --record <case_dir> --name <case> --inputs <dir>
    python scripts/regression.py --selftest

退出码:
    0  全部通过
    150 有回归失败
    151 用例库为空
    152 用例读取失败
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL_ROOT = os.path.dirname(HERE)
CASES_DIR = os.path.join(SKILL_ROOT, "regression_cases")
PY = sys.executable

EXIT_OK = 0
EXIT_FAILED = 150
EXIT_EMPTY = 151
EXIT_BAD_CASE = 152


def _sha16(path: str) -> str:
    if not os.path.isfile(path):
        return "MISSING"
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def list_cases() -> list:
    if not os.path.isdir(CASES_DIR):
        return []
    out = []
    for name in sorted(os.listdir(CASES_DIR)):
        d = os.path.join(CASES_DIR, name)
        meta = os.path.join(d, "case.json")
        if os.path.isdir(d) and os.path.isfile(meta):
            try:
                with open(meta, "r", encoding="utf-8") as fh:
                    m = json.load(fh)
            except Exception:
                m = {"name": name, "broken": True}
            m["_dir"] = d
            out.append(m)
    return out


def _run(script: str, args: list, timeout=600) -> tuple:
    """跑一个裁决脚本，返回 (ok, 摘要)。"""
    p = os.path.join(HERE, script)
    if not os.path.isfile(p):
        return False, "脚本不存在: %s" % script
    try:
        r = subprocess.run([PY, p] + args, capture_output=True,
                           text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "超时 >%ds" % timeout
    except Exception as exc:
        return False, str(exc)[:80]
    out = ((r.stdout or "") + (r.stderr or "")).strip()
    lines = [l for l in out.splitlines() if l.strip()]
    tail = lines[-1] if lines else ""
    return r.returncode == 0, tail[:100]


def run_case(case: dict, level: int = 1, parts_dir: str = None) -> dict:
    """跑一个用例，返回 {name, passed, checks[], fingerprint}"""
    name = case.get("name") or os.path.basename(case.get("_dir", "?"))
    d = case.get("_dir") or ""
    contract = os.path.join(d, "inputs", "cad_job.yaml")
    res = {"name": name, "passed": True, "checks": [], "fingerprint": {}}

    if case.get("broken"):
        res["passed"] = False
        res["checks"].append(("case.json", False, "用例元信息损坏"))
        return res
    if not os.path.isfile(contract):
        res["passed"] = False
        res["checks"].append(("inputs/cad_job.yaml", False, "合同缺失"))
        return res

    # ── 指纹对账：输入变了要提醒，不是失败（期望值可能本来就该更新）──
    expected_fp = case.get("fingerprint") or {}
    fp_notes = []
    for rel, want in expected_fp.items():
        got = _sha16(os.path.join(d, rel))
        res["fingerprint"][rel] = got
        if got != want:
            fp_notes.append("%s: 期望 %s 实际 %s" % (rel, want, got))
    if fp_notes:
        res["fingerprint_changed"] = fp_notes

    # ── L1：离线判据（任何机器都能跑）──
    checks = [
        ("合同校验", "validate_contract.py", [contract]),
        ("功能验算", "function_checks.py", [contract]),
    ]
    recipe = os.path.join(d, "inputs", "vba_recipe.json")
    if os.path.isfile(recipe):
        checks.append(("配方校验", "validate_recipe.py", [recipe]))

    for label, script, args in checks:
        ok, msg = _run(script, args)
        res["checks"].append((label, ok, msg))
        if not ok:
            res["passed"] = False

    # 期望值对账（用例声明「应当多少件/多少配合」）
    exp = case.get("expect") or {}
    if exp:
        try:
            import yaml
            with open(contract, "r", encoding="utf-8") as fh:
                c = yaml.safe_load(fh) or {}
        except Exception as exc:
            res["checks"].append(("期望值对账", False, str(exc)[:60]))
            res["passed"] = False
            c = {}
        if c:
            actual = {
                "components": len((c.get("assembly") or {}).get("components") or []) + 1,
                "mates": len((c.get("assembly") or {}).get("mates") or []),
                "function_checks": len(c.get("function_checks") or []),
            }
            bad = []
            for k, want in exp.items():
                if k in actual and actual[k] != want:
                    bad.append("%s 期望 %s 实际 %s" % (k, want, actual[k]))
            res["checks"].append(("期望值对账", not bad,
                                  " | ".join(bad) if bad else
                                  "组件%d 配合%d 验算%d"
                                  % (actual["components"], actual["mates"],
                                     actual["function_checks"])))
            if bad:
                res["passed"] = False

    # ── L2：几何判据（需要零件 STEP，不随库分发）──
    if level >= 2 and parts_dir:
        ok, msg = _run("validate_shape_faces.py",
                       [contract, "--parts-dir", parts_dir])
        res["checks"].append(("形态兑现", ok, msg))
        if not ok:
            res["passed"] = False
        ok, msg = _run("validate_solids.py", [contract, "--parts-dir", parts_dir])
        res["checks"].append(("实体有效性", ok, msg))
        if not ok:
            res["passed"] = False

    if level >= 2 and not parts_dir:
        res["checks"].append(("L2 几何", True, "跳过（未给 --parts-dir）"))

    # ── L3：端到端（需要 SW）──
    if level >= 3:
        asm = case.get("assembly_path")
        stl = case.get("stl_path")
        if asm and stl:
            ok, msg = _run("validate_assembly_mesh.py", [stl, contract])
            res["checks"].append(("装配体网格", ok, msg))
            if not ok:
                res["passed"] = False
        else:
            res["checks"].append(("L3 端到端", True, "跳过（用例未登记装配体路径）"))

    return res


def cmd_list() -> int:
    cases = list_cases()
    if not cases:
        print("用例库为空：%s" % CASES_DIR)
        return EXIT_EMPTY
    print("=" * 72)
    print("%-20s %-8s %s" % ("用例", "层级", "防什么"))
    print("=" * 72)
    for c in cases:
        print("  %-18s %-8s %s" % (c.get("name", "?"),
                                   c.get("level", "L1"),
                                   str(c.get("purpose", ""))[:44]))
    print()
    print("共 %d 个用例" % len(cases))
    return EXIT_OK


def cmd_run(level: int, parts_dir: str) -> int:
    cases = list_cases()
    if not cases:
        print("用例库为空：%s" % CASES_DIR)
        return EXIT_EMPTY

    print("=" * 72)
    print("回归测试（L%d）" % level)
    print("=" * 72)
    n_pass = n_fail = 0
    for c in cases:
        r = run_case(c, level=level, parts_dir=parts_dir)
        mark = "✅" if r["passed"] else "❌"
        print("%s %s" % (mark, r["name"]))
        for label, ok, msg in r["checks"]:
            print("     %s %-12s %s" % ("·" if ok else "✗", label, msg[:70]))
        if r.get("fingerprint_changed"):
            print("     ⚠️  输入指纹变化（期望值可能需更新）：")
            for n in r["fingerprint_changed"]:
                print("        %s" % n)
        if r["passed"]:
            n_pass += 1
        else:
            n_fail += 1
        print()

    print("通过 %d / 失败 %d" % (n_pass, n_fail))
    if n_fail:
        sys.stderr.write(
            "ERROR REGRESSION_FAILED: 有 %d 个历史用例不再通过。\n"
            "  含义：你的改动破坏了曾经跑通的项目。\n"
            "  先判断：是用例期望值该更新（输入变了），还是真的改坏了（逻辑变了）。\n"
            "  指纹没变却失败 → 一定是逻辑改坏了。\n" % n_fail)
        return EXIT_FAILED
    return EXIT_OK


def cmd_record(case_dir: str, name: str, inputs: str, purpose: str) -> int:
    """从一次真实运行录制用例。"""
    import shutil
    if not os.path.isdir(inputs):
        sys.stderr.write("输入目录不存在: %s\n" % inputs)
        return EXIT_BAD_CASE
    os.makedirs(case_dir, exist_ok=True)
    dst = os.path.join(case_dir, "inputs")
    os.makedirs(dst, exist_ok=True)

    fp = {}
    for fn in ("cad_job.yaml", "feature_graph.json", "vba_recipe.json"):
        src = os.path.join(inputs, fn)
        if os.path.isfile(src):
            shutil.copy2(src, os.path.join(dst, fn))
            fp["inputs/%s" % fn] = _sha16(os.path.join(dst, fn))

    # 从合同里读出期望值
    exp = {}
    try:
        import yaml
        with open(os.path.join(dst, "cad_job.yaml"), "r", encoding="utf-8") as fh:
            c = yaml.safe_load(fh) or {}
        exp = {
            "components": len((c.get("assembly") or {}).get("components") or []) + 1,
            "mates": len((c.get("assembly") or {}).get("mates") or []),
            "function_checks": len(c.get("function_checks") or []),
        }
    except Exception:
        pass

    meta = {
        "schema": "sw-regression-case/1",
        "name": name,
        "level": "L1",
        "purpose": purpose or "（未写）",
        "fingerprint": fp,
        "expect": exp,
    }
    with open(os.path.join(case_dir, "case.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=2)

    notes = os.path.join(case_dir, "NOTES.md")
    if not os.path.isfile(notes):
        with open(notes, "w", encoding="utf-8") as fh:
            fh.write("# %s\n\n%s\n\n## 指纹说明\n\n"
                     "输入文件的 sha256 前 16 位。输入不变时回归结果必须完全一致；\n"
                     "指纹变了说明用例前提变了，需要确认期望值是否还成立。\n"
                     % (name, purpose or "（未写）"))

    print("RECORDED %s -> %s（%d 个输入，%d 项期望值）"
          % (name, case_dir, len(fp), len(exp)))
    return EXIT_OK


def selftest() -> int:
    """自检：证明回归框架能跑、且**能发现失败**。"""
    ok = True
    import tempfile

    # 1) 空库返回 EXIT_EMPTY
    global CASES_DIR
    saved = CASES_DIR
    try:
        CASES_DIR = tempfile.mkdtemp(prefix="reg_empty_")
        if cmd_list() != EXIT_EMPTY:
            sys.stderr.write("  selftest 用例1失败：空库没返回 EXIT_EMPTY\n")
            ok = False

        # 2) 录制一个最小用例，应当能跑通（或至少不是「读不出」）
        tmp = tempfile.mkdtemp(prefix="reg_case_")
        inputs = os.path.join(tmp, "in")
        os.makedirs(inputs, exist_ok=True)
        import yaml
        contract = {
            "job": {"id": "selftest", "name": "回归自检件",
                    "deliverable": {"formats": ["step"]}},
            "assembly": {"components": [], "mates": []},
            "acceptance": {"interference": {
                "max_volume_mm3": 0.0,
                "provenance": {"kind": "derived_from_design", "note": "零干涉"}}},
            "function_checks": [],
        }
        with open(os.path.join(inputs, "cad_job.yaml"), "w", encoding="utf-8") as fh:
            yaml.safe_dump(contract, fh, allow_unicode=True, sort_keys=False)

        case_dir = os.path.join(tmp, "cases", "selftest_case")
        if cmd_record(case_dir, "自检用例", inputs, "验证回归框架") != EXIT_OK:
            sys.stderr.write("  selftest 用例2失败：录制失败\n")
            ok = False

        CASES_DIR = os.path.join(tmp, "cases")
        cases = list_cases()
        if len(cases) != 1:
            sys.stderr.write("  selftest 用例3失败：列出用例数 %d != 1\n" % len(cases))
            ok = False

        # 3) 反例：把合同改坏，回归必须失败
        bad_contract = dict(contract)
        bad_contract.pop("acceptance")          # 缺必填段 → 合同校验必失败
        with open(os.path.join(case_dir, "inputs", "cad_job.yaml"),
                  "w", encoding="utf-8") as fh:
            yaml.safe_dump(bad_contract, fh, allow_unicode=True, sort_keys=False)
        r = run_case(cases[0], level=1)
        if r["passed"]:
            sys.stderr.write("  selftest 反例3失败：改坏合同后回归仍判通过\n")
            ok = False

        # 4) 指纹变化必须被记录（不是失败，但要提示）
        if not r.get("fingerprint_changed"):
            sys.stderr.write("  selftest 用例4失败：输入变化没触发指纹提示\n")
            ok = False
    finally:
        CASES_DIR = saved

    if ok:
        sys.stdout.write("REGRESSION_SELFTEST_OK (2 正例 + 2 反例)\n")
        return EXIT_OK
    sys.stdout.write("REGRESSION_SELFTEST_FAILED\n")
    return 1


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        return selftest()
    if "--list" in argv:
        return cmd_list()

    level = 1
    parts_dir = None
    if "--level" in argv:
        i = argv.index("--level")
        if i + 1 < len(argv):
            try:
                level = int(argv[i + 1])
            except ValueError:
                sys.stderr.write("--level 必须是整数\n")
                return 2
    if "--parts-dir" in argv:
        i = argv.index("--parts-dir")
        if i + 1 < len(argv):
            parts_dir = argv[i + 1]

    if "--record" in argv:
        i = argv.index("--record")
        case_dir = argv[i + 1] if i + 1 < len(argv) else None
        name = purpose = inputs = None
        for flag, key in (("--name", "n"), ("--inputs", "i"), ("--purpose", "p")):
            if flag in argv:
                j = argv.index(flag)
                val = argv[j + 1] if j + 1 < len(argv) else None
                if key == "n":
                    name = val
                elif key == "i":
                    inputs = val
                else:
                    purpose = val
        if not case_dir or not name or not inputs:
            sys.stderr.write("--record 需要 <case_dir> --name <名字> --inputs <目录>\n")
            return 2
        return cmd_record(case_dir, name, inputs, purpose or "")

    return cmd_run(level, parts_dir)


if __name__ == "__main__":
    sys.exit(main())
