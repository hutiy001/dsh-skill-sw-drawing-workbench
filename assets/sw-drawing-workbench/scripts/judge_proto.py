#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""judge_proto.py — 统一判官协议：judge(总线) -> verdict.json

为什么需要这一层
================

技能里原本有七个「判官」（装配树 / 网格 / 干涉 / 配合构型 / 能动性 /
结构 / 目视），它们各自实现得很认真，但**互相之间没有共同接口**：

  * 有的写 `{"status": "PASSED"}`，有的写 `{"status": "MATE_GEOMETRY_OK"}`，
    有的写 `{"result": {"verdict": "DOF_OK"}}`；
  * 调用方式也不统一：有的 `--report`，有的自动落盘，有的要 `--out-dir`；
  * 每加一道闸，聚合逻辑就要跟着改一次。

结果是「判决」这件事只有人读得懂，机器读不懂。于是：

  - 换一台机器、换一个解释器，同一份证据能不能得出同一结论，无法回答；
  - 判官代码改了之后，结论有没有悄悄变，无法回答；
  - 证据被人改过一个字节，判决还成不成立，无法回答。

本模块把这三件事变成可回答的：**判官只读总线，输出统一 verdict**。

三层职责，不许混
----------------

  1. 契约层（contracts/subsystem_contract.yaml）
     声明每道闸读哪个构件、判绿用哪些状态字、以及**怎么调起它**
     （invoke.args）。以后再加一道闸时只改 YAML，不改本文件 —— 这是
     「增量升级影响面」那个优势能否成立的实际检验点。

  2. 归一化层（本模块 normalize）
     纯函数：给定证据文件字节 + 契约，输出 verdict。**不执行任何判官代码**，
     所以它可以在没有 SolidWorks、没有网络的机器上无限次重算。

  3. 执行层（本模块 --execute）
     按契约拼 argv 调起原判官脚本，跑完仍然回到归一化层。执行层不判定，
     判定只看落盘的证据 —— 判官说得再好听，证据里没有就不算。

可靠性立场（fail-closed）
------------------------

  * 证据损坏 / 解析不了  -> ERROR，**绝不**当成通过；
  * 证据不存在          -> MISSING，由调用方决定是补跑还是阻断；
  * status_path 指向不存在的字段 -> ERROR（这一条专门防
    「路径写错 → 门禁静默变成不需要」那个已登记缺陷）；
  * 契约少声明 invoke   -> 漂移（--check 报红），不允许「没声明就跳过」。

判决可复算的边界（不许吹）
--------------------------

  * 七道闸**全部**支持「归一化回放」：同一份证据字节 -> 同一个 verdict。
    这一点由 bus_fingerprint + evidence.sha256 保证，可被 --replay 验证。
  * 但只有三道闸能在离线重跑**判定逻辑**（干涉读日志、网格读 STL、
    装配树读日志）；其余四道要打开 SolidWorks。所以契约里的 rerun 字段是
    **声明性的**，本模块不对它做断言 —— 与 check_wiring 的 DECLARATIVE_ONLY
    同规矩：没能力验证的声明，就明确标成声明，不伪装成已验证。

用法
----

    python scripts/judge_proto.py <run_dir>              # 算 + 写 verdict
    python scripts/judge_proto.py <run_dir> --no-write   # 只算不写
    python scripts/judge_proto.py <run_dir> --replay     # 与存档 verdict 对账
    python scripts/judge_proto.py <run_dir> --execute interference
    python scripts/judge_proto.py --check                # 契约与实现一致性
    python scripts/judge_proto.py --selftest             # 正反例自检

退出码:
    0   OK
    104 总线不可读 / 证据损坏（fail-closed）
    105 待判证据缺失
    106 回放结论与存档 verdict 不一致
    107 契约与实现漂移
    108 自检失败
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import logio  # noqa: E402
CONTRACT_PATH = os.path.join(ROOT, "contracts", "subsystem_contract.yaml")
PROTO_VERSION = "judge-verdict/1.0"
VERDICT_DIR = "verdicts"

EXIT_OK = 0
EXIT_BUS_CORRUPT = 104
EXIT_VERDICT_MISSING = 105
EXIT_REPLAY_MISMATCH = 106
EXIT_PROTO_DRIFT = 107
EXIT_SELFTEST_FAILED = 108

# 归一化后的六种状态。注意 NOT_REQUIRED 不是「通过」，也不是「没跑」：
# 它表示合同根本没声明这道闸该生效（例如没声明能动性参数）。
PASS = "PASS"
WAIVED = "WAIVED"
NOT_REQUIRED = "NOT_REQUIRED"
FAIL = "FAIL"
MISSING = "MISSING"
ERROR = "ERROR"

BLOCKING = (FAIL, MISSING, ERROR)
LABEL = {PASS: "通过", WAIVED: "弃权", NOT_REQUIRED: "未声明",
         FAIL: "不通过", MISSING: "缺证据", ERROR: "证据坏"}


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def _sha256_file(path):
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _dotted(obj, path, default=None):
    if not path:
        return default
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return default
        cur = cur[part]
    return default if cur is None else cur


def load_contract(path=None):
    import yaml

    with open(path or CONTRACT_PATH, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _artifacts(contract):
    return {a["id"]: a for a in (contract.get("artifacts") or [])}


def _gates(contract):
    return contract.get("gates") or []


def _names(art):
    return [art["file"]] + list(art.get("aliases") or [])


def resolve(run_dir, art):
    """按 dirs × (file + aliases) 找构件，返回第一个存在的绝对路径。"""
    for d in (art.get("dirs") or ["."]):
        base = run_dir if d in (".", "") else os.path.join(run_dir, d)
        for name in _names(art):
            p = os.path.join(base, name)
            if os.path.isfile(p):
                return p
    return None


def _read_contract_doc(run_dir):
    p = os.path.join(run_dir, "cad_job.yaml")
    if not os.path.isfile(p):
        return None
    try:
        import yaml

        with open(p, "r", encoding="utf-8") as fh:
            return yaml.safe_load(fh) or {}
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 归一化层：纯函数，不执行判官代码
# ---------------------------------------------------------------------------
def _require_state(requires, contract_doc):
    """any-of。requires 为空 = 恒常必需。返回 (satisfied, detail)。"""
    if not requires:
        return True, "恒常必需"
    if contract_doc is None:
        return False, "合同不可读，无法判定是否必需"
    seen = []
    for req in requires:
        path = req.get("path")
        mode = req.get("mode", "truthy")
        val = _dotted(contract_doc, path)
        seen.append("%s=%r" % (path, val))
        if mode == "truthy" and bool(val):
            return True, "; ".join(seen)
        if mode == "nonempty" and val:
            try:
                if len(val) > 0:
                    return True, "; ".join(seen)
            except TypeError:
                pass
        if mode == "equals" and val == req.get("value"):
            return True, "; ".join(seen)
    return False, "; ".join(seen)


def normalize(gate, arts, run_dir, contract_doc=None):
    """把一份证据归一成 verdict。任何异常都不许变成 PASS。"""
    gid = gate.get("id", "?")
    v = {
        "protocol": PROTO_VERSION,
        "judge": gid,
        "name": gate.get("name", gid),
        "bus": os.path.abspath(run_dir),
        "status": ERROR,
        "raw_status": None,
        "reason": "",
        "source": None,
        "checks": [],
        "suspicions": [],
    }

    def chk(cid, ok, detail=""):
        v["checks"].append({"id": cid, "ok": bool(ok), "detail": detail})

    art_id = gate.get("artifact")
    art = arts.get(art_id)
    if art is None:
        chk("artifact_declared", False, "门禁指向未声明的构件 %r" % art_id)
        v["reason"] = "契约漂移：构件 %r 未在 artifacts 里声明" % art_id
        return v
    chk("artifact_declared", True, art_id)

    satisfied, req_detail = _require_state(gate.get("requires") or [], contract_doc)
    chk("required_by_contract", satisfied, req_detail)
    if not satisfied:
        v["status"] = NOT_REQUIRED
        v["reason"] = "合同未声明此门禁生效（%s）" % req_detail
        return v

    path = resolve(run_dir, art)
    if path is None:
        chk("evidence_present", False,
            "在 %s 下找不到 %s" % ("/".join(art.get("dirs") or ["."]),
                                   " 或 ".join(_names(art))))
        v["status"] = MISSING
        v["reason"] = "证据未落盘（生产者 %s 未跑或不落规范位置）" % art.get("producer", "?")
        return v

    rel = os.path.relpath(path, run_dir).replace("\\", "/")
    v["source"] = {
        "artifact": art_id,
        "file": rel,
        "sha256": _sha256_file(path),
        "size": os.path.getsize(path),
    }
    chk("evidence_present", True, rel)

    # kind=file 的构件（STL/PNG/装配体）没有 status，只有存在性可判。
    status_path = art.get("status_path")
    if not status_path:
        chk("status_declared", False, "构件 %r 不是判定报告（status_path 为空）" % art_id)
        v["reason"] = "该构件只提供存在性证据，判定权在别处"
        v["status"] = ERROR
        return v

    data, err = _load(path, art.get("kind"))
    if err:
        chk("evidence_readable", False, err)
        v["status"] = ERROR
        v["reason"] = "证据不可读：%s" % err
        return v
    chk("evidence_readable", True, "")

    # B-SW7 根治：判官在「缺证据 / 缺依赖」分支主动落盘了诚实状态。这里读取并
    # 据此判定——不再把「文件在、内容却是上一轮旧结论」误当成通过。证据文件里的
    # judged_at + sha256 共同证明这份结论确实来自本次运行，而非陈年旧文件。
    if data.get("evidence_missing"):
        v["checks"].append({"id": "judge_inputs_present", "ok": False,
                           "detail": "判官写盘声明：其所读的输入证据缺失"})
        v["status"] = MISSING
        v["reason"] = ("判官报告输入证据缺失（%s）：%s"
                       % (data.get("error_code") or "?",
                          data.get("error_detail") or ""))
        return v
    if data.get("tooling_missing"):
        v["checks"].append({"id": "judge_tooling_ok", "ok": False,
                           "detail": "判官因依赖 / SolidWorks 缺失无法运行"})
        v["status"] = ERROR
        v["reason"] = ("判官因工具 / 依赖缺失无法判定（%s）：%s"
                       % (data.get("error_code") or "?",
                          data.get("error_detail") or ""))
        return v

    raw = _dotted(data, status_path)
    if raw is None:
        chk("status_declared", False,
            "status_path=%s 在证据里不存在" % status_path)
        v["status"] = ERROR
        v["reason"] = ("证据里没有 %s 字段 —— 路径写错会让门禁静默变成「不需要」，"
                       "必须判 ERROR 而不是放行" % status_path)
        return v
    chk("status_declared", True, "%s=%r" % (status_path, raw))
    v["raw_status"] = raw

    pass_set = gate.get("pass") or []
    waive_set = gate.get("waiver") or []
    if raw in pass_set:
        v["status"] = PASS
        v["reason"] = "状态字 %r 在判绿集合内" % raw
    elif raw in waive_set:
        v["status"] = WAIVED
        v["reason"] = "合法弃权 %r" % raw
    else:
        v["status"] = FAIL
        v["reason"] = "状态字 %r 既不在判绿集合 %s 也不在弃权集合 %s" % (
            raw, pass_set or "[]", waive_set or "[]")
    chk("status_classified", v["status"] in (PASS, WAIVED), raw)

    # 可复算性：判官自采自判时，证据里必须留下原始读数，否则这个绿只能
    # 由作者本人相信 —— 那正是 6204 四绿全过的形状。
    rf = gate.get("evidence_replay") or []
    if rf:
        present = [f for f in rf if _dotted(data, f) is not None]
        chk("evidence_replayable", bool(present),
            "%d/%d 个复算字段在位（%s）" % (len(present), len(rf), ", ".join(rf)))
        if not present:
            v["suspicions"].append(
                "判决无法由证据复算：%s 都不在证据里，绿只能由作者相信" % ", ".join(rf))
    return v


def _load(path, kind):
    if kind == "yaml":
        try:
            import yaml

            with open(path, "r", encoding="utf-8") as fh:
                return yaml.safe_load(fh), None
        except Exception as exc:
            return None, "%s: %s" % (type(exc).__name__, exc)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh), None
    except Exception as exc:
        return None, "%s: %s" % (type(exc).__name__, exc)


def bus_fingerprint(run_dir, contract):
    """总线指纹：所有构件内容的哈希合并。

    判决可复算的前提就是这个指纹 —— 指纹没变，结论必须能复现；
    指纹变了而结论没变，才需要人去解释为什么。
    """
    h = hashlib.sha256()
    h.update(PROTO_VERSION.encode("utf-8"))
    h.update(str(contract.get("meta", {}).get("version", "?")).encode("utf-8"))
    for aid in sorted(_artifacts(contract)):
        art = _artifacts(contract)[aid]
        p = resolve(run_dir, art)
        h.update(("%s\x00%s\n" % (aid, _sha256_file(p) if p else "-")).encode("utf-8"))
    return h.hexdigest()


def judge_bus(run_dir, contract=None):
    contract = contract or load_contract()
    arts = _artifacts(contract)
    doc = _read_contract_doc(run_dir)
    verdicts = [normalize(g, arts, run_dir, doc) for g in _gates(contract)]
    return {
        "protocol": PROTO_VERSION,
        "bus": os.path.abspath(run_dir),
        "bus_fingerprint": bus_fingerprint(run_dir, contract),
        "verdicts": verdicts,
    }


# ---------------------------------------------------------------------------
# 执行层：按契约拼 argv 调起原判官
# ---------------------------------------------------------------------------
TOKEN_HELP = {
    "@assembly": "总线里的装配体",
    "@contract": "<run>/cad_job.yaml",
    "@run": "<run> 运行目录本体（判官要同时读多份证据时用）",
    "@stl": "总线里的 STL",
    "@log": "总线里的构建日志",
    "@report": "该闸的证据落盘位置",
    "@outdir": "<run>/logs",
}


def _token_value(tok, gate, arts, run_dir):
    art = arts.get(gate.get("artifact"))
    if tok == "@run":
        # 少数判官（目视复核）只吃运行目录：它要同时读签认、图片和合同，
        # 逐个传构件路径会把「在哪找证据」的知识散到契约里。
        return run_dir
    if tok == "@assembly":
        p = resolve(run_dir, arts["assembly_sldasm"])
        return p
    if tok == "@contract":
        return os.path.join(run_dir, "cad_job.yaml")
    if tok == "@stl":
        return resolve(run_dir, arts["assembly_stl"])
    if tok == "@log":
        return resolve(run_dir, arts["build_log"])
    if tok == "@outdir":
        return os.path.join(run_dir, "logs")
    if tok == "@report":
        base = run_dir
        dirs = (art.get("dirs") or ["."]) if art else ["review"]
        d = dirs[0]
        if d not in (".", ""):
            base = os.path.join(run_dir, d)
        return os.path.join(base, art["file"]) if art else None
    return tok


def execute(gate, arts, run_dir, timeout=900):
    """调起判官脚本。返回 dict(ran, exit, cmd, stdout_tail, evidence_updated)。"""
    inv = gate.get("invoke") or {}
    script = inv.get("script")
    args = inv.get("args") or []
    if not script:
        who = inv.get("self_declared_by")
        return {"ran": False, "exit": None, "cmd": None,
                "error": ("该闸没有独立判官，拒绝执行"
                          + ("（状态由生产者 %s 自报）" % who if who else ""))}
    path = os.path.join(ROOT, "scripts", script)
    if not os.path.isfile(path):
        return {"ran": False, "exit": None, "cmd": script,
                "error": "invoke.script 指向的脚本不存在：%s" % script}
    argv = [sys.executable, os.path.join("scripts", script)]
    skipped = []
    i = 0
    while i < len(args):
        a = str(args[i])
        # `--flag @token` 成对处理：构件不存在时整对丢弃，而不是把 None 塞进命令行。
        if a.startswith("--") and i + 1 < len(args) and str(args[i + 1]).startswith("@"):
            val = _token_value(args[i + 1], gate, arts, run_dir)
            if val is None:
                skipped.append("%s %s" % (a, args[i + 1]))
            else:
                argv.extend([a, str(val)])
            i += 2
            continue
        if a.startswith("@"):
            val = _token_value(a, gate, arts, run_dir)
            if val is None:
                return {"ran": False, "exit": None, "cmd": " ".join(argv),
                        "error": "无法解析必需参数 %s（构件不存在）" % a}
            argv.append(str(val))
        else:
            argv.append(a)
        i += 1
    art = arts.get(gate.get("artifact"))
    before = _sha256_file(resolve(run_dir, art)) if art and resolve(run_dir, art) else None
    try:
        proc = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True,
                              timeout=timeout)
        tail = (proc.stdout or "")[-1500:]
        after_path = resolve(run_dir, art) if art else None
        after = _sha256_file(after_path) if after_path else None
        return {"ran": True, "exit": proc.returncode,
                "cmd": " ".join(argv[1:]), "skipped_args": skipped,
                "evidence_updated": (after is not None and after != before),
                "stdout_tail": tail,
                "stderr_tail": (proc.stderr or "")[-800:]}
    except subprocess.TimeoutExpired:
        return {"ran": False, "exit": None, "cmd": " ".join(argv),
                "error": "判官超时 %ss" % timeout}


def execute_and_judge(gate, arts, run_dir, contract_doc=None, timeout=900):
    """跑一次判官并归一化，同时处理「旧证据冒充新结论」这个坑。

    已登记的缺陷原型：validate_interference.py 在日志里找不到干涉行时，
    以 EXIT_MISSING 退出并**什么都不写**。此时 review/interference.json 里
    还躺着上一轮的 PASSED —— 谁去读它，谁就拿到了上一轮的历史结论，
    而且看起来完全合法（有文件、有状态字、sha256 对得上）。
    """
    act = execute(gate, arts, run_dir, timeout)
    v = normalize(gate, arts, run_dir, contract_doc)
    if not act.get("ran"):
        v["status"] = ERROR
        v["reason"] = "判官未执行：%s" % act.get("error")
        v["checks"].append({"id": "evidence_fresh", "ok": False,
                            "detail": "判官未执行"})
        return act, v
    fresh = bool(act.get("evidence_updated"))
    if (not fresh) and act.get("exit") not in (0, None):
        old = (v.get("source") or {}).get("file")
        v["status"] = MISSING
        v["reason"] = ("判官 exit=%s 且未改写证据%s：盘上内容若存在也是上一轮的旧结论，"
                       "不得当作当前判定" % (act.get("exit"),
                                            "（旧文件 %s）" % old if old else ""))
    v["checks"].append({"id": "evidence_fresh", "ok": fresh or act.get("exit") == 0,
                        "detail": "本次运行已改写证据" if fresh else "证据未被本次运行改写"})
    return act, v


# ---------------------------------------------------------------------------
# 契约↔实现一致性（这道闸自己必须能红）
# ---------------------------------------------------------------------------
def check_contract(contract=None):
    """返回 (problems, registered)。

    registered 是「已登记的自证闸」：没有独立判官、但把理由写清楚并登记在案的。
    它们不算漂移（理由可查），但必须被打印出来 —— 否则「登记」就成了消失。
    """
    contract = contract or load_contract()
    problems = []
    self_judged = []
    independent_reviews = []
    arts = _artifacts(contract)
    subs = {s.get("id") for s in (contract.get("subsystems") or [])}
    gates = _gates(contract)

    if not gates:
        problems.append("契约里没有任何门禁定义")
    for g in gates:
        gid = g.get("id", "?")
        aid = g.get("artifact")
        if aid not in arts:
            problems.append("门禁 %s 指向未声明的构件 %r" % (gid, aid))
        if not g.get("pass"):
            problems.append("门禁 %s 没有判绿集合（永远不可能通过）" % gid)
        if g.get("requires"):
            # 只有声明了 requires 的闸才需要校验路径存在性；
            # 注意：这里**不能** continue —— 否则 requires 为空的门禁会连带跳过
            # 下面的 invoke / 自证检查（本闸自己踩过这个坑）。
            try:
                from validate_contract import SCHEMA
                for req in g["requires"]:
                    if not _schema_has(SCHEMA, req.get("path")):
                        problems.append("门禁 %s 的 requires.path=%s 不在合同 SCHEMA 里"
                                        "（会导致门禁静默变成「不需要」）" % (gid, req.get("path")))
            except Exception as exc:
                problems.append("无法 import validate_contract.SCHEMA：%s" % exc)
        inv = g.get("invoke") or {}
        script = inv.get("script")
        producer = (arts.get(aid) or {}).get("producer")
        if not script:
            who = inv.get("self_declared_by")
            if not who:
                problems.append("门禁 %s 未声明 invoke.script，也没登记 self_declared_by"
                                "（缺声明不等于不需要判官）" % gid)
            elif not (inv.get("note") or "").strip():
                problems.append("门禁 %s 由生产者 %s 自报，但没有写明理由"
                                "（没有理由的例外会腐化成逃生舱）" % (gid, who))
            elif who == producer:
                self_judged.append("%s（%s 自报状态）" % (gid, who))
        elif not os.path.isfile(os.path.join(ROOT, "scripts", script)):
            problems.append("门禁 %s 的 invoke.script=%s 不存在" % (gid, script))
        elif script == producer:
            # 判官的脚本写了本闸的结论文件。**这一条本身不等于自证**：
            # 所有判官都往自己的 verdict 文件里写字。真正要看的是——
            # 它判的**原始证据**是谁产的？
            #
            # 六道几何闸：判官自己进 SW 量，量和判在同一份文件里 → 自采自判。
            # 目视闸：人签的 visual_review + 渲染器产的 preview.png → 独立复核。
            #
            # 差异只能由契约声明（evidence_inputs），而「声明了就放行」会变成
            # 逃生舱 —— 所以这三个条件必须同时成立，缺一条就按自证处理：
            #   ① self_measured 显式为 false（承认自己不采证据）
            #   ② evidence_inputs 非空，且全部是已声明构件
            #   ③ 这些构件的 producer 没有一个就是本脚本
            inputs = g.get("evidence_inputs") or []
            declared = [a for a in inputs if a in arts]
            foreign = [a for a in declared
                       if (arts[a].get("producer") or "") != script]
            independent = (inv.get("self_measured") is False and bool(inputs)
                           and len(declared) == len(inputs)
                           and len(foreign) == len(inputs))
            if independent:
                independent_reviews.append("%s（%s 复核 %s）"
                                           % (gid, script, "、".join(inputs)))
            else:
                if inputs and len(declared) != len(inputs):
                    problems.append("门禁 %s 的 evidence_inputs 里有未声明的构件：%s"
                                    % (gid, "、".join(a for a in inputs
                                                     if a not in arts)))
                if inputs and len(foreign) != len(inputs):
                    problems.append("门禁 %s 声称独立复核，但 evidence_inputs 里的 %s "
                                    "就是判官自己产的（读完自己的证据再判自己）"
                                    % (gid, "、".join(a for a in declared
                                                     if a not in foreign)))
                # 判官自己取证自己判：架构上不可避免（要打开 SW 就要自己量），
                # 但必须满足两个条件才算合法：
                #   1. 显式声明 self_measured —— 承认这是自采，不假装独立；
                #   2. 声明 evidence_replay —— 指出证据里哪些原始读数能让别人复算判决。
                # 只满足其一仍然是自证自洽：6204 四绿全过的根源就是「量了、也判了、
                # 但判决无法由证据复算，只能由作者自己相信」。
                if not inv.get("self_measured"):
                    problems.append("门禁 %s 的判官 %s 就是生产者，却未声明 self_measured"
                                    "（自采自判必须显式承认）" % (gid, script))
                elif not g.get("evidence_replay"):
                    problems.append("门禁 %s 声明了 self_measured，但没给 evidence_replay"
                                    "（判决无法由证据复算）" % gid)
                elif not (inv.get("note") or "").strip():
                    problems.append("门禁 %s 声明了自采自判，但没写理由" % gid)
                else:
                    self_judged.append("%s（%s 自采自判，可复算字段 %s）"
                                       % (gid, script, g.get("evidence_replay")))
        for tok in inv.get("args") or []:
            if str(tok).startswith("@") and tok not in TOKEN_HELP:
                problems.append("门禁 %s 使用了未定义的参数记号 %s" % (gid, tok))
        rr = g.get("rerun")
        if rr not in ("offline", "sw"):
            problems.append("门禁 %s 的 rerun 必须是 offline/sw，实为 %r" % (gid, rr))

    for aid, art in arts.items():
        owner = art.get("owner")
        if owner not in subs:
            problems.append("构件 %s 的 owner=%r 不在 subsystems 里" % (aid, owner))
        if not art.get("producer"):
            problems.append("构件 %s 没有声明 producer" % aid)
    return problems, self_judged, independent_reviews


def _schema_has(schema, dotted_path):
    if not dotted_path:
        return False
    cur = schema
    for part in dotted_path.split("."):
        if not isinstance(cur, dict):
            return False
        t = cur.get("t")
        if t == "dict":
            kids = cur.get("children") or {}
            if part not in kids:
                return False
            cur = kids[part]
        elif t == "list":
            cur = cur.get("item")
            if not isinstance(cur, dict):
                return False
            kids = cur.get("children") or {}
            if part not in kids:
                return False
            cur = kids[part]
        else:
            return False
    return True


# ---------------------------------------------------------------------------
# 落盘与回放
# ---------------------------------------------------------------------------
def write_verdicts(bundle, run_dir):
    out = os.path.join(run_dir, "review", VERDICT_DIR)
    os.makedirs(out, exist_ok=True)
    for v in bundle["verdicts"]:
        with open(os.path.join(out, v["judge"] + ".json"), "w", encoding="utf-8") as fh:
            json.dump(v, fh, ensure_ascii=False, indent=2)
    idx = {
        "protocol": PROTO_VERSION,
        "bus": bundle["bus"],
        "bus_fingerprint": bundle["bus_fingerprint"],
        "verdicts": [{"judge": v["judge"], "status": v["status"],
                      "evidence_sha256": (v["source"] or {}).get("sha256")}
                     for v in bundle["verdicts"]],
    }
    with open(os.path.join(out, "_index.json"), "w", encoding="utf-8") as fh:
        json.dump(idx, fh, ensure_ascii=False, indent=2)
    return out


def replay(run_dir, contract=None):
    """重算并与存档 verdict 对账。

    changed —— 同一份证据，两次归一化结论不同：说明归一化不是纯函数，
               或者契约的判绿集合被改过。两种都必须查。
    stale   —— 证据字节变了但没人重判：存档 verdict 已经不描述当前总线。
    """
    contract = contract or load_contract()
    bundle = judge_bus(run_dir, contract)
    out = os.path.join(run_dir, "review", VERDICT_DIR)
    rows, changed, stale, absent = [], [], [], []
    for v in bundle["verdicts"]:
        p = os.path.join(out, v["judge"] + ".json")
        if not os.path.isfile(p):
            absent.append(v["judge"])
            rows.append((v["judge"], v["status"], "-", "无存档"))
            continue
        try:
            with open(p, "r", encoding="utf-8") as fh:
                old = json.load(fh)
        except Exception as exc:
            changed.append((v["judge"], "存档不可读: %s" % exc))
            rows.append((v["judge"], v["status"], "?", "存档损坏"))
            continue
        old_status = old.get("status")
        old_sha = (old.get("source") or {}).get("sha256")
        new_sha = (v["source"] or {}).get("sha256")
        note = "一致"
        if old_status != v["status"]:
            changed.append((v["judge"], "%s -> %s" % (old_status, v["status"])))
            note = "结论变了"
        elif old_sha != new_sha:
            stale.append(v["judge"])
            note = "证据已变，未重判"
        rows.append((v["judge"], v["status"], old_status, note))
    return {"rows": rows, "changed": changed, "stale": stale, "absent": absent,
            "bundle": bundle}


# ---------------------------------------------------------------------------
# 自检：正例 + 必须能红
# ---------------------------------------------------------------------------
def run_selftest():
    res = []

    def case(label, cond, extra=""):
        res.append((label, bool(cond), extra))

    contract = load_contract()
    arts = _artifacts(contract)
    src = os.path.join(ROOT, "assets", "workbench_fixtures", "green")
    if not os.path.isdir(src):
        print("  缺夹具 %s（先跑 workbench_scan.py --emit-fixtures）" % src)
        return False

    tmp = tempfile.mkdtemp(prefix="judge-proto-")

    def fresh(tag):
        d = os.path.join(tmp, tag)
        shutil.copytree(src, d)
        return d

    # ---- 正例：全绿夹具应七闸全通过 ----
    d = fresh("green")
    b = judge_bus(d, contract)
    st = {v["judge"]: v["status"] for v in b["verdicts"]}
    case("正向：绿夹具七闸全部 PASS", all(s == PASS for s in st.values()), str(st))
    case("正向：verdict 数量与契约门禁数一致",
         len(b["verdicts"]) == len(_gates(contract)),
         "%d vs %d" % (len(b["verdicts"]), len(_gates(contract))))
    case("正向：总线指纹稳定（同内容两次一致）",
         judge_bus(d, contract)["bus_fingerprint"] == b["bus_fingerprint"], "")

    # ---- 负向 1：状态字被改成不通过，必须判 FAIL ----
    d = fresh("tamper_status")
    p = os.path.join(d, "review", "interference.json")
    with open(p, "w", encoding="utf-8") as fh:
        json.dump({"status": "FAILED"}, fh)
    st = {v["judge"]: v["status"] for v in judge_bus(d, contract)["verdicts"]}
    case("负向：干涉状态字改 FAILED → FAIL", st["interference"] == FAIL, st["interference"])

    # ---- 负向 1b：只剩状态字、没有原始测量 → 绿成立但「不可复算」必须被标出来 ----
    d = fresh("no_measure")
    with open(os.path.join(d, "review", "interference.json"), "w",
              encoding="utf-8") as fh:
        json.dump({"status": "PASSED"}, fh)
    v = {x["judge"]: x for x in judge_bus(d, contract)["verdicts"]}["interference"]
    case("负向：证据只有状态字 → 判绿但标「判决无法由证据复算」",
         v["status"] == PASS and any("复算" in s for s in v["suspicions"]),
         "status=%s susp=%s" % (v["status"], v["suspicions"]))

    # ---- 负向 2：证据被删，必须 MISSING 而不是通过 ----
    d = fresh("gone")
    os.remove(os.path.join(d, "review", "mesh_assertions.json"))
    st = {v["judge"]: v for v in judge_bus(d, contract)["verdicts"]}
    case("负向：删掉网格证据 → MISSING（不得当成通过）",
         st["mesh"]["status"] == MISSING, st["mesh"]["status"])

    # ---- 负向 3：证据损坏，必须 ERROR ----
    d = fresh("corrupt")
    with open(os.path.join(d, "review", "structure.json"), "w", encoding="utf-8") as fh:
        fh.write('{"status": "STRUCTURE_OK"')
    st = {v["judge"]: v for v in judge_bus(d, contract)["verdicts"]}
    case("负向：证据 JSON 截断 → ERROR（不得当成通过）",
         st["structure"]["status"] == ERROR, st["structure"]["status"])

    # ---- 负向 4：status_path 指向不存在的字段，必须 ERROR ----
    bad = json.loads(json.dumps(contract))
    for g in bad["gates"]:
        if g["id"] == "dof":
            g["artifact"] = "dof_probe"
    for a in bad["artifacts"]:
        if a["id"] == "dof_probe":
            a["status_path"] = "result.verdict_typo"
    st = {v["judge"]: v for v in judge_bus(d, bad)["verdicts"]}
    case("负向：status_path 写错 → ERROR（防门禁静默变不需要）",
         st["dof"]["status"] == ERROR, st["dof"]["status"])

    # ---- 负向 5：合同没声明该闸生效，必须 NOT_REQUIRED 而不是 MISSING ----
    d = fresh("notreq")
    cp = os.path.join(d, "cad_job.yaml")
    txt = open(cp, encoding="utf-8").read()
    txt = txt.replace("  dof_probe:\n    angle_deg: 10\n    driver: a\n", "")
    with open(cp, "w", encoding="utf-8") as fh:
        fh.write(txt)
    st = {v["judge"]: v for v in judge_bus(d, contract)["verdicts"]}
    case("负向：删掉 acceptance.dof_probe → NOT_REQUIRED",
         st["dof"]["status"] == NOT_REQUIRED, st["dof"]["status"])

    # ---- 负向 6：契约漂移必须被 --check 抓到 ----
    bad2 = json.loads(json.dumps(contract))
    for g in bad2["gates"]:
        if g["id"] == "identity":
            g["artifact"] = "not_declared_at_all"
    case("负向：门禁指向未声明构件 → 漂移检查报错",
         any("未声明的构件" in p for p in check_contract(bad2)[0]), "")
    bad3 = json.loads(json.dumps(contract))
    for g in bad3["gates"]:
        if g["id"] == "mesh":
            g["invoke"] = {}
    case("负向：缺 invoke 声明 → 漂移检查报错",
         any("self_declared_by" in p for p in check_contract(bad3)[0]), "")
    bad4 = json.loads(json.dumps(contract))
    for g in bad4["gates"]:
        if g["id"] == "mesh":
            g["invoke"] = {"script": "validate_mesh.py", "args": ["@stl", "@contract"]}
    case("负向：自采自判却不声明 → 漂移检查报错",
         any("self_measured" in p for p in check_contract(bad4)[0]), "")
    bad5 = json.loads(json.dumps(contract))
    for g in bad5["gates"]:
        if g["id"] == "mesh":
            g["invoke"] = {"script": "validate_mesh.py", "args": ["@stl", "@contract"],
                           "self_measured": True, "note": "自采自判"}
            g.pop("evidence_replay", None)
    case("负向：自采自判但无复算字段 → 漂移检查报错",
         any("evidence_replay" in p for p in check_contract(bad5)[0]), "")
    _p, _reg, _ind = check_contract(contract)
    case("正向：真契约无漂移（自证闸已登记理由）", not _p, "; ".join(_p)[:160])
    case("正向：自证闸被识别出来而不是消失", bool(_reg), str(_reg))
    case("正向：独立复核闸被单列（不与自证闸混为一谈）", bool(_ind), str(_ind))
    bad6 = json.loads(json.dumps(contract))
    for g in bad6["gates"]:
        if g["id"] == "visual":
            g["evidence_inputs"] = ["visual_verdict"]
    case("负向：声称独立复核却读自己产的证据 → 漂移检查报错",
         any("自己产的" in p for p in check_contract(bad6)[0]), "")
    bad7 = json.loads(json.dumps(contract))
    for g in bad7["gates"]:
        if g["id"] == "visual":
            g["invoke"]["self_measured"] = True
    case("负向：独立复核闸把 self_measured 改成 true → 退回自证检查并报错",
         any("evidence_replay" in p for p in check_contract(bad7)[0]), "")

    # ---- 负向 7：证据变了但没重判，回放必须报 stale ----
    d = fresh("replay")
    write_verdicts(judge_bus(d, contract), d)
    case("正向：刚落盘后回放无差异",
         not replay(d, contract)["changed"] and not replay(d, contract)["stale"], "")
    with open(os.path.join(d, "review", "mate_geometry.json"), "w", encoding="utf-8") as fh:
        json.dump({"status": "MATE_GEOMETRY_OK", "note": "改了一个字节"}, fh)
    r = replay(d, contract)
    case("负向：证据被改后回放报 stale（结论没变但指纹变了）",
         "mate" in r["stale"], str(r["stale"]))
    with open(os.path.join(d, "review", "mate_geometry.json"), "w", encoding="utf-8") as fh:
        json.dump({"status": "MATE_GEOMETRY_MISMATCH"}, fh)
    r = replay(d, contract)
    case("负向：证据被改成不通过后回放报 changed",
         any(x[0] == "mate" for x in r["changed"]), str(r["changed"]))

    # ---- 执行层：真跑一道判官，验证「能绿也能红」 ----
    d = fresh("exec")
    log = os.path.join(d, "logs", "vba_exec.log")
    with open(log, "w", encoding="utf-8") as fh:
        fh.write("# ---- native interference test ----\n")
        fh.write("INTERFERENCE_COUNT=0\n")
        fh.write("INTERFERENCE_MAX_VOLUME_MM3=0.000000\n")
    gate = [g for g in _gates(contract) if g["id"] == "interference"][0]
    run, v = execute_and_judge(gate, arts, d, _read_contract_doc(d))
    case("执行层：调起干涉判官（count=0）→ PASS",
         run.get("ran") and v["status"] == PASS,
         "exit=%s %s" % (run.get("exit"), v["status"]))

    with open(log, "w", encoding="utf-8") as fh:
        fh.write("INTERFERENCE_COUNT=2\n")
        fh.write("INTERFERENCE_MAX_VOLUME_MM3=12.500000\n")
    run, v = execute_and_judge(gate, arts, d, _read_contract_doc(d))
    case("执行层：调起干涉判官（count=2）→ FAIL（判官真的会红）",
         v["status"] == FAIL, "exit=%s %s" % (run.get("exit"), v["status"]))

    # 判官以「缺证据」退出时不写文件，盘上还留着上一轮的旧结论 —— 这正是
    # B-SW7 登记的根因。根治后判官会**主动落盘** evidence_missing 标记，
    # 把上一轮的 PASSED / FAILED 覆盖重写掉，旧结论无法冒充新判定。
    with open(os.path.join(d, "review", "interference.json"), "w", encoding="utf-8") as fh:
        json.dump({"status": "PASSED", "measured": {"count": 0,
                  "max_volume_mm3": 0.0}}, fh)  # 模拟被污染的「上一轮 PASSED」
    with open(log, "w", encoding="utf-8") as fh:
        fh.write("NO_INTERFERENCE_LINES\n")
    run, v = execute_and_judge(gate, arts, d, _read_contract_doc(d))
    ipath = os.path.join(d, "review", "interference.json")
    idata = json.loads(open(ipath, encoding="utf-8").read())
    case("B-SW7 根治：判官缺证据分支主动落盘 evidence_missing 标记",
         bool(idata.get("evidence_missing")), "写入=%s" % idata.get("evidence_missing"))
    case("B-SW7 根治：旧 PASSED 被覆盖重写 → 判 MISSING（不再沿用旧结论）",
         v["status"] == MISSING, "exit=%s %s" % (run.get("exit"), v["status"]))
    case("B-SW7 根治：落盘状态带 judged_at（证明来自本次运行）",
         bool(idata.get("judged_at")), "judged_at=%s" % idata.get("judged_at"))
    case("负向：旧证据仍在但未被本次运行改写 → 判 MISSING 而非沿用旧结论",
         v["status"] == MISSING and (v.get("source") or {}).get("file"),
         "status=%s source=%s" % (v["status"], (v.get("source") or {}).get("file")))

    # 复位成绿
    with open(log, "w", encoding="utf-8") as fh:
        fh.write("INTERFERENCE_COUNT=0\n")
        fh.write("INTERFERENCE_MAX_VOLUME_MM3=0.000000\n")
    execute_and_judge(gate, arts, d, _read_contract_doc(d))

    # ---- 目视闸（v1.7.0）：从「生产者自报」改成「独立复核人工签认」 ----
    # 判官能跑通，不等于有人看过 —— 这一组用例存在的理由就是区分这两件事。
    # 少了其中任何一条，「目视闸已修好」都只是一个说法。
    vgate = [g for g in _gates(contract) if g["id"] == "visual"][0]
    pimg = os.path.join(d, "review", logio.PREVIEW_PNG)
    os.makedirs(os.path.dirname(pimg), exist_ok=True)
    with open(pimg, "wb") as fh:
        fh.write(b"\x89PNG\r\n\x1a\nAAA")
    act, v = execute_and_judge(vgate, arts, d, _read_contract_doc(d))
    case("负向：目视判官能跑，但没有签认 → 不得判 PASS（有图≠有人看）",
         bool(act.get("ran")) and v["status"] != PASS,
         "exit=%s %s" % (act.get("exit"), v["status"]))

    h = hashlib.sha256(open(pimg, "rb").read()).hexdigest()
    with open(os.path.join(d, "review", logio.EVIDENCE_VISUAL_REVIEW),
              "w", encoding="utf-8") as fh:
        json.dump({"status": "SIGNED", "verdict": "pass",
                   "reviewer": "human:selftest", "method": "human_eye",
                   "signed_at": "2026-10-26T21:00:00+08:00",
                   "image_sha256": h,
                   "findings": ["两件就位且无悬空", "轮廓可辨"]}, fh,
                  ensure_ascii=False)
    act, v = execute_and_judge(vgate, arts, d, _read_contract_doc(d))
    case("正向：签认与图一致 → 目视闸 PASS", v["status"] == PASS,
         "%s %s" % (v["status"], v.get("raw_status")))

    with open(pimg, "wb") as fh:
        fh.write(b"\x89PNG\r\n\x1a\nBBB")
    act, v = execute_and_judge(vgate, arts, d, _read_contract_doc(d))
    case("负向：签认后图被重渲染 → 目视闸 FAIL（签认失效）",
         v["status"] == FAIL, "%s %s" % (v["status"], v.get("raw_status")))

    # ---- 负向 8：六种状态里只有三种可放行，其余必须阻断 ----
    case("口径：ERROR/MISSING/FAIL 均属阻断态",
         set(BLOCKING) == {FAIL, MISSING, ERROR}, str(BLOCKING))

    # ---- B-SW7 根治（协议侧）：normalize 必须识别判官落盘的 missing 标记 ----
    d2 = fresh("bsw7")
    with open(os.path.join(d2, "review", "interference.json"), "w", encoding="utf-8") as fh:
        json.dump({"status": "FAILED", "evidence_missing": True,
                   "error_code": "INTERFERENCE_RESULT_MISSING",
                   "error_detail": "日志无 INTERFERENCE_COUNT",
                   "judged_at": "2026-10-26T22:00:00+08:00"}, fh)
    st = {x["judge"]: x for x in judge_bus(d2, contract)["verdicts"]}
    case("B-SW7：判官落盘 evidence_missing → 归一化判 MISSING（非 FAIL/PASS）",
         st["interference"]["status"] == MISSING, st["interference"]["status"])

    with open(os.path.join(d2, "review", "mesh_assertions.json"), "w", encoding="utf-8") as fh:
        json.dump({"status": "FAILED", "tooling_missing": True,
                   "error_code": "MESH_DEP_MISSING",
                   "error_detail": "trimesh 未安装"}, fh)
    st = {x["judge"]: x for x in judge_bus(d2, contract)["verdicts"]}
    case("B-SW7：判官落盘 tooling_missing → 归一化判 ERROR（非 FAIL/PASS）",
         st["mesh"]["status"] == ERROR, st["mesh"]["status"])

    with open(os.path.join(d2, "review", "interference.json"), "w", encoding="utf-8") as fh:
        json.dump({"status": "FAILED"}, fh)  # 没有 missing 标记，普通失败
    st = {x["judge"]: x for x in judge_bus(d2, contract)["verdicts"]}
    case("对照：普通 FAILED（无标记）→ 仍是 FAIL，不被误判成 MISSING",
         st["interference"]["status"] == FAIL, st["interference"]["status"])

    shutil.rmtree(tmp, ignore_errors=True)
    fails = [r for r in res if not r[1]]
    for label, ok, extra in res:
        print("  %s %s%s" % ("PASS" if ok else "FAIL", label,
                             ("  [%s]" % extra) if extra and not ok else ""))
    print("\n%d/%d 通过" % (len(res) - len(fails), len(res)))
    if fails:
        print("JUDGE_PROTO_SELFTEST_FAILED %d 项" % len(fails))
        return False
    print("JUDGE_PROTO_SELFTEST_OK")
    return True


# ---------------------------------------------------------------------------
def _print_table(bundle):
    rows = bundle["verdicts"]
    wid = max([len(v["judge"]) for v in rows] + [5])
    print("%-*s  %-10s %-16s %s" % (wid, "judge", "status", "raw", "reason"))
    print("-" * (wid + 10 + 17 + 40))
    for v in rows:
        mark = " ⚠" if v.get("suspicions") else ""
        print("%-*s  %-10s %-16s %s%s" % (wid, v["judge"], LABEL[v["status"]],
                                          str(v["raw_status"])[:16], v["reason"][:66], mark))
    bad = [v for v in rows if v["status"] in BLOCKING]
    print("\n%d 道闸：通过 %d · 弃权 %d · 未声明 %d · 阻断 %d" % (
        len(rows),
        sum(1 for v in rows if v["status"] == PASS),
        sum(1 for v in rows if v["status"] == WAIVED),
        sum(1 for v in rows if v["status"] == NOT_REQUIRED),
        len(bad)))
    if bad:
        print("阻断项：" + "、".join("%s(%s)" % (v["judge"], v["status"]) for v in bad))
    # 落了盘却没人读的检查等于没有。这里强制把「判决不可复算」显示出来。
    unreplay = [v["judge"] for v in rows
                if any("复算" in s for s in (v.get("suspicions") or []))]
    if unreplay:
        print("⚠ 判决无法由证据复算（绿只能由作者相信）：" + "、".join(unreplay))
    return len(bad)


def main(argv=None):
    ap = argparse.ArgumentParser(description="统一判官协议：judge(总线) -> verdict")
    ap.add_argument("run_dir", nargs="?", help="运行目录（含 cad_job.yaml）")
    ap.add_argument("--contract", default="", help="接口表路径")
    ap.add_argument("--no-write", action="store_true", help="只算不落盘")
    ap.add_argument("--replay", action="store_true", help="与存档 verdict 对账")
    ap.add_argument("--execute", default="", help="按契约调起指定门禁的判官")
    ap.add_argument("--check", action="store_true", help="契约与实现一致性")
    ap.add_argument("--selftest", action="store_true", help="正反例自检")
    args = ap.parse_args(argv)

    if args.selftest:
        return EXIT_OK if run_selftest() else EXIT_SELFTEST_FAILED

    contract = load_contract(args.contract or None)

    if args.check:
        problems, registered, independent = check_contract(contract)
        for p in problems:
            print("  DRIFT %s" % p)
        for r in registered:
            print("  自证闸（已登记理由）%s" % r)
        for r in independent:
            print("  独立复核（判的不是自己采的证据）%s" % r)
        if problems:
            return EXIT_PROTO_DRIFT
        print("契约自检通过：门禁 %d · 构件 %d · 自证闸 %d · 独立复核 %d" % (
            len(_gates(contract)), len(_artifacts(contract)), len(registered),
            len(independent)))
        return EXIT_OK

    if not args.run_dir:
        ap.print_help()
        return EXIT_OK
    run_dir = os.path.abspath(args.run_dir)
    if not os.path.isdir(run_dir):
        sys.stderr.write("运行目录不存在：%s\n" % run_dir)
        return EXIT_BUS_CORRUPT

    if args.execute:
        gate = [g for g in _gates(contract) if g["id"] == args.execute]
        if not gate:
            sys.stderr.write("契约里没有门禁 %r\n" % args.execute)
            return EXIT_PROTO_DRIFT
        arts = _artifacts(contract)
        act, v = execute_and_judge(gate[0], arts, run_dir, _read_contract_doc(run_dir))
        print("执行：%s" % (act.get("cmd") or "-"))
        if act.get("error"):
            print("  拒绝/失败：%s" % act["error"])
            return EXIT_PROTO_DRIFT
        print("  exit=%s  证据是否本次改写=%s"
              % (act["exit"], "是" if act.get("evidence_updated") else "否"))
        print("  归一判定：%s（%s）" % (LABEL[v["status"]], v["reason"]))
        return EXIT_OK

    if args.replay:
        r = replay(run_dir, contract)
        for j, new, old, note in r["rows"]:
            print("  %-10s 现算=%-12s 存档=%-12s %s" % (j, new, old, note))
        if r["changed"]:
            print("\n结论变了：" + "; ".join("%s %s" % (a, b) for a, b in r["changed"]))
            return EXIT_REPLAY_MISMATCH
        if r["stale"]:
            print("\n证据已变未重判：" + "、".join(r["stale"]))
        return EXIT_OK

    bundle = judge_bus(run_dir, contract)
    blocked = _print_table(bundle)
    print("总线指纹 %s" % bundle["bus_fingerprint"][:16])
    if not args.no_write:
        out = write_verdicts(bundle, run_dir)
        print("verdict 落盘：%s" % os.path.relpath(out, run_dir).replace("\\", "/"))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
