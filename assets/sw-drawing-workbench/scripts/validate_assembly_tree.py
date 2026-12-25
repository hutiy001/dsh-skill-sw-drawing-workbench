#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
validate_assembly_tree.py — 装配体身份门禁（第 0 重验证）

回答一个问题：产出物到底是不是「真实装配体」——装配体树里有 N 个命名组件
和明确的配合，而不是「一个零件里塞了一堆无名实体」的复合体（COMPOUND 反模式）。

数据源：VBA 宏写在 logs/vba_exec.log 里的组件枚举段落
    COMPONENT_COUNT=<n>
    COMPONENT_LIST=<name1>|<name2>|...        （实际组件实例名，用 | 分隔）
    MATE_COUNT=<n>                            （可选，实际生成的配合数）

判定（对照合同）：
  * 组件计数 == 期望值（base 1 + Σ components[].quantity，或合同显式给定）
  * 每个期望组件名都出现在名单里（实例名带 -N 后缀，按前缀匹配）
  * 名单里不出现 COMPOUND / 空名 / part1/part2 占位名（除非合同明说）
  * 有 mates 时，MATE_COUNT 应与合同 mates 数量一致（不符即失败：配合静默
    失败正是这道闸要拦的事故）

用法:
    python scripts/validate_assembly_tree.py <assembly.SLDASM> <cad_job.yaml>
                                             [--log <vba_exec.log>]
                                             [--report <out.json>]

退出码:
    0  ASSEMBLY_TREE_OK
    22 ASSEMBLY_TREE_MISMATCH
    23 ASSEMBLY_TREE_MISSING
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections import Counter

from logio import EXIT_CLI_USAGE
from logio import EVIDENCE_TREE, review_report_path, _iso_now
EXIT_OK = 0
EXIT_MISMATCH = 22
EXIT_MISSING = 23

# 未命名 / 占位名反模式（凡命中即视为「不是真装配体」）
FORBIDDEN_MARKERS = ("COMPOUND", "PART1", "PART2", "SOLID1", "BODY1")


def die(code: str, exit_code: int, detail: str = "", report_path=None, report=None,
        missing=None):
    """退出；若给了 report_path+report 则落盘（B-SW7 根治：缺证据/缺依赖也落盘）。

    missing="evidence" -> 判官要读的输入证据（构建日志）缺失，落 evidence_missing；
    missing="tooling"  -> 判官因依赖（pyyaml）缺失无法运行，落 tooling_missing。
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


def load_yaml(path: str, report_path=None) -> dict:
    try:
        import yaml
    except Exception:
        _report = {"contract": os.path.abspath(path)}
        die("CONTRACT_DEP_MISSING", EXIT_MISSING, "pyyaml 未安装",
            report_path, _report, missing="tooling")
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _last_hit(pattern: str, text: str):
    """取**最后一段**日志里的匹配。

    构建器是追加写（`open(..., "a")`）。同一运行目录里重建一次，日志里就有了
    两组 COMPONENT_COUNT / COMPONENT_LIST；`re.search` 会取到**上一轮**的数字，
    于是身份门禁拿旧结果判新装配体 —— 越修越对不上，且看不出为什么。
    """
    hits = re.findall(pattern, text)
    return hits[-1] if hits else None


def parse_log(path: str) -> dict:
    out = {"count": None, "names": None, "mate_count": None}
    if not os.path.isfile(path):
        return out
    # 日志可能由 VBA 的 Print # 写出（历史日志），中文 Windows 下是 GBK 而非
    # UTF-8。硬按 utf-8 读会把 "立柱-1" 解成乱码，进而误判组件名不符（假阴性）。
    try:
        from logio import read_log_text
    except ImportError:  # 以模块方式被 import 时
        from scripts.logio import read_log_text  # type: ignore
    text = read_log_text(path)
    val = _last_hit(r"COMPONENT_COUNT\s*=\s*(-?\d+)", text)
    if val is not None:
        out["count"] = int(val)
    raw = _last_hit(r"COMPONENT_LIST\s*=\s*(.*)", text)
    if raw is not None:
        raw = raw.strip()
        out["names"] = [n for n in raw.split("|") if n] if raw else []
    val = _last_hit(r"MATE_COUNT\s*=\s*(-?\d+)", text)
    if val is not None:
        out["mate_count"] = int(val)
    return out


def expected_from_contract(contract: dict) -> tuple:
    """返回 (expected_count, expected_names)。"""
    asm = contract.get("assembly", {}) or {}
    ident = (contract.get("acceptance", {}) or {}).get("assembly_identity") or {}

    base = asm.get("base_component") or ""
    base_stem = os.path.splitext(os.path.basename(base))[0] if base else ""

    names = []
    if base_stem:
        names.append(base_stem)
    qty_sum = 0
    for c in asm.get("components") or []:
        if not isinstance(c, dict):
            continue
        qty = max(1, int(c.get("quantity") or 1))
        qty_sum += qty
        name = c.get("name") or ""
        # ★ 期望名必须取自 **文件名主干**，不能取合同里的 name。
        #   SW 按文件名给组件命名：同一文件插入 8 次（如 8 颗滚珠），树里
        #   8 个实例都叫 "滚珠"（日志经 comp_base 归一后就是 8 个 "滚珠"）。
        #   拿合同 name 当期望名 → 8 条全对不上，整道门禁报错。
        #   这是"期望取自哪个源"必须和"实际命名源"一致的问题。
        src = c.get("source") or ""
        label = (os.path.splitext(os.path.basename(src))[0] if src else "") or name
        if not label:
            continue
        # ★★ 多数量组件：期望名 = 主干重复 qty 次（**多重集**），绝不能生成
        #   滚珠_1..滚珠_8 这种名字——SW 实例名是 滚珠-1..滚珠-8（或归一后
        #   的 8 个 滚珠），`_N` 写法在任何真实命名源里都不存在。历史版本
        #   正是这么写的：合同里最自然的 quantity: 8 让 8 条期望全军覆没，
        #   门禁误报 ASSEMBLY_TREE_MISMATCH，而数量检查反而是对的
        #   （v1.6.11 修复）。数量一致性由下方 Counter 多重集比对保证：
        #   8 条期望必须被 8 个不同实例满足，只装 1 颗滚珠照样过不了。
        names.extend([label] * qty)

    explicit = ident.get("expected_components")
    if isinstance(explicit, int):
        count = explicit
    else:
        count = len(names)  # base + components 展开后的数量
    return count, names


def match_name(actual: str, expected: str) -> bool:
    """组件实例名带 -N 后缀，按前缀匹配。"""
    a = actual.strip()
    e = expected.strip()
    if not a or not e:
        return False
    if a == e:
        return True
    # shaft-1 / shaft_1 -> shaft
    if a == e + "-1" or a == e + "_1":
        return True
    # 多实例 shaft-3 -> shaft（期望名是主干，实际实例带 -N 后缀，取前缀匹配；
    # 日志经 comp_base 归一时实际名就是 shaft 本身，由上面的相等分支兜住）
    if a.startswith(e + "-"):
        return True
    return False


def main(argv: list) -> int:
    if len(argv) < 2:
        sys.stderr.write("用法: validate_assembly_tree.py <assembly.SLDASM> <cad_job.yaml> "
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
        # 不传 --report 也要落盘：这份报告是 assemble_report 的身份证据，
        # 缺了它整份验收报告就是 FAILED，没人会为了补文件重连一次 SW。
        report_path = review_report_path(contract_path, EVIDENCE_TREE)

    if not os.path.isfile(contract_path):
        _report = {"contract": os.path.abspath(contract_path)}
        die("CONTRACT_DEP_MISSING", EXIT_MISSING, "合同不存在: %s" % contract_path,
            report_path, _report, missing="tooling")

    contract = load_yaml(contract_path, report_path)
    ident = (contract.get("acceptance", {}) or {}).get("assembly_identity") or {}

    if log_path is None:
        base = os.path.dirname(os.path.abspath(asm_path))
        cand = os.path.join(base, "logs", "vba_exec.log")
        log_path = cand if os.path.isfile(cand) else os.path.join(base, "vba_exec.log")

    parsed = parse_log(log_path)
    if parsed["count"] is None or parsed["names"] is None:
        _report = {"assembly": os.path.abspath(asm_path),
                   "log": os.path.abspath(log_path) if os.path.isfile(log_path) else None,
                   "parsed": parsed}
        die("ASSEMBLY_TREE_MISSING", EXIT_MISSING,
            "日志中未找到 COMPONENT_COUNT / COMPONENT_LIST，"
            "宏可能没执行到组件枚举段落（或装配体根本没有组件树）: %s" % log_path,
            report_path, _report, missing="evidence")

    expected_count, expected_names = expected_from_contract(contract)

    report = {
        "assembly": os.path.abspath(asm_path),
        "log": os.path.abspath(log_path) if os.path.isfile(log_path) else None,
        "measured": parsed,
        "expected": {"count": expected_count, "names": expected_names},
    }

    problems = []

    # 1) 计数
    if parsed["count"] != expected_count:
        problems.append("组件计数不符：实测 %d，期望 %d（base 1 + components 展开）"
                        % (parsed["count"], expected_count))

    # 2) 名单覆盖 + 反模式
    actual_names = parsed["names"] or []
    joined = "|".join(actual_names).upper()
    if ident.get("forbid_compound", True):
        for marker in FORBIDDEN_MARKERS:
            if marker in joined:
                problems.append("检测到反模式标记 %r：产出物是复合体/无名实体，不是真装配体"
                                % marker)
                break
    if ident.get("require_named", True):
        empty = [n for n in actual_names if not n.strip()]
        if empty:
            problems.append("存在未命名组件（空名）")
    # 多重集比对：同名多实例（8 颗滚珠）必须**数量也一致**。
    # 逐条 any() 匹配会让"只装了 1 颗滚珠"照样通过——8 条期望全被同一个
    # 实例满足，门禁形同虚设。
    exp_ms, act_ms = Counter(), Counter()
    for exp in expected_names:
        if exp:
            exp_ms[exp] += 1
    left = list(actual_names)
    for exp in expected_names:
        if not exp:
            continue
        hit = None
        for a in left:
            if match_name(a, exp):
                hit = a
                break
        if hit is None:
            problems.append("期望组件 %r 未出现在装配体树名单中" % exp)
        else:
            left.remove(hit)
            act_ms[exp] += 1
    for name_key in exp_ms:
        if act_ms[name_key] != exp_ms[name_key]:
            problems.append("组件 %r 数量不符：期望 %d 个，实际 %d 个"
                            % (name_key, exp_ms[name_key], act_ms[name_key]))

    # 3) 配合计数
    contract_mate_count = len(contract.get("assembly", {}).get("mates") or [])

    # 3a) 零配合硬门禁（v1.4.8）：多组件装配体必须有配合
    #
    # 为什么必须硬阻断：四连杆真机事故——合同写 mates: []，8 个组件插进去后用
    # 变换矩阵摆到位，几何上销孔同轴（偏距 0.001mm），于是 mesh / 干涉 / 身份
    # 三道门禁全绿，review_report 判 PASSED。但文件里配合数为 0，7 个非固定件
    # 全是自由浮动刚体，SW 里全部带 (-) 标记、拖一根杆就飞走。
    # 同时 MATE_FAILURES=0 也是空真通过：没有配合，当然没有失败。
    # 结论：多组件装配体「零配合」一律判失败，不许再用"纯定位装配"当口径。
    if contract_mate_count == 0 and parsed["count"] and parsed["count"] > 1:
        problems.append(
            "零配合装配体：%d 个组件但合同未声明任何 mates —— "
            "变换矩阵只负责摆位，不产生约束，所有非固定件都是自由浮动刚体"
            % parsed["count"])

    if parsed["mate_count"] is not None and contract_mate_count > 0 \
            and parsed["mate_count"] != contract_mate_count:
        # ★ 这是**硬门禁**，历史消息却写"不阻断"——代码照拦，文字骗人。
        #   配合静默失败（AddMate5 返回非空但约束没进装配体）正是这道闸要拦
        #   的事故：旧版 16 条配合静默全灭，就是靠数量对账才暴露的。真有
        #   "声明 N 条、合法建成 M<N 条"的场景，改合同声明数，别放松门禁。
        problems.append("配合计数不符：实测 %d，合同声明 %d —— 有配合静默失败"
                        "（AddMate5 返回非空但约束没进装配体，或日志混入了"
                        "上一轮；真机事故：16 条配合静默全灭）"
                        % (parsed["mate_count"], contract_mate_count))

    report["problems"] = problems

    if problems:
        report["status"] = "FAILED"
        die("ASSEMBLY_TREE_MISMATCH", EXIT_MISMATCH,
            "；".join(problems), report_path, report)

    report["status"] = "PASSED"
    report["verdict"] = "真实装配体：%d 个命名组件，名单与合同一致" % parsed["count"]
    if report_path:
        os.makedirs(os.path.dirname(os.path.abspath(report_path)), exist_ok=True)
        with open(report_path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)

    sys.stdout.write("ASSEMBLY_TREE_OK components=%d\n" % parsed["count"])
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
