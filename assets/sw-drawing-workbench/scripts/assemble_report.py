#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
assemble_report.py — 汇总双重验证结果 -> review/review_report.json

必需字段（设计文档 §10）：
  overall_status / mesh_assertions / interference_result /
  contract_fingerprint / stage_timings

判定：网格断言 与 干涉检查 **两项同时 PASSED** 才算 PASSED。
      任一缺失或失败 -> FAILED。

用法:
    python scripts/assemble_report.py <运行目录>

退出码:
    0  REPORT_PASSED
    18 REPORT_ASSEMBLY_FAILED   （无法组装报告）
    19 REPORT_FAILED            （报告已生成，但 overall_status != PASSED）
"""

from __future__ import annotations

import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

# 证据文件名只从 logio 取，不在本文件里重复字面量——两处各写一遍就是下一个
# 「文件明明在、报告却说缺少」的来源。
from logio import (EVIDENCE_DOF, EVIDENCE_INTERFERENCE,  # noqa: E402
                   EVIDENCE_MATE_GEOMETRY, EVIDENCE_MESH, EVIDENCE_SCATTER,
                   EVIDENCE_STRUCTURE, EVIDENCE_TREE, EVIDENCE_VISUAL,
                   EVIDENCE_VISUAL_REVIEW, EVIDENCE_VISUAL_VERDICT, PREVIEW_PNG)

EXIT_PASSED = 0
EXIT_ASSEMBLY_FAILED = 18
EXIT_FAILED = 19


def read_json(path: str):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def unwrap_result(raw):
    """把门禁报告统一成扁平视图：{status, ...}。

    为什么需要：证据有两种落盘形状。mesh / interference / tree / mate_geometry
    都是扁平（顶层 `status`），而 `check_dof.py` 写成 `{params, angle, drive,
    control, result:{verdict, ...}}`。本文件原先只读顶层 `status`，于是能动性
    门禁**恒 FAILED**（报「驱动件响应 0.000mm，跟动 0 个」），而 dof_probe.json
    里明明写着 `verdict: DOF_OK` —— 一个永远失败的校验器，等于这道闸不存在。

    内层优先、外层残留字段保留；`verdict` 视作 `status` 的同义词。
    """
    if not isinstance(raw, dict):
        return {}
    inner = raw.get("result") if isinstance(raw.get("result"), dict) else {}
    view = dict(raw)
    view.pop("result", None)
    view.update(inner)
    if not view.get("status") and inner.get("verdict"):
        view["status"] = inner["verdict"]
    return view


def read_yaml(path: str):
    try:
        import yaml
        with open(path, "r", encoding="utf-8") as fh:
            return yaml.safe_load(fh) or {}
    except Exception:
        return None


def main(argv: list) -> int:
    contract_arg = None
    if "--contract" in argv:
        i = argv.index("--contract")
        if i + 1 < len(argv):
            contract_arg = argv[i + 1]
            argv = argv[:i] + argv[i + 2:]
    if not argv:
        sys.stderr.write("用法: assemble_report.py <运行目录> [--contract <cad_job.yaml>]\n")
        return EXIT_ASSEMBLY_FAILED

    run_dir = os.path.abspath(argv[0])
    if not os.path.isdir(run_dir):
        sys.stderr.write("ERROR REPORT_ASSEMBLY_FAILED: 运行目录不存在 %s\n" % run_dir)
        return EXIT_ASSEMBLY_FAILED

    # 合同默认放运行目录；但原生构建只吃配方，合同常留在上游目录，
    # 所以必须允许 --contract 显式指定，否则报告恒因"缺少 cad_job.yaml"失败。
    contract_path = contract_arg or os.path.join(run_dir, "cad_job.yaml")
    contract = read_yaml(contract_path)
    if contract is None:
        sys.stderr.write("ERROR REPORT_ASSEMBLY_FAILED: 缺少合同 %s"
                         "（用 --contract 指定）\n" % contract_path)
        return EXIT_ASSEMBLY_FAILED

    # ---- 证据锚点：run_dir 优先，合同目录兜底（v1.6.11）----
    # 门禁脚本的自动落盘锚在**合同**位置（logio.review_report_path），而
    # validate_contract 的指纹默认也写合同目录。原生构建只吃配方、合同常留在
    # 上游目录（--contract 指定），此时证据全落在合同目录的 review/ 下；只找
    # run_dir 就会重演「证据明明在、报告说缺失」整体 FAILED。把合同目录加进
    # 搜索路径是自愈，不依赖谁记得把合同放进 run_dir。
    evidence_bases = [run_dir]
    _cdir = os.path.dirname(os.path.abspath(contract_path))
    if _cdir not in evidence_bases:
        evidence_bases.append(_cdir)

    def read_evidence(name):
        """按证据名在 run_dir / 合同目录的 review/ 与 logs/ 下找报告。"""
        for _base in evidence_bases:
            for _sub in ("review", "logs"):
                _val = read_json(os.path.join(_base, _sub, name))
                if _val is not None:
                    return _val
        return None

    def find_evidence_file(name):
        for _base in evidence_bases:
            for _sub in ("review", "logs"):
                _cand = os.path.join(_base, _sub, name)
                if os.path.isfile(_cand):
                    return _cand
        return None

    # 合同指纹：run_dir 顶层是 validate_contract 的默认落点（合同在 run_dir
    # 内时 --fingerprint-out 的默认值就是 <run>/contract_fingerprint.json）；
    # 合同被 --contract 指到别处时它落在合同目录，走证据兜底搜索。
    fp_obj = (read_json(os.path.join(run_dir, "contract_fingerprint.json"))
              or read_evidence("contract_fingerprint.json") or {})
    fingerprint = fp_obj.get("contract_fingerprint")

    mesh = read_evidence(EVIDENCE_MESH)
    interference = read_evidence(EVIDENCE_INTERFERENCE)
    # 门禁产物文件名要放宽：文档与脚本历史上用过两个名字，
    # 只认其中一个会让报告必然报"缺少报告"而整体 FAILED。
    assembly_tree = None
    for _fname in (EVIDENCE_TREE, "assembly_identity.json"):
        if assembly_tree is None:
            assembly_tree = read_evidence(_fname)
    # 原生构建的摘要落在 review/native_build.json；旧路径的 run_manifest.json 兼容保留。
    manifest = (read_json(os.path.join(run_dir, "review", "native_build.json"))
                or read_json(os.path.join(run_dir, "logs", "run_manifest.json")) or {})
    checkpoint = read_json(os.path.join(run_dir, "checkpoint.json")) or {}

    # 若未单独落盘，从日志现场解析
    log_path = os.path.join(run_dir, "logs", "vba_exec.log")
    rebuild_errors = None
    if os.path.isfile(log_path):
        # VBA 日志是 GBK（系统 ANSI 代码页），统一走 logio 解码
        try:
            from logio import read_log_text
        except ImportError:
            from scripts.logio import read_log_text  # type: ignore
        log_text = read_log_text(log_path)
        # 构建日志是追加写的（首行 `NATIVE_BUILD engine=` 是每轮起点）。同一 run
        # 目录重建一次就有多段；下面按出现次数判定的门禁若不截段，上一轮遗留的
        # XFORM_MISMATCH 会让这一轮**永远**判失败，且日志里看不出原因。
        _mark = "\nNATIVE_BUILD "
        if _mark in log_text:
            log_text = log_text.rsplit(_mark, 1)[-1].lstrip()
        if "REBUILD_AFTER_MATES=True" in log_text:
            rebuild_errors = 0
        elif "REBUILD_AFTER_MATES=False" in log_text:
            rebuild_errors = -1
    else:
        log_text = ""

    asm_path = os.path.join(run_dir, "assembly.SLDASM")
    stl_path = os.path.join(run_dir, "export", "assembly.stl")

    mesh_status = (mesh or {}).get("status")
    intf_status = (interference or {}).get("status")
    tree_status = (assembly_tree or {}).get("status")

    # ---- 位置门禁：组件真实位姿是否等于合同声明的 origin ----
    # 为什么必须单独有这一道：
    #   * STL 导出的坐标系是"包围盒最小角置于原点"，绝对位置根本不可比；
    #   * 干涉对"整体平移"完全免疫（零件一起搬走照样不碰）；
    #   * 体积、连通体数、装配体身份也都对平移不敏感。
    # 所以只有宏里 XFORM_OK（GetTotalTransform 实测）能证明零件放对了。
    # 历史事故：三个零件散在 66 米跨度 / 配合把整套零件搬到 102 mm 高处，
    # 三重门禁全 PASSED。
    xform_ok = len(re.findall(r"XFORM_OK\b", log_text))
    xform_bad = len(re.findall(r"XFORM_MISMATCH\b", log_text))
    xform_fail = len(re.findall(r"COMPONENT_POSITION_FAILED", log_text))
    position = {"status": "PASSED" if (xform_bad == 0 and xform_fail == 0
                                      and xform_ok > 0) else "FAILED",
                "verified_components": xform_ok,
                "mismatched": xform_bad,
                "set_failed": xform_fail}

    # 装配体身份门禁：仅当合同显式声明 assembly_identity 时纳入判定；
    # 未声明的旧合同向后兼容，跳过。
    identity_required = bool(
        (contract.get("acceptance", {}) or {}).get("assembly_identity"))

    problems = []
    if mesh is None:
        problems.append("缺少 mesh_assertions.json（validate_mesh.py 未产出报告）")
    elif mesh_status != "PASSED":
        problems.append("mesh 断言未通过: %s" % mesh_status)
    if interference is None:
        problems.append("缺少 interference.json（validate_interference.py 未产出报告）")
    elif intf_status != "PASSED":
        problems.append("干涉检查未通过: %s" % intf_status)
    if identity_required:
        if assembly_tree is None:
            problems.append("缺少 assembly_tree.json（validate_assembly_tree.py 未产出报告）")
        elif tree_status != "PASSED":
            problems.append("装配体身份门禁未通过: %s" % tree_status)
    if position["status"] != "PASSED":
        problems.append(
            "组件位置门禁未通过: 实测吻合 %d 个 / 不符 %d 个 / 写入失败 %d 个"
            % (xform_ok, xform_bad, xform_fail))
    if not os.path.isfile(asm_path):
        problems.append("装配体文件不存在: %s" % asm_path)
    if not fingerprint:
        problems.append("缺少合同指纹")

    # 爆炸视图与多视图预览依赖 VBA 宏（CreateExplodedView / ShowNamedView2
    # + SaveBMP）。本机宏引擎失效（RunMacro 恒 False），这两项连同宏链路
    # 一起在 v1.6.3 移除，合同里也不再接受 exploded_view / visual —— 见
    # validate_contract.py。这里不再保留"数图张数"这类永远失败的门禁。
    known_issues = []

    # ---- 合同指纹重算对账（v1.6.11）----
    # 指纹此前只是"抄进报告的数字"：落了盘就没人再算第二遍。合同在取证后被
    # 改过 → 所有门禁证据可能都对不上号，报告却照样 PASSED。拿现行合同重算
    # 一遍，不符即判失败（job_id 有对账闸，指纹原先没有）。
    if fingerprint:
        try:
            from validate_contract import fingerprint as _compute_fp
            _recomputed = _compute_fp(contract)
            if _recomputed != fingerprint:
                problems.append("合同指纹不符：现行合同重算 %s…，落盘记录 %s…"
                                "（合同在取证后被修改，证据可能对不上号）"
                                % (_recomputed[:12], str(fingerprint)[:12]))
        except Exception as _exc:
            known_issues.append("合同指纹无法重算对账：%s" % _exc)

    # ---- 配合构型门禁（v1.5.0）----
    # 配合"建立成功"≠"装配正确"：一整排 concentric 在"两端互换/整体翻面"的构型下
    # 也能全部满足、干涉还是 0。只有孔位对账（verify_mate_geometry）能拆穿。
    mates_declared = len(((contract.get("assembly") or {}).get("mates")) or [])
    mate_geometry = read_evidence(EVIDENCE_MATE_GEOMETRY)
    if mates_declared:
        if mate_geometry is None:
            problems.append("合同声明了 %d 条配合，但缺少 mate_geometry.json"
                            "（verify_mate_geometry.py 未产出报告）" % mates_declared)
        elif mate_geometry.get("status") == "NO_CYL_TARGETS":
            # 合同没有 CYL 寻址点 = 这道闸**合法弃权**（退出 71），不是事故。
            # SKILL.md 权威口径：71 不判失败、报告须注明。下游若把弃权当成
            # 缺失，每次跑最小夹具都假 FAILED（v1.6.11 修复）。
            known_issues.append("配合构型无从校验：合同没有 CYL 寻址点"
                                "（verify_mate_geometry 退出 71，孔位未验证）")
        elif mate_geometry.get("status") != "MATE_GEOMETRY_OK":
            problems.append("配合构型校验未通过: %s（%d 个孔位偏离设计坐标）"
                            % (mate_geometry.get("status"),
                               len(mate_geometry.get("problems") or [])))

    # ---- 机构能动性门禁（v1.5.0，合同声明 dof_probe 时）----
    dof_declared = bool((((contract.get("acceptance") or {}).get("dof_probe"))
                         or ((contract.get("assembly") or {}).get("dof_probe"))))
    dof = read_evidence(EVIDENCE_DOF)
    dof = unwrap_result(dof) if dof is not None else None
    if dof_declared:
        if dof is None:
            problems.append("合同声明了 dof_probe，但缺少 review/dof_probe.json"
                            "（check_dof.py 未跑）")
        elif dof.get("status") != "DOF_OK":
            problems.append("机构能动性未通过: %s（驱动件响应 %.3fmm，跟动 %d 个）"
                            % (dof.get("status"), dof.get("driver_response_mm") or 0.0,
                               len(dof.get("moved_others") or [])))
        for w in (dof.get("warnings") or []):
            known_issues.append("能动性探针告警: %s" % w)

    # 结构取证闸。**它防的是其余门禁都防不了的那类错**
    # ——其余闸验证的都是「装配是否自洽」，只有这道问「是不是那个东西」。
    # 真机事故：两个同心光环冒充 6204 轴承，六道全绿、报告 PASSED。
    structure = read_evidence(EVIDENCE_STRUCTURE)
    structure_declared = bool((contract.get("evidence") or {}).get("part_list"))
    if structure_declared:
        if structure is None:
            problems.append("合同 evidence.part_list 声明了零件清单，"
                            "但缺少 review/structure.json（verify_structure.py 未跑）")
        else:
            st = structure.get("status")
            if structure.get("dim_check") == "disabled":
                # 关闸必须留痕：否则"关键尺寸没人核"这件事会静悄悄消失。
                known_issues.append("关键尺寸兑现已关闭：%s"
                                    % (structure.get("dim_check_reason")
                                       or "(未给理由)"))
            if st == "STRUCTURE_OK":
                pass
            elif st == "STRUCTURE_WAIVED":
                known_issues.append("结构取证已豁免：%s"
                                    % (structure.get("waive_reason") or "(未给理由)"))
            else:
                # 24 缺件 / 28 尺寸不符 / 29 尺寸未兑现 / 30 参考图缺失
                # 一律带出 problems 原文——只报状态码等于让人去猜。
                problems.append("结构取证未通过（%s）：%s"
                                % (st, "；".join(structure.get("problems") or [])
                                   or "见 review/structure.json"))

    # 装配散落检测闸（v1.24.0，第八道）：组件 bbox 间隙图连通分量必须 == 1。
    # 合同声明 acceptance.scatter 或 envelope.max_bbox_mm 就纳入判定——声明了
    # 不查等于没声明。缺 scatter.json（几何证据明明在、闸没跑）= 缺证据，不是通过。
    scatter = read_evidence(EVIDENCE_SCATTER)
    scatter_wanted = ("scatter" in (contract.get("acceptance", {}) or {}) or
                      "max_bbox_mm" in (contract.get("envelope", {}) or {}))
    if scatter_wanted:
        if scatter is None:
            problems.append("缺少 scatter.json（check_scatter.py 未跑）"
                            "—— 装配散了没人查，就是这道闸存在的理由")
        elif scatter.get("status") != "SCATTER_OK":
            problems.append("装配散落检测未通过（%s）：%s"
                            % (scatter.get("status"),
                               "; ".join(scatter.get("problems") or [])
                               or "见 review/scatter.json"))

    # 目视验收闸（v1.7.0）
    # 旧口径只认 visual.json 的 PREVIEW_OK —— 那是「渲染成功且不是白图」，
    # 不是「有人看过」。6204 光环事故里用户一秒钟看出不对、流水线一路绿灯，
    # 缺的正是「谁看了」这一跳。现在拆成三件证据，缺哪一件都能说出名字：
    #   preview.png     图存在
    #   visual.json     渲染器确认图不是空壳（机器证据）
    #   visual_verdict  独立判官复核人工签认（人证据）
    visual = read_evidence(EVIDENCE_VISUAL)
    visual_review = read_evidence(EVIDENCE_VISUAL_REVIEW)
    visual_verdict = read_evidence(EVIDENCE_VISUAL_VERDICT)
    preview_png = find_evidence_file(PREVIEW_PNG)
    evidence_verified = ((contract.get("evidence") or {}).get("status") == "verified")
    if evidence_verified:
        if visual is None or preview_png is None:
            problems.append("缺少 preview.png 或 visual.json"
                            "（render_preview.py 未跑）—— 取证为 verified 时必须有"
                            "可目视的预览图")
        elif visual.get("status") != "PREVIEW_OK":
            problems.append("预览图异常: %s（非背景像素过低，STL 可能是空壳）"
                            % visual.get("status"))
        # 「有图」与「有人看过」是两件事，所以这一跳独立判。
        # 最危险的状态恰恰是「图正常、渲染通过、但没人看」——它看起来全绿。
        if visual_verdict is None:
            problems.append(
                "缺少 visual_verdict.json（verify_visual.py 未跑，或尚无人工签认）"
                "—— 图在了不等于有人看过：先跑 visual_signoff.py 落签认再复核")
        elif visual_verdict.get("status") != "VISUAL_OK":
            problems.append("目视验收未通过（%s）：%s"
                            % (visual_verdict.get("status"),
                               visual_verdict.get("reason")
                               or "见 review/visual_verdict.json"))

    overall = "PASSED" if not problems else "FAILED"

    report = {
        "job_id": (contract.get("job") or {}).get("id"),
        "run_dir": run_dir,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "overall_status": overall,
        "problems": problems,
        "contract_fingerprint": fingerprint,
        "mesh_assertions": mesh,
        "interference_result": interference,
        "assembly_identity": assembly_tree,
        "mate_geometry": mate_geometry,
        "dof_probe": dof,
        "structure": structure,
        "visual": visual,
        "visual_review": visual_review,
        "visual_verdict": visual_verdict,
        "component_positions": position,
        "supported_outputs": ["assembly", "stl", "mesh", "interference",
                              "mate_geometry", "dof_probe", "structure",
                              "preview"],
        "unsupported": {
            "exploded_view": "依赖 VBA 宏，v1.6.3 移除",
            "sw_native_screenshot": "依赖宏的 ShowNamedView2+SaveBMP，v1.6.3 移除；"
                                    "改用 render_preview.py 从 STL 离线渲染三视图",
        },
        "known_issues": known_issues,
        "rebuild": {
            "max_errors_allowed": (contract.get("acceptance", {}) or {})
            .get("rebuild", {}).get("max_errors"),
            "observed_errors": rebuild_errors,
        },
        "outputs": {
            "assembly": asm_path if os.path.isfile(asm_path) else None,
            "stl": stl_path if os.path.isfile(stl_path) else None,
        },
        "stage_timings": {
            "build_sec": manifest.get("elapsed_s"),
            "checkpoint": checkpoint.get("stages"),
        },
    }

    review_dir = os.path.join(run_dir, "review")
    os.makedirs(review_dir, exist_ok=True)
    out = os.path.join(review_dir, "review_report.json")
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)

    # 断点记录
    checkpoint["job_id"] = report["job_id"]
    checkpoint["contract_fingerprint"] = fingerprint
    checkpoint.setdefault("stages", {})
    checkpoint["stages"]["assemble_report"] = report["generated_at"]
    checkpoint["last_status"] = overall
    with open(os.path.join(run_dir, "checkpoint.json"), "w", encoding="utf-8") as fh:
        json.dump(checkpoint, fh, ensure_ascii=False, indent=2)

    sys.stdout.write("REPORT_WRITTEN %s status=%s\n" % (out, overall))
    if problems:
        for p in problems:
            sys.stderr.write("  - %s\n" % p)
        return EXIT_FAILED
    return EXIT_PASSED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
