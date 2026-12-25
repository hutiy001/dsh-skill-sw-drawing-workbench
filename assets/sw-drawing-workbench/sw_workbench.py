#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sw_workbench.py — sw绘图工作台的 DeepSeek Harness 运行入口。

作用：把 WorkBuddy 原工作台适配成 DSH 可直接调用的插件入口。
- 技能根由 __file__ 自动推导，无需硬编码路径
- 固定 UTF-8 stdout/stderr，避免中文 Windows GBK 控制台打 ✓/↔ 崩。
- 默认解释器：当前 sys.executable（可用 DSH_SW_PYTHON 或 --python 覆盖）。
"""
from __future__ import annotations

import argparse
import io
import os
import subprocess
import sys

SKILL_ROOT = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(SKILL_ROOT, "scripts")
DEFAULT_PYTHON = sys.executable
FALLBACK_PYTHONS = [
    sys.executable,
]

SAFE_SCRIPTS = {
    # 只读 / 自检
    "sw_native.py", "selftest.py", "workbench_scan.py", "judge_proto.py",
    "check_wiring.py", "check_thresholds.py", "toolbox.py", "partforge.py", "partlib.py",
    # 编译 / 校验（本地文件）
    "validate_contract.py", "compile_ir.py", "generate_recipe.py", "validate_recipe.py",
    "validate_mesh.py", "validate_interference.py", "validate_assembly_tree.py",
    "verify_visual.py", "verify_structure.py", "verify_mate_geometry.py",
    "visual_signoff.py", "w7_package.py", "step2sldprt.py", "image2part.py", "webshape.py",
    # 会连 SolidWorks 的正式执行链
    "build_assembly.py", "export_stl.py", "export_step.py", "render_preview.py",
    "probe_interference.py", "check_dof.py", "check_envelope.py", "interference_control.py",
    "assemble_report.py", "dof_judge.py", "sw_com.py", "sw_math.py", "logio.py",
}

def _force_utf8_stdio() -> None:
    for name in ("stdout", "stderr"):
        stream = getattr(sys.stdout if name == "stdout" else sys.stderr, name, None)
    try:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass
    try:
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass


def choose_python(explicit: str | None = None) -> str:
    candidates = []
    if explicit:
        candidates.append(explicit)
    env = os.environ.get("DSH_SW_PYTHON")
    if env:
        candidates.append(env)
    candidates.append(DEFAULT_PYTHON)
    candidates.extend(FALLBACK_PYTHONS)
    for p in candidates:
        if p and os.path.isfile(p):
            return p
    return sys.executable


def run_script(script: str, args: list[str], python: str) -> int:
    if script not in SAFE_SCRIPTS:
        raise SystemExit("未知脚本: %r，只允许白名单内的工作台脚本" % script)
    path = os.path.join(SCRIPTS, script)
    if not os.path.isfile(path):
        raise SystemExit("脚本不存在: %s" % path)
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["DSH_SW_WORKBENCH_ROOT"] = SKILL_ROOT
    return subprocess.call([python, path, *args], cwd=SKILL_ROOT, env=env)


def cmd_probe(args) -> int:
    return run_script("sw_native.py", ["--probe"], choose_python(args.python))


def cmd_selftest(args) -> int:
    py = choose_python(args.python)
    if args.full:
        return run_script("selftest.py", [], py)
    rc = 0
    rc = run_script("sw_native.py", ["--selftest"], py) or rc
    rc = run_script("build_assembly.py", ["--selftest"], py) or rc
    rc = run_script("workbench_scan.py", ["--check-contract"], py) or rc
    return rc


def cmd_scan(args) -> int:
    return run_script("workbench_scan.py", args.run_dirs or [], choose_python(args.python))


def cmd_run(args) -> int:
    return run_script(args.script, args.script_args, choose_python(args.python))


def main(argv=None) -> int:
    _force_utf8_stdio()
    p = argparse.ArgumentParser(description="DSH 版 sw绘图工作台入口")
    p.add_argument("--python", help="指定 Python 解释器；默认 DSH_SW_PYTHON 或 Python312")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("probe", help="探测 SolidWorks 宿主与 COM 依赖").set_defaults(fn=cmd_probe)
    s = sub.add_parser("selftest", help="离线自检；默认快速三项，--full 跑完整 139 项")
    s.add_argument("--full", action="store_true")
    s.set_defaults(fn=cmd_selftest)
    s = sub.add_parser("scan", help="只读扫描 run 目录工作台看板")
    s.add_argument("run_dirs", nargs="*")
    s.set_defaults(fn=cmd_scan)
    s = sub.add_parser("run", help="调用工作台脚本（白名单）")
    s.add_argument("script")
    s.add_argument("script_args", nargs=argparse.REMAINDER)
    s.set_defaults(fn=cmd_run)
    args = p.parse_args(argv)
    return int(args.fn(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
