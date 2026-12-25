#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""workbench_scan.py — 只读工作台扫描器（阶梯 1）

做什么
------
把 contracts/subsystem_contract.yaml 声明的「证据总线」扫一遍，给每个运行目录
点亮七盏灯、列出线束、给出回滚建议，输出一份可离线打开的 index.html 与
一份 workbench.json。

不做什么
--------
**不做任何判定。** 七盏灯的颜色全部来自既有门禁自己落盘的 status 字段，
扫描器只做三件加法：
  1. 把散落的证据收拢成一条可读的链（谁产的、谁消费的、什么时候写的）
  2. 把「绿了但证据不成立」单独标成 UNSOUND（探针缺失、STL 缺失这类）
  3. 把「全绿」本身当信号（可疑签名，见 contract.suspicions）

为什么不写进 assemble_report.py
-------------------------------
总判的职责是给交付结论；工作台的职责是让人看清**为什么**是这个结论，以及
下一步该回哪。两者混在一处，就是又一次「生产者兼判官」。

退出码（100 号段，避开既有业务号段）
    0   WORKBENCH_OK
    100 WORKBENCH_SCAN_FAILED       无可用运行目录 / 契约表读不到
    101 WORKBENCH_CONTRACT_DRIFT    接口表与代码/SCHEMA 不符
    102 WORKBENCH_SELFTEST_FAILED   合成夹具自检未通过

用法
----
    python scripts/workbench_scan.py                       # 扫 sample_job
    python scripts/workbench_scan.py <run_dir> [<run_dir> …] [--out <目录>]
    python scripts/workbench_scan.py --check-contract       # 只做契约漂移检查
    python scripts/workbench_scan.py --selftest             # 合成夹具自检
"""

from __future__ import annotations

import argparse
import datetime
import html
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import logio  # noqa: E402
if HERE not in sys.path:
    sys.path.insert(0, HERE)

EXIT_OK = 0
EXIT_SCAN_FAILED = 100
EXIT_CONTRACT_DRIFT = 101
EXIT_SELFTEST_FAILED = 102

CONTRACT_TABLE = os.path.join(ROOT, "contracts", "subsystem_contract.yaml")
CHECKPOINT_TABLE = os.path.join(ROOT, "contracts", "checkpoints.yaml")

# 灯态。GREEN/WAIVED 都不阻断；NOT_REQUIRED 是合同没声明（不是没跑）。
GREEN = "GREEN"
RED = "RED"
MISSING = "MISSING"
WAIVED = "WAIVED"
NOT_REQUIRED = "NOT_REQUIRED"
UNSOUND = "UNSOUND"

STATE_LABEL = {
    GREEN: "绿",
    RED: "红",
    MISSING: "缺证",
    WAIVED: "弃权",
    NOT_REQUIRED: "未声明",
    UNSOUND: "绿而不成立",
}

BLOCKING = (RED, MISSING, UNSOUND)


# ---- 小工具：不用 .get("字面量") -------------------------------------------
# check_wiring.py 会把 `.get("x")` / `["x"]` 里的字面量当成「脚本读了哪个合同字段」
# 去和 SCHEMA 比对。本文件的读取目标是**证据 JSON**（status / count / verdict），
# 不是合同字段；写成字面量会被误记成野字段。统一走下面两个取值函数。
def _fld(obj, key, default=None):
    if isinstance(obj, dict) and key in obj:
        val = obj[key]
        return default if val is None else val
    return default


def _dotted(obj, path, default=None):
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return default if cur is None else cur


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def _read_yaml(path):
    import yaml
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _unwrap(raw):
    """与 assemble_report.unwrap_result 同口径：内层 result 优先，verdict≡status。

    优先直接 import 复用——两处各写一份解包逻辑，就是下一个
    「证据明明有、报告说缺」的来源。import 失败才退回本地实现。
    """
    try:
        from assemble_report import unwrap_result
        return unwrap_result(raw)
    except Exception:
        pass
    if not isinstance(raw, dict):
        return {}
    inner = raw["result"] if isinstance(raw.get("result"), dict) else {}
    view = dict(raw)
    view.pop("result", None)
    view.update(inner)
    if not view.get("status") and inner.get("verdict"):
        view["status"] = inner["verdict"]
    return view


def _schema_paths():
    """把 validate_contract.SCHEMA 走成一串点分路径，用于校验 requires.path。"""
    try:
        from validate_contract import SCHEMA
    except Exception:
        return None

    out = set()

    def walk(node, prefix):
        if not isinstance(node, dict):
            return
        kind = node.get("t")
        if kind == "dict":
            for key, child in (node.get("children") or {}).items():
                p = (prefix + "." + key) if prefix else key
                out.add(p)
                walk(child, p)
        elif kind == "list":
            walk(node.get("item"), prefix)

    walk(SCHEMA, "")
    return out


# ---- 契约漂移检查 ----------------------------------------------------------
def check_contract(ctx):
    """接口表 ↔ 代码 的双向对账。任何一条不符都返回问题列表（非空即 101）。

    这条闸治的病，就是这技能自己的 A 类断链：声明层与消费层是两处独立代码，
    中间没有任何机制保证它们对得上。本表若写错一个 requires.path，后果不是
    报错，而是门禁**静默变成不需要**——所以必须启动即校验。
    """
    problems = []

    # 1. logio 常量：文件名真源
    try:
        import logio
    except Exception as exc:
        return ["无法 import logio：%s" % exc]
    art_ids = set()
    for art in ctx["artifacts"]:
        aid = _fld(art, "id")
        art_ids.add(aid)
        const = _fld(art, "logio_const")
        if not const:
            continue
        val = getattr(logio, const, None)
        if val is None:
            problems.append("构件 %s 声明的 logio 常量 %s 不存在" % (aid, const))
        elif val != _fld(art, "file"):
            problems.append("构件 %s 文件名与 logio.%s 不符：%s vs %s"
                            % (aid, const, _fld(art, "file"), val))
        others = [a for a in ctx["artifacts"]
                  if _fld(a, "logio_const") == const and _fld(a, "id") != aid]
        if others:
            problems.append("logio 常量 %s 被多个构件共用" % const)

    # 2. 门禁引用的构件必须存在
    gate_ids = set()
    for gate in ctx["gates"]:
        gid = _fld(gate, "id")
        gate_ids.add(gid)
        for ref in [_fld(gate, "artifact")] + list(_fld(gate, "sound_artifacts", []) or []):
            if ref and ref not in art_ids:
                problems.append("门禁 %s 引用了不存在的构件 %s" % (gid, ref))
        for rule in (_fld(gate, "sound_rules", []) or []):
            ref = _fld(rule, "artifact")
            if ref and ref not in art_ids:
                problems.append("门禁 %s 的 sound_rule 引用了不存在的构件 %s"
                                % (gid, ref))

    # 3. requires.path 必须是 SCHEMA 真路径（防「静默变成不需要」）
    paths = _schema_paths()
    if paths is None:
        problems.append("无法 import validate_contract.SCHEMA，requires.path 未校验")
    else:
        for gate in ctx["gates"]:
            for req in (_fld(gate, "requires", []) or []):
                p = _fld(req, "path")
                if p and p not in paths:
                    problems.append("门禁 %s 的 requires.path=%s 不在合同 SCHEMA 里"
                                    "（该门禁会静默变成「未声明」）"
                                    % (_fld(gate, "id"), p))

    # 4. 可疑签名：声明了就必须真的实现（与 check_thresholds 的 REGISTRY 同规矩）
    declared = {_fld(s, "id") for s in (_fld(ctx["contract"], "suspicions", []) or [])}
    implemented = set(SUSPICION_RULES)
    for sid in sorted(declared - implemented):
        problems.append("可疑签名 %s 已声明但未实现" % sid)
    for sid in sorted(implemented - declared):
        problems.append("可疑签名 %s 已实现但未在接口表登记" % sid)

    # 5. 回滚表：gate 必须是已知门禁（含伪门禁 contract）与构件 id
    for rb in (_fld(ctx["checkpoints"], "rollback", []) or []):
        g = _fld(rb, "gate")
        if g and g not in gate_ids and g != "contract":
            problems.append("回滚规则 %s 指向未知门禁 %s" % (_fld(rb, "id"), g))
        for ref in (_fld(rb, "invalidates", []) or []):
            if ref not in art_ids:
                problems.append("回滚规则 %s 作废了不存在的构件 %s"
                                % (_fld(rb, "id"), ref))

    # 6. subsystem 声明的脚本必须真实存在
    for sub in (_fld(ctx["contract"], "subsystems", []) or []):
        for fn in (_fld(sub, "scripts", []) or []):
            if not os.path.isfile(os.path.join(HERE, fn)):
                problems.append("子系统 %s 声明的脚本 %s 不存在"
                                % (_fld(sub, "id"), fn))

    return problems


# ---- 单目录扫描 ------------------------------------------------------------
def _resolve(art, bases):
    """在 bases × dirs 里找构件文件，返回 (绝对路径, 相对 run 目录的展示名)。"""
    dirs = _fld(art, "dirs", ["."]) or ["."]
    names = [_fld(art, "file")] + list(_fld(art, "aliases", []) or [])
    for base in bases:
        for sub in dirs:
            for name in names:
                cand = (os.path.join(base, name) if sub == "."
                        else os.path.join(base, sub, name))
                if os.path.isfile(cand):
                    rel = os.path.relpath(cand, base).replace("\\", "/")
                    return cand, rel
    return None, None


def _read_status(path, status_path):
    """按 status_path 取状态值。status_path 为 None 表示该构件不是判定报告。"""
    if not status_path:
        return None
    raw = _read_json(path)
    if raw is None:
        return None
    if "." in status_path:
        val = _dotted(raw, status_path)
        return val if isinstance(val, str) else None
    view = _unwrap(raw)
    val = _fld(view, status_path)
    return val if isinstance(val, str) else None


def _mtime(path):
    try:
        return datetime.datetime.fromtimestamp(os.path.getmtime(path)).strftime(
            "%m-%d %H:%M")
    except OSError:
        return ""


def _require_satisfied(requires, contract):
    """any-of。requires 为空 = 恒常必需。"""
    if not requires:
        return True
    for req in requires:
        path = _fld(req, "path")
        mode = _fld(req, "mode", "truthy")
        val = _dotted(contract, path)
        if mode == "truthy" and bool(val):
            return True
        if mode == "nonempty":
            try:
                if len(val) > 0:
                    return True
            except TypeError:
                pass
        if mode == "equals" and val == _fld(req, "value"):
            return True
    return False


def scan_job(ctx, run_dir, contract_path=None):
    run_dir = os.path.abspath(run_dir)
    cpath = contract_path or os.path.join(run_dir, "cad_job.yaml")
    try:
        import yaml
        with open(cpath, "r", encoding="utf-8") as fh:
            contract = yaml.safe_load(fh) or {}
    except Exception:
        contract = {}

    bases = [run_dir]
    cdir = os.path.dirname(os.path.abspath(cpath))
    if cdir not in bases:
        bases.append(cdir)

    # --- 线束 ---
    found = {}
    artifacts = []
    for art in ctx["artifacts"]:
        path, rel = _resolve(art, bases)
        status = _read_status(path, _fld(art, "status_path")) if path else None
        found[_fld(art, "id")] = path
        artifacts.append({
            "id": _fld(art, "id"),
            "file": rel or _fld(art, "file"),
            "owner": _fld(art, "owner"),
            "producer": _fld(art, "producer"),
            "present": bool(path),
            "status": status,
            "mtime": _mtime(path) if path else "",
            "path": path,
        })
    art_by_id = {a["id"]: a for a in artifacts}

    # --- 七盏灯 ---
    gates = []
    for gate in ctx["gates"]:
        gid = _fld(gate, "id")
        required = _require_satisfied(_fld(gate, "requires", []) or [], contract)
        main = art_by_id.get(_fld(gate, "artifact"), {})
        state, detail = NOT_REQUIRED, "合同未声明此门禁"
        if required:
            if not main.get("present"):
                state = MISSING
                detail = "%s 未落盘（%s 未产出）" % (
                    main.get("file", "?"), main.get("producer") or "生产者")
            else:
                st = main.get("status")
                if st in (_fld(gate, "pass", []) or []):
                    state, detail = GREEN, st
                elif st in (_fld(gate, "waiver", []) or []):
                    state, detail = WAIVED, st
                elif st:
                    state, detail = RED, st
                else:
                    state, detail = RED, "报告无 status 字段"

            # 绿灯但证据不成立
            if state == GREEN:
                for ref in (_fld(gate, "sound_artifacts", []) or []):
                    if not art_by_id.get(ref, {}).get("present"):
                        state = UNSOUND
                        detail = "缺 %s，绿灯不成立" % art_by_id.get(
                            ref, {}).get("file", ref)
                        break
            if state == GREEN:
                for rule in (_fld(gate, "sound_rules", []) or []):
                    ref = _fld(rule, "artifact")
                    apath = art_by_id.get(ref, {}).get("path")
                    if not apath:
                        state = UNSOUND
                        detail = "缺 %s，绿灯不成立" % ref
                        break
                    raw = _read_json(apath) or {}
                    val = _dotted(raw, _fld(rule, "path"))
                    if val != _fld(rule, "equals"):
                        state = UNSOUND
                        detail = _fld(rule, "msg") or "证据与结论矛盾"
                        break

        fix = ""
        for rb in (_fld(ctx["checkpoints"], "rollback", []) or []):
            if _fld(rb, "gate") == gid:
                fix = "退回 %s · 重跑 %s · 需要 SW：%s" % (
                    _fld(rb, "rollback_to"), _fld(rb, "rerun"),
                    "是" if _fld(rb, "needs_sw") else "否")
                break

        gates.append({
            "id": gid,
            "name": _fld(gate, "name"),
            "short": _fld(gate, "short") or _fld(gate, "name"),
            "owner": _fld(gate, "owner"),
            "state": state,
            "label": STATE_LABEL[state],
            "detail": detail,
            "artifact": main.get("file"),
            "fix": fix if state in BLOCKING else "",
        })

    # --- 可疑签名 ---
    suspicions = []
    for sid, rule in SUSPICION_RULES.items():
        hit = rule(gates, art_by_id, contract)
        if hit:
            decl = {}
            for s in (_fld(ctx["contract"], "suspicions", []) or []):
                if _fld(s, "id") == sid:
                    decl = s
            suspicions.append({
                "id": sid,
                "severity": _fld(decl, "severity", "medium"),
                "desc": _fld(decl, "desc", ""),
                "evidence": hit,
            })

    # --- 断点 ---
    cp_raw = _read_json(os.path.join(run_dir, _fld(
        _fld(ctx["checkpoints"], "meta", {}) or {}, "checkpoint_file",
        "checkpoint.json"))) or {}
    stages = _fld(cp_raw, "stages", {}) or {}
    blocking = [g for g in gates if g["state"] in BLOCKING]
    overall = "FAILED" if blocking else "PASSED"
    if gates and all(g["state"] == NOT_REQUIRED for g in gates):
        overall = "EMPTY"

    summary = {k: 0 for k in (GREEN, RED, MISSING, WAIVED, NOT_REQUIRED, UNSOUND)}
    for g in gates:
        summary[g["state"]] += 1

    # --- 目视签认摘要（v1.7.0）---
    # 只显示灯态不够：人要能一眼看到「谁看过、看到了什么、这份签认还作不作数」。
    # 这三样分散在签认文件与判官结论里，扫到一起才对得起「工作台」三个字。
    _rv = art_by_id.get("visual_review") or {}
    _vd = art_by_id.get("visual_verdict") or {}
    _rv_doc = (_read_json(_rv.get("path")) or {}) if _rv.get("present") else {}
    visual_signoff = {
        "signed": bool(_rv.get("present")),
        "reviewer": _fld(_rv_doc, "reviewer"),
        "signed_at": _fld(_rv_doc, "signed_at"),
        "findings": _fld(_rv_doc, "findings", []) or [],
        "verdict": _vd.get("status"),
        "stale": _vd.get("status") == "VISUAL_STALE",
    }

    return {
        "job_id": _dotted(contract, "job.id", os.path.basename(run_dir)),
        "run_dir": run_dir,
        "contract_path": cpath,
        "contract_present": os.path.isfile(cpath),
        "overall": overall,
        "gates": gates,
        "artifacts": artifacts,
        "suspicions": suspicions,
        "summary": summary,
        "visual_signoff": visual_signoff,
        "checkpoint": {
            "last_status": _fld(cp_raw, "last_status"),
            "fingerprint": _fld(cp_raw, "contract_fingerprint"),
            "stages": stages,
        },
    }


# ---- 可疑签名实现（id 必须与接口表 suspicions 一一对应）-------------------
def _susp_all_green_without_visual(gates, art_by_id, contract):
    vis = [g for g in gates if g["id"] == "visual"][0]
    if vis["state"] not in (MISSING, NOT_REQUIRED):
        return ""
    others = [g for g in gates if g["id"] != "visual"]
    if others and all(g["state"] in (GREEN, WAIVED, NOT_REQUIRED) for g in others):
        return "其余 %d 盏全绿/未声明，唯目视未跑 —— 数字自洽不等于看过了" % len(others)
    return ""


def _susp_geometry_unverified(gates, art_by_id, contract):
    by = {g["id"]: g for g in gates}
    mate, dof = by.get("mate"), by.get("dof")
    if not mate or not dof:
        return ""
    # 弃权与未声明等价看待：都是「这道闸这次没约束几何」。
    # 只判 NOT_REQUIRED 会漏掉「合同声明了但因故弃权」这种更常见的形态。
    if mate["state"] in (WAIVED, NOT_REQUIRED) and dof["state"] in (WAIVED,
                                                                   NOT_REQUIRED):
        return "配合构型 %s、能动性 %s：孔位与运动都没有一道闸在约束" % (
            mate["label"], dof["label"])
    return ""


def _susp_structure_waived(gates, art_by_id, contract):
    for g in gates:
        if g["id"] == "structure" and g["state"] == WAIVED:
            return "结构取证已豁免：装配自洽但「是不是那个东西」无人验证"
    return ""


def _detector_control():
    """读检测器对照记录（机器级，不属于任何一次运行）。

    干涉判绿有两种可能：真没干涉，或者检测器空转。日志、探针自检都区分不了，
    只有「造一个必然重叠的工况看它报不报」能区分。这份记录就是那次对照的结果。
    """
    p = os.path.join(ROOT, "workbench", "interference_control.json")
    if not os.path.isfile(p):
        return None
    d = _read_json(p)
    return d if isinstance(d, dict) else None


def _susp_detector_may_be_dead(gates, art_by_id, contract):
    by = {g["id"]: g for g in gates}
    intf = by.get("interference")
    # GREEN 与 UNSOUND 都要看：探针缺失时门禁已被降为 UNSOUND（阻断），
    # 但「为什么降」这件事必须单独说出来，否则人只看到一盏粉灯。
    if not intf or intf["state"] not in (GREEN, UNSOUND):
        return ""
    probe = art_by_id.get("interference_probe", {})
    if not probe.get("present"):
        return "干涉灯 %s，但没有探针证据 —— 无法区分真没干涉与检测器空转" % intf["label"]
    ctrl = _detector_control()
    if ctrl and ctrl.get("verdict") and ctrl["verdict"] != "ALIVE":
        return "干涉灯 %s，但检测器对照结论是 %s —— %s" % (
            intf["label"], ctrl["verdict"], ctrl.get("reason", "")[:80])
    return ""


def _susp_checkpoint_stale(gates, art_by_id, contract):
    blocking = [g for g in gates if g["state"] in BLOCKING]
    cp = art_by_id.get("checkpoint", {})
    if not blocking or not cp.get("path"):
        return ""
    raw = _read_json(cp["path"]) or {}
    if _fld(raw, "last_status") == "PASSED":
        return "断点记录 last_status=PASSED，当前实测有 %d 盏不通过" % len(blocking)
    return ""


SUSPICION_RULES = {
    "all_green_without_visual": _susp_all_green_without_visual,
    "geometry_unverified": _susp_geometry_unverified,
    "structure_waived": _susp_structure_waived,
    "detector_may_be_dead": _susp_detector_may_be_dead,
    "checkpoint_stale": _susp_checkpoint_stale,
}


# ---- 看板渲染 --------------------------------------------------------------
CSS = """
:root{--ink:#2C2C2A;--ink2:#5F5E5A;--ink3:#888780;--line:rgba(0,0,0,.12);
--bg:#FFFFFF;--bg2:#FAFAF8;--bg3:#F4F3EF}
*{box-sizing:border-box}
body{margin:0;background:var(--bg3);color:var(--ink);
font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",system-ui,sans-serif}
header{padding:22px 28px 14px;background:var(--bg);border-bottom:.5px solid var(--line)}
h1{margin:0;font-size:17px;font-weight:500}
.sub{color:var(--ink2);font-size:12px;margin-top:4px}
.chips{margin-top:12px;display:flex;gap:8px;flex-wrap:wrap}
.chip{font-size:12px;padding:3px 10px;border-radius:20px;border:.5px solid var(--line);
background:var(--bg2);color:var(--ink2)}
main{padding:18px 28px 40px;max-width:1180px;margin:0 auto}
.job{background:var(--bg);border:.5px solid var(--line);border-radius:12px;
padding:16px 18px;margin-bottom:18px}
.jobhead{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.jid{font-size:15px;font-weight:500}
.verdict{font-size:12px;padding:2px 9px;border-radius:5px;border:.5px solid}
.v-pass{background:#E1F5EE;border-color:#0F6E56;color:#04342C}
.v-fail{background:#FCEBEB;border-color:#A32D2D;color:#501313}
.v-empty{background:#F1EFE8;border-color:#888780;color:#444441}
.path{font-size:11px;color:var(--ink3);width:100%;word-break:break-all;
font-family:ui-monospace,Consolas,monospace}
.lamps{display:grid;grid-template-columns:repeat(7,1fr);gap:8px;margin:14px 0}
.lamp{border:.5px solid;border-radius:8px;padding:9px 6px;text-align:center}
.lname{font-size:12px;font-weight:500;color:inherit}
.lstate{font-size:11px;margin-top:2px;opacity:.85}
.ldet{font-size:10px;margin-top:3px;opacity:.7;word-break:break-all;line-height:1.35}
.s-green{background:#E1F5EE;border-color:#0F6E56;color:#04342C}
.s-red{background:#FCEBEB;border-color:#A32D2D;color:#501313}
.s-missing{background:#FAEEDA;border-color:#854F0B;color:#412402}
.s-waived{background:#EEEDFE;border-color:#534AB7;color:#26215C}
.s-notreq{background:#F4F3EF;border-color:#B4B2A9;color:#444441}
.s-unsound{background:#FBEAF0;border-color:#993556;color:#4B1528}
.susp{border-left:2px solid #A32D2D;background:#FCEBEB;padding:9px 12px;
border-radius:0 8px 8px 0;margin:10px 0;font-size:12px;color:#501313}
.susp.med{border-color:#854F0B;background:#FAEEDA;color:#412402}
.susp.low{border-color:#888780;background:#F4F3EF;color:#444441}
.susp b{font-weight:500}
/* 目视签认：这一条不是「指标」，是「有没有人看过」 */
.vis{margin:10px 0 2px;padding:9px 12px;border-left:2px solid #888780;
background:#F4F3EF;color:#3B3A36;font-size:12.5px}
.vis b{font-weight:500}
.vis.ok{border-color:#0F6E56;background:#E1F5EE;color:#04342C}
.vis.stale{border-color:#A32D2D;background:#FCEBEB;color:#501313}
.vis.bad{border-color:#A32D2D;background:#FCEBEB;color:#501313}
.vis.warn{border-color:#854F0B;background:#FAEEDA;color:#412402}
.vis .fnd{margin:3px 0 0 14px;font-size:12px;opacity:.85}
.fixes{margin:10px 0 4px;font-size:12px;color:var(--ink2)}
.fixes div{padding:3px 0}
.fixes code{background:var(--bg3);padding:1px 5px;border-radius:4px;
font-family:ui-monospace,Consolas,monospace;font-size:11px}
table{width:100%;border-collapse:collapse;font-size:12px;margin-top:8px}
th{text-align:left;font-weight:500;color:var(--ink2);padding:6px 8px;
border-bottom:.5px solid var(--line);white-space:nowrap}
td{padding:5px 8px;border-bottom:.5px solid rgba(0,0,0,.06);vertical-align:top}
td.mono{font-family:ui-monospace,Consolas,monospace;font-size:11px;
word-break:break-all;color:var(--ink2)}
.absent{color:#A32D2D}
.muted{color:var(--ink3)}
.cp{margin-top:12px;font-size:12px;color:var(--ink2)}
.cp span{display:inline-block;background:var(--bg2);border:.5px solid var(--line);
border-radius:5px;padding:2px 8px;margin:3px 6px 0 0}
footer{padding:14px 28px 28px;color:var(--ink3);font-size:11px;max-width:1180px;
margin:0 auto}
.legend span{display:inline-block;margin-right:12px}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;
margin-right:4px;vertical-align:middle}
h2{font-size:13px;font-weight:500;margin:16px 0 6px;color:var(--ink2)}
"""

STATE_CLASS = {
    GREEN: "s-green", RED: "s-red", MISSING: "s-missing",
    WAIVED: "s-waived", NOT_REQUIRED: "s-notreq", UNSOUND: "s-unsound",
}


def render_html(jobs, check_problems, generated):
    e = html.escape
    out = ["<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">",
           "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">",
           "<title>SW2024 装配工作台</title><style>", CSS, "</style></head><body>"]

    tot = {k: 0 for k in (GREEN, RED, MISSING, WAIVED, NOT_REQUIRED, UNSOUND)}
    for j in jobs:
        for k in tot:
            tot[k] += j["summary"][k]
    sus = sum(len(j["suspicions"]) for j in jobs)

    out.append("<header><h1>SW2024 装配工作台</h1>")
    out.append("<div class=\"sub\">只读看板 · 生成于 %s · 接口表 contracts/subsystem_contract.yaml"
               "</div>" % e(generated))
    out.append("<div class=\"chips\">")
    out.append("<span class=\"chip\">运行目录 %d 个</span>" % len(jobs))
    for st in (GREEN, WAIVED, MISSING, RED, UNSOUND):
        if tot[st]:
            out.append("<span class=\"chip\">%s %d</span>" % (STATE_LABEL[st], tot[st]))
    if sus:
        out.append("<span class=\"chip\">可疑签名 %d 条</span>" % sus)
    out.append("</div></header><main>")

    for j in jobs:
        vclass = {"PASSED": "v-pass", "FAILED": "v-fail"}.get(j["overall"], "v-empty")
        out.append("<section class=\"job\"><div class=\"jobhead\">")
        out.append("<span class=\"jid\">%s</span>" % e(str(j["job_id"])))
        out.append("<span class=\"verdict %s\">%s</span>" % (vclass, e(j["overall"])))
        out.append("<span class=\"chip\">绿 %d · 红 %d · 缺证 %d · 弃权 %d</span>"
                   % (j["summary"][GREEN], j["summary"][RED],
                      j["summary"][MISSING], j["summary"][WAIVED]))
        out.append("<div class=\"path\">%s</div></div>" % e(j["run_dir"]))

        out.append("<div class=\"lamps\">")
        for g in j["gates"]:
            out.append("<div class=\"lamp %s\"><div class=\"lname\">%s</div>"
                       "<div class=\"lstate\">%s</div><div class=\"ldet\">%s</div></div>"
                       % (STATE_CLASS[g["state"]], e(g["short"]),
                          e(g["label"]), e(g["detail"] or "")))
        out.append("</div>")

        for s in j["suspicions"]:
            cls = {"high": "", "medium": "med", "low": "low"}.get(s["severity"], "med")
            out.append("<div class=\"susp %s\"><b>可疑签名 · %s</b> — %s<br>%s</div>"
                       % (cls, e(s["id"]), e(s["desc"]), e(s["evidence"])))

        # 目视签认：灯态只说「过没过」，这里说「谁看的、看到什么、还算不算数」。
        # 6204 那次事故缺的正是这一行 —— 四盏灯全绿，没有一个人看过图。
        vs = j["visual_signoff"]
        if not vs["signed"] and not vs["verdict"]:
            out.append("<div class=\"vis bad\"><b>目视</b> 未签认 —— "
                       "没有任何人看过这张图，其余绿灯不构成验收</div>")
        else:
            if vs["stale"]:
                cls, txt = "stale", "签认失效：图已重渲染，签的是旧图"
            elif vs["verdict"] == "VISUAL_OK":
                cls, txt = "ok", "签认有效且已复核"
            elif not vs["verdict"]:
                cls, txt = "warn", "已签认，但判官尚未复核"
            else:
                cls, txt = "bad", "目视未通过（%s）" % e(str(vs["verdict"]))
            out.append("<div class=\"vis %s\"><b>目视</b> %s · %s · %s"
                       % (cls, e(str(vs["reviewer"] or "?")),
                          e(str(vs["signed_at"] or "")[:19]), txt))
            for f in vs["findings"][:4]:
                out.append("<div class=\"fnd\">· %s</div>" % e(str(f)))
            out.append("</div>")

        fixes = [g for g in j["gates"] if g["fix"]]
        if fixes:
            out.append("<div class=\"fixes\"><b>下一步</b>")
            for g in fixes:
                out.append("<div>%s：<code>%s</code></div>"
                           % (e(g["name"]), e(g["fix"])))
            out.append("</div>")

        out.append("<h2>证据总线</h2><table><tr><th>构件</th><th>归属</th>"
                   "<th>生产者</th><th>状态</th><th>落盘</th><th>时间</th></tr>")
        for a in j["artifacts"]:
            mark = e(a["file"]) if a["present"] else \
                ("<span class=\"absent\">%s（缺）</span>" % e(a["file"]))
            st = e(a["status"]) if a["status"] else "<span class=\"muted\">—</span>"
            out.append("<tr><td class=\"mono\">%s</td><td>%s</td><td class=\"mono\">%s</td>"
                       "<td>%s</td><td>%s</td><td class=\"muted\">%s</td></tr>"
                       % (mark, e(str(a["owner"])), e(str(a["producer"])), st,
                          "是" if a["present"] else "<span class=\"absent\">否</span>",
                          e(a["mtime"])))
        out.append("</table>")

        cp = j["checkpoint"]
        out.append("<div class=\"cp\"><b>断点</b> · last_status=%s"
                   % e(str(cp["last_status"] or "—")))
        for k, v in (cp["stages"] or {}).items():
            out.append("<span>%s · %s</span>" % (e(str(k)), e(str(v))))
        if not cp["stages"]:
            out.append("<span class=\"muted\">尚无断点记录（需要跑过总判）</span>")
        out.append("</div></section>")

    out.append("</main><footer>")
    ctrl = _detector_control()
    if not ctrl:
        out.append("<div class=\"susp\"><b>干涉检测器未做对照</b><br>"
                   "本机没有 workbench/interference_control.json。在没有对照之前，"
                   "「零干涉」的绿只能读作「检测器没报」，不能读作「真的没有干涉」。"
                   "跑一次：<code>interference_control.py --part &lt;某个.SLDPRT&gt;</code></div>")
    elif ctrl.get("verdict") != "ALIVE":
        out.append("<div class=\"susp\"><b>干涉检测器对照未通过：%s</b><br>%s</div>"
                   % (e(str(ctrl.get("verdict"))), e(str(ctrl.get("reason", "")))))
    else:
        out.append("<div>干涉检测器对照：ALIVE（重叠工况报 %s、分离工况报 %s）——"
                   " 检测器在真实响应，零干涉的绿才有意义。</div>"
                   % (e(str((ctrl.get("cases") or {}).get("overlap", {}).get("count"))),
                      e(str((ctrl.get("cases") or {}).get("separate", {}).get("count")))))
    if check_problems:
        out.append("<div class=\"susp\"><b>接口表与代码不符 %d 条</b><br>%s</div>"
                   % (len(check_problems), "<br>".join(e(p) for p in check_problems)))
    else:
        out.append("<div>接口表自检：文件名与 logio 常量一致、requires 路径均在 "
                   "SCHEMA 内、可疑签名声明与实现一一对应。</div>")
    out.append("<div class=\"legend\" style=\"margin-top:10px\">")
    for st in (GREEN, WAIVED, MISSING, RED, UNSOUND, NOT_REQUIRED):
        color = {"s-green": "#0F6E56", "s-waived": "#534AB7", "s-missing": "#854F0B",
                 "s-red": "#A32D2D", "s-unsound": "#993556",
                 "s-notreq": "#B4B2A9"}[STATE_CLASS[st]]
        out.append("<span><span class=\"dot\" style=\"background:%s\"></span>%s</span>"
                   % (color, STATE_LABEL[st]))
    out.append("</div>")
    out.append("<div style=\"margin-top:8px\">本页只汇总既有门禁自己落盘的状态，"
               "不产生任何新判定；绿而不成立（UNSOUND）是工作台新增的第五种灯态，"
               "含义是「报告说通过，但支撑它的证据不在」。</div>")
    out.append("</footer></body></html>")
    return "".join(out)


# ---- 自检：合成夹具，证明该亮时亮、该红时红 --------------------------------
def _write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        if isinstance(obj, (dict, list)):
            json.dump(obj, fh, ensure_ascii=False, indent=2)
        else:
            fh.write(obj)


def _png(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(bytes.fromhex(
            "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
            "1f15c4890000000d4944415478da63f8ffff3f0005fe02fea735d0e70000"
            "000049454e44ae426082"))


def _sign_visual(run, reviewer="human:fixture"):
    """给夹具补一份人工签认，并让真实的目视判官算出结论。

    为什么夹具也要签：v1.7.0 起目视闸要求 `review/visual_review.json`。
    夹具若只放一张 preview.png，它演示的就不是「全绿」而是「图有、没人看」
    —— 那会让看板自检失去正例，也会让 judge_proto 的「七闸全绿」用例
    指向一个已经不存在的状态。

    这里刻意不手写 `VISUAL_OK`：签认的 sha256 由真实文件算出，结论由
    verify_visual.py 真跑一遍得出。夹具若手写状态字，它证明的就是夹具
    作者的想法，而不是判官的行为。
    """
    img = os.path.join(run, "review", "preview.png")
    if not os.path.isfile(img):
        return None
    import hashlib
    import subprocess

    h = hashlib.sha256()
    with open(img, "rb") as fh:
        h.update(fh.read())
    st = os.stat(img)
    _write(os.path.join(run, "review", logio.EVIDENCE_VISUAL_REVIEW), {
        "status": "SIGNED",
        "verdict": "pass",
        "reviewer": reviewer,
        "method": "human_eye",
        "signed_at": "2026-10-26T21:00:00+08:00",
        "run_id": os.path.basename(run),
        "image": "review/preview.png",
        "image_sha256": h.hexdigest(),
        "image_bytes": st.st_size,
        "image_mtime": int(st.st_mtime),
        "findings": ["合成夹具：两件均已就位、无悬空件",
                     "视图非纯白，轮廓可辨"],
        "problem": "",
        "tool": "workbench_scan.py/fixture",
    })
    script = os.path.join(ROOT, "scripts", "verify_visual.py")
    if not os.path.isfile(script):
        return None
    return subprocess.run([sys.executable, script, run],
                          capture_output=True, text=True)


def _fixture(tmp, kind):
    """造一份最小运行目录。kind: green / missing / waiver / no_visual"""
    run = os.path.join(tmp, kind)
    contract = {
        "job": {"id": "wb-%s" % kind, "type": "assembly"},
        "source": {"base_dir": ".", "files": [{"path": "a.SLDPRT", "role": "base"}]},
        "assembly": {"base_component": "a.SLDPRT", "components": [],
                     "mates": [{"type": "concentric"}]},
        "acceptance": {"assembly_identity": {"expected_components": 2},
                       "dof_probe": {"driver": "a", "angle_deg": 10}},
        "evidence": {"status": "verified", "part_list": [{"name": "a"}]},
    }
    if kind == "no_visual":
        contract["evidence"]["status"] = "waived"
        contract["evidence"]["waive_reason"] = "合成夹具：只验可疑签名"
    import yaml
    _write(os.path.join(run, "cad_job.yaml"), yaml.safe_dump(
        contract, allow_unicode=True))
    _write(os.path.join(run, "assembly.SLDASM"), "stub")
    _write(os.path.join(run, "logs", "vba_exec.log"), "XFORM_OK\n")

    if kind == "missing":
        # 只给 mesh，其余全缺：应当出现 缺证/红 而不是静默全绿
        _write(os.path.join(run, "export", "assembly.stl"), "stub")
        _write(os.path.join(run, "logs", "mass_properties.json"), {"volume": 1})
        _write(os.path.join(run, "review", "mesh_assertions.json"),
               {"status": "PASSED"})
        return run

    if kind == "waiver":
        _write(os.path.join(run, "export", "assembly.stl"), "stub")
        _write(os.path.join(run, "logs", "mass_properties.json"), {"volume": 1})
        _write(os.path.join(run, "review", "mesh_assertions.json"),
               {"status": "PASSED", "measured": {"is_watertight": True},
                "gates": {"watertight": {"expected": True, "actual": True,
                                         "passed": True}}})
        _write(os.path.join(run, "review", "interference.json"),
               {"status": "PASSED", "measured": {"count": 0,
                                                 "max_volume_mm3": 0.0}})
        _write(os.path.join(run, "review", "interference_probe.json"), {"count": 0})
        _write(os.path.join(run, "review", "assembly_tree.json"),
               {"status": "PASSED", "measured": {"count": 2, "mate_count": 1}})
        _write(os.path.join(run, "review", "mate_geometry.json"),
               {"status": "NO_CYL_TARGETS", "checked": 0,
                "tolerances": {"xy_mm": 1.0, "z_mm": 1.5, "dia_mm": 0.3},
                "details": []})
        _write(os.path.join(run, "review", "dof_probe.json"),
               {"result": {"verdict": "DOF_NO_PARAM"}, "drive": [], "control": []})
        _write(os.path.join(run, "review", "structure.json"),
               {"status": "STRUCTURE_WAIVED", "waive_reason": "合成夹具",
                "checks": []})
        # 目视没有弃权语义（合同 verified 就必须要图），所以这里给真图 + 真签认，
        # 让「弃权不判死」这条用例只受构型/能动/结构三处弃权影响。
        _write(os.path.join(run, "review", "visual.json"), {"status": "PREVIEW_OK"})
        _png(os.path.join(run, "review", "preview.png"))
        _sign_visual(run)
        return run

    # green / no_visual 共用：全绿
    # 证据形状要向真实报告看齐（带原始测量），否则 judge_proto 的
    # 「判决能否由证据复算」检查在夹具上永远给不出有区分度的结果。
    _write(os.path.join(run, "export", "assembly.stl"), "stub")
    _write(os.path.join(run, "logs", "mass_properties.json"), {"volume": 1})
    _write(os.path.join(run, "review", "mesh_assertions.json"),
           {"status": "PASSED",
            "measured": {"is_watertight": True, "volume_mm3": 1000.0,
                         "body_count": 1},
            "gates": {"watertight": {"expected": True, "actual": True,
                                     "passed": True}}})
    _write(os.path.join(run, "review", "interference.json"),
           {"status": "PASSED",
            "measured": {"count": 0, "max_volume_mm3": 0.0}})
    _write(os.path.join(run, "review", "interference_probe.json"), {"count": 0})
    _write(os.path.join(run, "review", "assembly_tree.json"),
           {"status": "PASSED", "measured": {"count": 2, "mate_count": 1}})
    _write(os.path.join(run, "review", "mate_geometry.json"),
           {"status": "MATE_GEOMETRY_OK", "checked": 1,
            "tolerances": {"xy_mm": 1.0, "z_mm": 1.5, "dia_mm": 0.3},
            "details": []})
    _write(os.path.join(run, "review", "dof_probe.json"),
           {"result": {"verdict": "DOF_OK"}, "drive": [], "control": []})
    _write(os.path.join(run, "review", "structure.json"),
           {"status": "STRUCTURE_OK", "checks": []})
    if kind == "green":
        _write(os.path.join(run, "review", "visual.json"), {"status": "PREVIEW_OK"})
        _png(os.path.join(run, "review", "preview.png"))
        _sign_visual(run)
    return run


def run_selftest(ctx):
    """四份合成夹具，正反两头都要有证据：该亮时亮、该红时红、弃权不判死。"""
    tmp = tempfile.mkdtemp(prefix="wb-selftest-")
    results = []

    def case(name, cond, evidence=""):
        results.append((name, bool(cond), evidence))

    jobs = {}
    for kind in ("green", "missing", "waiver", "no_visual"):
        jobs[kind] = scan_job(ctx, _fixture(tmp, kind))
    by = {k: {g["id"]: g for g in v["gates"]} for k, v in jobs.items()}

    g = jobs["green"]
    case("全绿夹具 overall=PASSED", g["overall"] == "PASSED", g["overall"])
    case("全绿夹具目视已签认且判官复核通过",
         g["visual_signoff"]["signed"]
         and g["visual_signoff"]["verdict"] == "VISUAL_OK"
         and bool(g["visual_signoff"]["findings"]),
         str(g["visual_signoff"]))
    case("目视未跑的夹具在签认摘要里如实显示「未签认」",
         not jobs["no_visual"]["visual_signoff"]["signed"],
         str(jobs["no_visual"]["visual_signoff"]))
    case("全绿夹具七盏全绿",
         all(x["state"] == GREEN for x in g["gates"]),
         "/".join(x["state"] for x in g["gates"]))
    case("全绿时无可疑签名", not g["suspicions"],
         ",".join(s["id"] for s in g["suspicions"]))

    m = jobs["missing"]
    case("缺证夹具 overall=FAILED", m["overall"] == "FAILED", m["overall"])
    case("缺证夹具 mesh 亮绿（它真的落了盘）", by["missing"]["mesh"]["state"] == GREEN,
         by["missing"]["mesh"]["state"])
    case("缺证夹具干涉灯不是绿",
         by["missing"]["interference"]["state"] in (MISSING, RED),
         by["missing"]["interference"]["state"])
    case("缺证夹具给出回滚建议",
         any(x["fix"] for x in m["gates"]),
         [x["fix"] for x in m["gates"] if x["fix"]][:1])

    w = jobs["waiver"]
    case("弃权不判死 overall=PASSED", w["overall"] == "PASSED", w["overall"])
    case("NO_CYL_TARGETS 判弃权而非红",
         by["waiver"]["mate"]["state"] == WAIVED, by["waiver"]["mate"]["state"])
    case("STRUCTURE_WAIVED 判弃权而非红",
         by["waiver"]["structure"]["state"] == WAIVED,
         by["waiver"]["structure"]["state"])
    case("DOF_NO_PARAM 判弃权而非红",
         by["waiver"]["dof"]["state"] == WAIVED, by["waiver"]["dof"]["state"])
    case("弃权夹具命中「几何无人验证」",
         any(s["id"] == "geometry_unverified" for s in w["suspicions"]),
         ",".join(s["id"] for s in w["suspicions"]))

    n = jobs["no_visual"]
    case("目视未跑不阻断（合同未要求）",
         by["no_visual"]["visual"]["state"] == NOT_REQUIRED,
         by["no_visual"]["visual"]["state"])
    case("目视未跑命中全绿签名",
         any(s["id"] == "all_green_without_visual" for s in n["suspicions"]),
         ",".join(s["id"] for s in n["suspicions"]))

    # 反向：把探针抽掉，干涉应当变 UNSOUND 而不是继续绿
    run = os.path.join(tmp, "green")
    os.remove(os.path.join(run, "review", "interference_probe.json"))
    dead = scan_job(ctx, run)
    dby = {x["id"]: x for x in dead["gates"]}
    case("探针缺失 → 干涉灯降为绿而不成立",
         dby["interference"]["state"] == UNSOUND, dby["interference"]["state"])
    case("探针缺失命中检测器空转签名",
         any(s["id"] == "detector_may_be_dead" for s in dead["suspicions"]),
         ",".join(s["id"] for s in dead["suspicions"]))

    # 契约漂移闸的两头都要有证据：正常表放行、伪造表必须红。
    # 只会放行的对账脚本和不会红的对账脚本一样是废的。
    import copy
    case("接口表原样：漂移检查应放行", not check_contract(ctx),
         check_contract(ctx)[:1])

    bad = copy.deepcopy(ctx)
    bad["artifacts"][0]["logio_const"] = "EVIDENCE_NOT_A_CONST"
    case("伪造 logio 常量 → 漂移检查报错", bool(check_contract(bad)),
         check_contract(bad)[:1])

    bad2 = copy.deepcopy(ctx)
    for g in bad2["gates"]:
        if g["id"] == "mate":
            g["requires"] = [{"path": "assembly.dof_probe", "mode": "truthy"}]
    case("requires.path 写错 → 漂移检查报错", bool(check_contract(bad2)),
         check_contract(bad2)[:1])

    bad3 = copy.deepcopy(ctx)
    bad3["contract"]["suspicions"] = bad3["contract"]["suspicions"][1:]
    case("可疑签名少登记一条 → 漂移检查报错", bool(check_contract(bad3)),
         check_contract(bad3)[:1])

    fails = [r for r in results if not r[1]]
    for name, ok, ev in results:
        print("  %s %s%s" % ("PASS" if ok else "FAIL", name,
                             ("  [%s]" % ev) if ev else ""))
    print("\n自检 %d/%d 通过（夹具目录 %s）" % (len(results) - len(fails),
                                              len(results), tmp))
    return not fails


# ---- main ------------------------------------------------------------------
def _ctx():
    contract = _read_yaml(CONTRACT_TABLE)
    ckpt = _read_yaml(CHECKPOINT_TABLE)
    return {
        "contract": contract,
        "artifacts": _fld(contract, "artifacts", []) or [],
        "gates": _fld(contract, "gates", []) or [],
        "checkpoints": ckpt,
    }


def main(argv):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    ap = argparse.ArgumentParser(description="SW2024 装配工作台 · 只读扫描器")
    ap.add_argument("runs", nargs="*", help="运行目录（默认 assets/sample_job）")
    ap.add_argument("--contract", help="合同路径（单运行目录时用，默认 <run>/cad_job.yaml）")
    ap.add_argument("--out", default=os.path.join(ROOT, "workbench"),
                    help="输出目录（默认 <技能>/workbench）")
    ap.add_argument("--check-contract", action="store_true", help="只做接口表漂移检查")
    ap.add_argument("--selftest", action="store_true", help="合成夹具自检")
    ap.add_argument("--emit-fixtures", metavar="DIR",
                    help="把四份合成运行目录写到 DIR（看板视觉回归夹具，不碰真实数据）")
    args = ap.parse_args(argv)

    try:
        ctx = _ctx()
    except Exception as exc:
        sys.stderr.write("ERROR 读不到接口表：%s\n" % exc)
        return EXIT_SCAN_FAILED

    problems = check_contract(ctx)

    if args.check_contract:
        if problems:
            for p in problems:
                sys.stderr.write("  - %s\n" % p)
            sys.stderr.write("CONTRACT_DRIFT %d 条\n" % len(problems))
            return EXIT_CONTRACT_DRIFT
        print("CONTRACT_OK 构件 %d · 门禁 %d · 回滚规则 %d"
              % (len(ctx["artifacts"]), len(ctx["gates"]),
                 len(_fld(ctx["checkpoints"], "rollback", []) or [])))
        return EXIT_OK

    if args.selftest:
        ok = run_selftest(ctx)
        return EXIT_OK if ok else EXIT_SELFTEST_FAILED

    if args.emit_fixtures:
        out_dir = os.path.abspath(args.emit_fixtures)
        for kind in ("green", "missing", "waiver", "no_visual"):
            print("  %-10s -> %s" % (kind, _fixture(out_dir, kind)))
        print("FIXTURES_WRITTEN 4 份合成运行目录（非真实装配体，仅供看板演示与视觉回归）")
        return EXIT_OK

    runs = args.runs or [os.path.join(ROOT, "assets", "sample_job")]
    jobs = []
    for run in runs:
        if not os.path.isdir(run):
            sys.stderr.write("跳过（不是目录）：%s\n" % run)
            continue
        jobs.append(scan_job(ctx, run, args.contract))
    if not jobs:
        sys.stderr.write("ERROR 没有可扫描的运行目录\n")
        return EXIT_SCAN_FAILED

    generated = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    os.makedirs(args.out, exist_ok=True)
    payload = {
        "generated_at": generated,
        "contract_version": _fld(_fld(ctx["contract"], "meta", {}) or {}, "version"),
        "contract_problems": problems,
        "jobs": jobs,
    }
    json_path = os.path.join(args.out, "workbench.json")
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
    html_path = os.path.join(args.out, "index.html")
    with open(html_path, "w", encoding="utf-8") as fh:
        fh.write(render_html(jobs, problems, generated))

    blocked = sum(1 for j in jobs for g in j["gates"] if g["state"] in BLOCKING)
    print("WORKBENCH_OK jobs=%d 灯=%d 不通过=%d 可疑=%d"
          % (len(jobs), sum(len(j["gates"]) for j in jobs), blocked,
             sum(len(j["suspicions"]) for j in jobs)))
    print("  html: %s" % html_path)
    print("  json: %s" % json_path)
    if problems:
        for p in problems:
            sys.stderr.write("  ! %s\n" % p)
        return EXIT_CONTRACT_DRIFT
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
