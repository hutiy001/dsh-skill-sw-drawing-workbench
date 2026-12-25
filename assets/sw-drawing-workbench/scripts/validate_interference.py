#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
validate_interference.py — 读取 SolidWorks 原生干涉检查结果（第二重验证）

数据源：VBA 宏写在 logs/vba_exec.log 里的两行
    INTERFERENCE_COUNT=<n>
    INTERFERENCE_MAX_VOLUME_MM3=<v|UNKNOWN>

判定（fail-closed）：
  * 装配体门禁默认 max_volume_mm3 = 0.0，因此 count > 0 即失败
  * 若 count > 0 但体积算不出来（接口在 SW2024 上不可用），按失败处理，绝不放行

用法:
    python scripts/validate_interference.py <assembly.SLDASM> <cad_job.yaml>
                                            [--log <vba_exec.log>]
                                            [--report <out.json>]

退出码:
    0  INTERFERENCE_OK
    16 INTERFERENCE_EXCEEDED
    17 INTERFERENCE_RESULT_MISSING
"""

from __future__ import annotations

import json
import os
import re
import sys

from logio import EXIT_CLI_USAGE
from logio import EVIDENCE_INTERFERENCE, review_report_path, _iso_now
EXIT_OK = 0
EXIT_EXCEEDED = 16
EXIT_MISSING = 17


def die(code: str, exit_code: int, detail: str = "", report_path=None, report=None,
        missing=None):
    """退出；若给了 report_path+report 则落盘（B-SW7 根治：缺证据/缺依赖也落盘）。

    missing="evidence" -> 判官要读的输入证据缺失，落 evidence_missing 标记；
    missing="tooling"  -> 判官因依赖/SW 缺失无法运行，落 tooling_missing 标记。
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
        die("CONTRACT_DEP_MISSING", 17, "pyyaml 未安装")
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _last_hit(pattern: str, text: str):
    """取**最后一段**日志里的匹配。

    探针是追加写的（`# ---- native interference <时间> ----` 分块），同一文件里
    会有多段记录。原先用 `re.search` 取首个匹配，等于「修好之后重跑，门禁仍按
    上一次的旧数字判定」——一个把历史锁死的假阴性。必须取最新那段。
    """
    hits = re.findall(pattern, text)
    return hits[-1] if hits else None


def parse_log(path: str) -> dict:
    out = {"count": None, "max_volume_mm3": None, "treat_coincidence": None,
           "volume_source": None}
    if not os.path.isfile(path):
        return out
    try:
        from logio import read_log_text
    except ImportError:
        from scripts.logio import read_log_text  # type: ignore
    text = read_log_text(path)
    val = _last_hit(r"INTERFERENCE_COUNT\s*=\s*(-?\d+)", text)
    if val is not None:
        out["count"] = int(val)
    val = _last_hit(r"INTERFERENCE_MAX_VOLUME_MM3\s*=\s*([0-9.]+|UNKNOWN)", text)
    if val is not None:
        out["max_volume_mm3"] = None if val == "UNKNOWN" else float(val)
    val = _last_hit(r"INTERFERENCE_TREAT_COINCIDENCE\s*=\s*(\w+)", text)
    if val is not None:
        out["treat_coincidence"] = val.lower() in ("true", "1", "yes")
    val = _last_hit(r"INTERFERENCE_VOLUME_SOURCE\s*=\s*(\w+)", text)
    if val is not None:
        out["volume_source"] = val
    return out


def main(argv: list) -> int:
    if len(argv) < 2:
        sys.stderr.write("用法: validate_interference.py <assembly.SLDASM> <cad_job.yaml> "
                         "[--log <log>] [--report <out.json>]\n")
        return EXIT_CLI_USAGE

    asm_path, contract_path = argv[0], argv[1]
    log_path = None
    report_path = None
    if "--log" in argv:
        i = argv.index("--log")
        if i + 1 < len(argv):
            log_path = argv[i + 1]
    if "--report" in argv:
        i = argv.index("--report")
        if i + 1 < len(argv):
            report_path = argv[i + 1]
    if report_path is None:
        report_path = review_report_path(contract_path, EVIDENCE_INTERFERENCE)

    if not os.path.isfile(contract_path):
        _report = {"contract": os.path.abspath(contract_path)}
        die("CONTRACT_DEP_MISSING", EXIT_MISSING, "合同不存在: %s" % contract_path,
            report_path, _report, missing="tooling")

    contract = load_yaml(contract_path)
    gate_cfg = (contract.get("acceptance", {}) or {}).get("interference") or {}
    gate = float(gate_cfg.get("max_volume_mm3", 0.0))
    treat = bool(gate_cfg.get("treat_coincidence_as_interference", False))

    if log_path is None:
        base = os.path.dirname(os.path.abspath(asm_path))
        cand = os.path.join(base, "logs", "vba_exec.log")
        log_path = cand if os.path.isfile(cand) else os.path.join(base, "vba_exec.log")

    parsed = parse_log(log_path)
    if parsed["count"] is None:
        _report = {"assembly": os.path.abspath(asm_path),
                   "log": os.path.abspath(log_path) if os.path.isfile(log_path) else None,
                   "parsed": parsed}
        die("INTERFERENCE_RESULT_MISSING", EXIT_MISSING,
            "日志中未找到 INTERFERENCE_COUNT，检查宏是否执行到干涉检查段落: %s" % log_path,
            report_path, _report, missing="evidence")

    report = {
        "assembly": os.path.abspath(asm_path),
        "log": os.path.abspath(log_path) if os.path.isfile(log_path) else None,
        "gate_max_volume_mm3": gate,
        "treat_coincidence_as_interference": treat,
        "measured": parsed,
    }

    count = parsed["count"]
    vol = parsed["max_volume_mm3"]

    if count == 0:
        report["max_volume_mm3"] = 0.0
        report["status"] = "PASSED"
        report["verdict"] = "无干涉"
    elif vol is None:
        # fail-closed：有干涉但体积未知 -> 不放行
        report["status"] = "FAILED"
        die("INTERFERENCE_EXCEEDED", EXIT_EXCEEDED,
            "检出 %d 处干涉，但 SW2024 未提供体积数据（INTERFERENCE_MAX_VOLUME_MM3=UNKNOWN），"
            "按门禁 %s 判定失败" % (count, gate), report_path, report)
    else:
        report["max_volume_mm3"] = vol
        if vol > gate:
            report["status"] = "FAILED"
            die("INTERFERENCE_EXCEEDED", EXIT_EXCEEDED,
                "最大干涉体积 %.4f mm^3 > 门禁 %.4f mm^3" % (vol, gate), report_path, report)
        report["status"] = "PASSED"

    report["verdict"] = report.get("verdict") or "干涉体积在门禁内"
    if report_path:
        os.makedirs(os.path.dirname(os.path.abspath(report_path)), exist_ok=True)
        with open(report_path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)

    sys.stdout.write("INTERFERENCE_OK count=%d max_volume=%s\n" % (count, vol))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
