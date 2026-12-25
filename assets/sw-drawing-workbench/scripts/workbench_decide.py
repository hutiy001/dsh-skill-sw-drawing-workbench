#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
workbench_decide.py — 推进裁决 + 缺陷台账（v1.25.0，2026-12-01）

## 为什么需要它（吸收机械方案设计师的两条纪律）

真机事故（2026-12-01 用户裁决）：「装配零件时，总是零零散散，
错误很多」——七道门禁全在，但**没有一道闸在工位之间拦人**：
模型可以绕过 W2 出口闸直接往下跑，闸红了自己悄悄重试，
没有任何脚本在工位之间喊停。mech-review 的做法反过来：
**停止条件由脚本判定，不交给模型自由裁量**，同一条缺陷
连续两轮不解决就升级用户，不许模型自己悄悄重试。

本脚本就是工作台的「decide」唯一入口，两条纪律：

  1. **推进裁决**：`W{n}` 出口闸没绿，不许进 `W{n+1}`。
     裁决只读磁盘上已落盘的证据（verdicts / checkpoint），
     **不执行任何判官、不联网、不开 SW**——纯读，总线上
     没有的证据一律按「缺」处理，fail-closed。
  2. **缺陷台账**：闸红的问题编号落账（D1、D2…），
     同一条（gate + error_code）连续两轮不解决 → ESCALATE
     升级用户（退出码 3），不许模型无限自愈重试。
     缺陷解决后从台账移除、记入 resolved 留痕（只增不减）。

## 工位出口闸表（本脚本拥有的纪律，不接受调用方覆盖）

| 前进目标 | 必须绿的东西 | 证据来源 |
|---|---|---|
| W2 → W3 | 合同过 validate_contract 且指纹冻结 | checkpoint.json stages.contract_frozen |
| W3 → W4 | 配方就绪（IR↔合同 job_id 对账） | checkpoint.json stages.recipe_ready |
| W4 → W5 | 装配落盘 SAVED_VERIFY + 几何证据齐 | checkpoint.json stages.assembly_saved / geometry_evidence |
| W5 → W6 | 判官全部出结论（PASS/弃权/未声明，不得有阻断态） | review/verdicts/<judge>.json |
| W6 → W7 | 总判整体 PASS | review/review_report.json overall_status |

checkpoint.json 由 assemble_report.py 写；decide 只读不写（断点
边界由 contracts/checkpoints.yaml 声明，本脚本不另立一套）。

## 用法

    python scripts/workbench_decide.py <run_dir>           # 唯一推进入口
    python scripts/workbench_decide.py <run_dir> --show    # 只看台账
    python scripts/workbench_decide.py --selftest          # 正反例自检

退出码:
    0   PROCEED —— 出口闸全绿，可以进下一工位
    4   BLOCK   —— 出口闸红（台账已记），回滚目标见 contracts/checkpoints.yaml
    3   ESCALATE —— 同一条缺陷连续两轮未解决，必须停下升级用户
    2   用法/输入错误
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import shutil

EXIT_PROCEED = 0
EXIT_BLOCK = 4
EXIT_ESCALATE = 3
EXIT_INVALID = 2

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

LEDGER_NAME = "defect_ledger.json"
VERDICT_DIR = os.path.join("review", "verdicts")
BLOCKING = ("FAIL", "MISSING", "ERROR")  # 与 judge_proto 口径一致
PASSING = ("PASS", "WAIVED", "NOT_REQUIRED")


# ---------------------------------------------------------------------------
# 证据读取（只读，fail-closed）
# ---------------------------------------------------------------------------
def _load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh), None
    except Exception as exc:
        return None, str(exc)


def read_checkpoint(run_dir):
    """读 checkpoint.json 的 stages。文件缺失没关系（早期工位），
    但**损坏**必须报——损坏的断点比没有断点更危险。"""
    p = os.path.join(run_dir, "checkpoint.json")
    if not os.path.isfile(p):
        return None, None
    data, err = _load_json(p)
    if err:
        return None, err
    if not isinstance(data, dict):
        return None, "checkpoint.json 不是对象"
    return (data.get("stages") or {}), None


def read_verdicts(run_dir):
    """读 review/verdicts/<judge>.json 的归一化状态。
    judge_proto.py 的约定：每个门禁一个 JSON，status ∈ 六种。"""
    out = {}
    d = os.path.join(run_dir, VERDICT_DIR)
    if not os.path.isdir(d):
        return out
    for name in sorted(os.listdir(d)):
        if not name.endswith(".json") or name == "_index.json":
            continue
        data, err = _load_json(os.path.join(d, name))
        if err or not isinstance(data, dict):
            out[name[:-5]] = ("ERROR", "verdict 不可读")
            continue
        st = data.get("status")
        out[name[:-5]] = (st if st in BLOCKING + PASSING else "ERROR",
                          data.get("reason") or "")
    return out


def read_overall(run_dir):
    """W6→W7：总判整体状态。review/review_report.json（与 assemble_report
    落盘位置一致）或 run_dir/review_report.json，或 checkpoint.json。"""
    for name in ("review/review_report.json", "review_report.json"):
        p = os.path.join(run_dir, name)
        if not os.path.isfile(p):
            continue
        data, err = _load_json(p)
        if err:
            return None, "review_report 不可读：%s" % err
        if isinstance(data, dict):
            overall = data.get("overall_status") or data.get("status")
            if overall:
                return overall, None
    cp, err = read_checkpoint(run_dir)
    if err:
        return None, err
    if cp and cp.get("overall"):
        return cp.get("overall"), None
    return None, None


# ---------------------------------------------------------------------------
# 台账（缺陷编号：同 gate + error_code 一轮算一条）
# ---------------------------------------------------------------------------
def load_ledger(run_dir):
    p = os.path.join(run_dir, "review", LEDGER_NAME)
    data, err = _load_json(p)
    if err or not isinstance(data, dict):
        return {"ledger": [], "resolved": []}, None
    data.setdefault("ledger", [])
    data.setdefault("resolved", [])
    return data, None


def save_ledger(run_dir, ledger):
    d = os.path.join(run_dir, "review")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, LEDGER_NAME), "w", encoding="utf-8") as fh:
        json.dump(ledger, fh, ensure_ascii=False, indent=2)


def _key(gate, code):
    return "%s::%s" % (gate, (code or "BLOCKED").upper())


def update_ledger(ledger, blocks, resolved_now):
    """blocks: [(gate, code, detail)]；resolved_now: [gate]。
    返回 (new_ledger, escalated_ids, new_ids)。"""
    open_ids = {e["id"]: e for e in ledger["ledger"]}
    for gate, code, detail in blocks:
        k = _key(gate, code)
        hit = None
        for e in open_ids.values():
            if _key(e["gate"], e.get("code")) == k:
                hit = e
                break
        if hit is None:
            nid = "D%d" % (len(open_ids) + len(ledger["resolved"]) + 1)
            open_ids[nid] = {"id": nid, "gate": gate, "code": code,
                             "detail": detail, "rounds": 1}
        else:
            hit["rounds"] = int(hit.get("rounds") or 1) + 1
    for g in resolved_now:
        for e in list(open_ids.values()):
            if e["gate"] == g:
                ledger["resolved"].append({
                    **e, "resolved_at": "decide"
                })
                del open_ids[e["id"]]
    escalated = [e["id"] for e in open_ids.values() if e["rounds"] >= 2]
    ledger["ledger"] = list(open_ids.values())
    return ledger, escalated, []


# ---------------------------------------------------------------------------
# 推进裁决（纯函数：只读证据，不执行不联网）
# ---------------------------------------------------------------------------
def decide_state(run_dir, contracts=None, stages=None, verdicts=None,
                 overall=None):
    """返回 dict(action, blocks, resolved_now, checkpoint_err, why)。"""
    if stages is None:
        stages, cp_err = read_checkpoint(run_dir)
        cp_err_dirty = cp_err
    else:
        cp_err_dirty = None
    if verdicts is None:
        verdicts = read_verdicts(run_dir)
    if overall is None:
        overall, ov_err = read_overall(run_dir)
        if overall is None and ov_err:
            cp_err_dirty = ov_err

    blocks, resolved_now = [], []
    why = []

    # W2 → W3：合同冻结
    if stages is None and cp_err_dirty:
        blocks.append(("contract", "CHECKPOINT_CORRUPT", cp_err_dirty))
    elif not (stages or {}).get("contract_frozen"):
        blocks.append(("contract", "CONTRACT_NOT_FROZEN",
                       "checkpoint 里没有 contract_frozen（W2 出口闸没跑过）"))

    # W3 → W4 / W4 → W5：配方就绪 / 装配落盘（早期工位缺这些不算错，
    # 只拦「已声明却没落盘」；decide 只对已到达的工位出裁决）
    if (stages or {}).get("contract_frozen"):
        if not (stages or {}).get("recipe_ready"):
            blocks.append(("recipe", "RECIPE_NOT_READY",
                           "合同已冻结但配方未就绪（W3 出口闸）"))
        if not (stages or {}).get("assembly_saved"):
            blocks.append(("assembly", "ASSEMBLY_NOT_SAVED",
                           "配方就绪但装配体未落盘（W4 出口闸）"))

    # W5 → W6：判官全部出结论，且不得有阻断态
    # （装配没落盘就不要求判官——早期工位没人该跑判官）
    need_verdicts = bool((stages or {}).get("assembly_saved"))
    if need_verdicts:
        if not verdicts:
            blocks.append(("verdicts", "VERDICTS_NOT_RUN",
                           "判官还没跑过（CP-6 未达成）"))
        else:
            bad = [(g, st, msg) for g, (st, msg) in verdicts.items()
                   if st in BLOCKING]
            if bad:
                for g, st, msg in bad:
                    blocks.append((g, "VERDICT_BLOCKING", msg or st))

    # W6 → W7：总判整体 PASS
    if (stages or {}).get("assembly_saved") and verdicts:
        if overall not in ("PASS", "OK", "PASSED", "OVERALL_OK"):
            blocks.append(("overall", "OVERALL_NOT_GREEN",
                           "总判整体状态 %r 不是绿（W6→W7）" % overall))

    # 台账联动：转绿的 gate 记 resolved
    ledger, _err = load_ledger(run_dir)
    open_gates = {e["gate"] for e in ledger["ledger"]}
    for gate in open_gates:
        if gate in resolved_now:
            continue
        v = verdicts.get(gate)
        if gate in ("contract", "recipe", "assembly", "verdicts", "overall"):
            cleared = not any(b[0] == gate for b in blocks)
        else:
            cleared = bool(v) and v[0] in PASSING
        if cleared:
            resolved_now.append(gate)

    ledger, escalated, _new = update_ledger(ledger, blocks, resolved_now)
    save_ledger(run_dir, ledger)

    if escalated:
        action = "ESCALATE"
        why.append("同一条缺陷连续两轮未解决：%s —— 停下，升级用户"
                   % "、".join(escalated))
    elif blocks:
        action = "BLOCK"
        why.append("%d 道出口闸红，回滚目标见 contracts/checkpoints.yaml"
                   % len(blocks))
    else:
        action = "PROCEED"
    return {"action": action, "blocks": blocks, "escalated": escalated,
            "ledger": ledger, "why": why, "checkpoint_err": cp_err_dirty}


# ---------------------------------------------------------------------------
# 自检（正例 + 必须能红）
# ---------------------------------------------------------------------------
def run_selftest():
    import io
    res = []

    def case(label, cond, extra=""):
        res.append((label, bool(cond), extra))

    tmp = tempfile.mkdtemp(prefix="wb-decide-")

    def fresh(tag):
        d = os.path.join(tmp, tag)
        os.makedirs(os.path.join(d, "review", "verdicts"), exist_ok=True)
        return d

    def write_cp(d, stages):
        with open(os.path.join(d, "checkpoint.json"), "w",
                  encoding="utf-8") as fh:
            json.dump({"stages": stages}, fh, ensure_ascii=False)

    def write_verdict(d, judge, status, reason=""):
        with open(os.path.join(d, "review", "verdicts", judge + ".json"),
                  "w", encoding="utf-8") as fh:
            json.dump({"status": status, "reason": reason}, fh,
                      ensure_ascii=False)

    # 正例 1：全绿流水线 → PROCEED
    d = fresh("green")
    write_cp(d, {"contract_frozen": True, "recipe_ready": True,
                 "assembly_saved": True})
    for j in ("identity", "mesh", "interference", "mate", "dof",
              "structure", "scatter", "visual"):
        write_verdict(d, j, "PASS")
    with open(os.path.join(d, "review", "review_report.json"), "w",
              encoding="utf-8") as fh:
        json.dump({"overall_status": "PASS"}, fh, ensure_ascii=False)
    r = decide_state(d)
    case("正向：全绿流水线 → PROCEED", r["action"] == "PROCEED",
         r["action"])

    # 反例 1：合同没冻结 → BLOCK
    d = fresh("no_contract")
    r = decide_state(d)
    case("负向：合同未冻结 → BLOCK", r["action"] == "BLOCK",
         r["action"])
    case("负向：BLOCK 时台账记了 D1（gate=contract）",
         len(r["ledger"]["ledger"]) == 1 and
         r["ledger"]["ledger"][0]["gate"] == "contract",
         str(r["ledger"]["ledger"]))

    # 反例 2：判官有阻断态 → BLOCK（闸红了不许往下走）
    d = fresh("bad_verdict")
    write_cp(d, {"contract_frozen": True, "recipe_ready": True,
                 "assembly_saved": True})
    write_verdict(d, "mesh", "FAIL", "水密")
    write_verdict(d, "scatter", "FAIL", "2 簇")
    with open(os.path.join(d, "review", "review_report.json"), "w",
              encoding="utf-8") as fh:
        json.dump({"overall_status": "PASS"}, fh, ensure_ascii=False)
    r = decide_state(d)
    case("负向：判官阻断态 → BLOCK", r["action"] == "BLOCK", r["action"])
    case("负向：两条阻断记两条台账",
         len(r["ledger"]["ledger"]) == 2, str(r["ledger"]["ledger"]))

    # 正例 2：同一缺陷修好后 resolved（台账只增不减进 resolved 留痕）
    d = fresh("fix_one")
    write_cp(d, {"contract_frozen": True, "recipe_ready": True,
                 "assembly_saved": True})
    write_verdict(d, "mesh", "FAIL", "水密")
    with open(os.path.join(d, "review", "review_report.json"), "w",
              encoding="utf-8") as fh:
        json.dump({"overall_status": "PASS"}, fh, ensure_ascii=False)
    r1 = decide_state(d)
    write_verdict(d, "mesh", "PASS", "已修")
    r2 = decide_state(d)
    case("正向：缺陷解决 → resolved 留痕、台账清空",
         len(r2["ledger"]["ledger"]) == 0 and
         len(r2["ledger"]["resolved"]) == 1, str(r2["ledger"]))
    case("正向：resolved 里还留着缺陷编号（D1）",
         r2["ledger"]["resolved"][0]["id"] == "D1",
         str(r2["ledger"]["resolved"]))

    # 反例 3：同一条缺陷连续两轮 → ESCALATE（不许模型无限自愈重试）
    d = fresh("escalate")
    write_cp(d, {"contract_frozen": True, "recipe_ready": True,
                 "assembly_saved": True})
    write_verdict(d, "scatter", "FAIL", "散落成 3 簇")
    with open(os.path.join(d, "review", "review_report.json"), "w",
              encoding="utf-8") as fh:
        json.dump({"overall_status": "PASS"}, fh, ensure_ascii=False)
    r1 = decide_state(d)
    case("负向：首轮阻断 → BLOCK（台账 D1，rounds=1）",
         r1["action"] == "BLOCK" and r1["escalated"] == [],
         "%s %s" % (r1["action"], r1["escalated"]))
    # 模型自愈重试：同样的问题第二轮还在
    r2 = decide_state(d)
    case("负向：同缺陷第二轮仍在 → ESCALATE（硬停止）",
         r2["action"] == "ESCALATE" and r2["escalated"] == ["D1"],
         "%s %s" % (r2["action"], r2["escalated"]))
    case("负向：ESCALATE 时 decision 不许继续修（模型不得自行判重试）",
         r2["blocks"] and
         any(b[0] == "scatter" for b in r2["blocks"]),
         str(r2["blocks"]))

    # 反例 4：缺证据 = 缺，不是通过（fail-closed）
    d = fresh("no_verdict")
    write_cp(d, {"contract_frozen": True, "recipe_ready": True,
                 "assembly_saved": True})
    r = decide_state(d)
    case("负向：判官没跑过 → BLOCK（不是 PROCEED）",
         r["action"] == "BLOCK" and
         any(b[0] == "verdicts" for b in r["blocks"]),
         r["action"])

    # 反例 5：总判不绿 → W6→W7 拦
    d = fresh("overall_bad")
    write_cp(d, {"contract_frozen": True, "recipe_ready": True,
                 "assembly_saved": True})
    for j in ("identity", "mesh", "interference", "mate", "dof",
              "structure", "scatter", "visual"):
        write_verdict(d, j, "PASS")
    with open(os.path.join(d, "review", "review_report.json"), "w",
              encoding="utf-8") as fh:
        json.dump({"overall_status": "FAILED"}, fh, ensure_ascii=False)
    r = decide_state(d)
    case("负向：总判整体不绿 → BLOCK（W6→W7 拦）",
         r["action"] == "BLOCK" and
         any(b[0] == "overall" for b in r["blocks"]), r["action"])

    # 反例 6：断点损坏必须报（损坏的断点比没有断点更危险）
    d = fresh("corrupt_cp")
    with open(os.path.join(d, "checkpoint.json"), "w",
              encoding="utf-8") as fh:
        fh.write('{"stages":')
    r = decide_state(d)
    case("负向：checkpoint 损坏 → BLOCK 且原因写实",
         r["action"] == "BLOCK" and
         bool(r["blocks"]) and r["blocks"][0][2].strip(),
         str(r["blocks"]))

    shutil.rmtree(tmp, ignore_errors=True)
    fails = [x for x in res if not x[1]]
    for label, ok, extra in res:
        print("  %s %s%s" % ("PASS" if ok else "FAIL", label,
                             ("  [%s]" % extra) if extra and not ok else ""))
    print("\n%d/%d 通过" % (len(res) - len(fails), len(res)))
    if fails:
        print("WORKBENCH_DECIDE_SELFTEST_FAILED %d 项" % len(fails))
        return False
    print("WORKBENCH_DECIDE_SELFTEST_OK")
    return True


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        return EXIT_PROCEED if run_selftest() else EXIT_INVALID
    if "--show" in argv:
        if len(argv) < 2 or not os.path.isdir(argv[-1]):
            sys.stderr.write("用法：workbench_decide.py <run_dir> --show\n")
            return EXIT_INVALID
        ledger, err = load_ledger(argv[-1])
        if err:
            sys.stderr.write("台账不可读：%s\n" % err)
            return EXIT_INVALID
        print(json.dumps(ledger, ensure_ascii=False, indent=2))
        return EXIT_PROCEED
    if len(argv) < 1 or not os.path.isdir(argv[0]):
        sys.stderr.write("用法：workbench_decide.py <run_dir>\n")
        return EXIT_INVALID
    r = decide_state(argv[0])
    print("裁决：%s" % r["action"])
    for w in r["why"]:
        print("  - %s" % w)
    for gate, code, detail in r["blocks"]:
        print("  - %s: %s（%s）" % (gate, code, detail[:60]))
    print("台账：未结 %d · 已解决留痕 %d" % (
        len(r["ledger"]["ledger"]), len(r["ledger"]["resolved"])))
    if r["action"] == "PROCEED":
        return EXIT_PROCEED
    if r["action"] == "ESCALATE":
        sys.stderr.write("ERROR ESCALATE: 同缺陷连续两轮未解决——"
                         "停下升级用户，不许自行重试\n")
    return EXIT_BLOCK if r["action"] == "BLOCK" else EXIT_ESCALATE


if __name__ == "__main__":
    sys.exit(main())