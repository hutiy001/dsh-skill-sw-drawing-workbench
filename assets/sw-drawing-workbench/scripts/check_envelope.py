#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_envelope.py — 整机包络与比例闸（B-SW14，v1.8.2）

它回答两个此前**没有任何一道闸回答**的问题：

    1. 这东西装得下它该装的那些件吗？
    2. 零件与整机的比例自洽吗？（零件比整机还大 = 画错了）

真机事故（2026-10-26 电脑机箱 E2E，用户三问中的前两问）：

    - 风扇画的是 119×119×25.4，**单件尺寸是对的**，但整机只有 192×320×190，
      装不进 ATX 主板（305×244）——「每个零件都对、整机装不下」；
    - 零件表里**根本没有显卡**，机箱也没有显卡位的空间；
    - 散热器实测 92×92×55 是下压式，被当成塔式写进合同。

    七道门禁一道都没拦住：身份门禁只数零件个数、干涉只看重叠、
    配合构型只看孔心对不对、能动性只看转不转得动。**没有一道闸核对
    「整机 ≥ 必装件」** —— 装配可以完全自洽却根本不成立。

所以本闸在合同里显式声明「必装项清单 + 它们的真实尺寸 + 整机最小外形」，
再用**实测包围盒**兑现。三件事分开判：

    A. 必装件在不在零件表里（缺显卡 → 立刻见血）
    B. 整机装不装得下这些件（排序后逐轴比较，与姿态无关）
    C. 有没有零件比整机还大（比例不自洽）

输入实测尺寸的三种方式（按优先序）：
    --bbox x,y,z            直接给整机包围盒（离线自检、快速核对用）
    --stl <assembly.stl>    用 trimesh 量整机 STL
    --components <json>     逐个组件的实测包围盒（判 C 必需）

退出码：0 通过 / 72 判定失败 / 98 缺输入（合同无 envelope 段或没给实测尺寸）
缺输入时**必须落盘诚实状态**（B-SW7 纪律）：不落盘等于让下游读到上一轮旧结论。
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import logio  # noqa: E402

EXIT_OK = 0
EXIT_ENVELOPE_FAIL = 72          # 装不下 / 缺必装件 / 比例不自洽
EXIT_ENVELOPE_NO_INPUT = 98      # 合同没声明 envelope，或没给任何实测尺寸

# 判定结论（写进 review/envelope.json 的 status 字段）
ST_OK = "ENVELOPE_OK"
ST_TOO_SMALL = "ENVELOPE_TOO_SMALL"
ST_HOLD_MISSING = "ENVELOPE_HOLD_MISSING"
ST_RATIO = "ENVELOPE_RATIO_MISMATCH"
ST_NO_INPUT = "ENVELOPE_NO_INPUT"
ST_WAIVED = "ENVELOPE_WAIVED"

# 比例异常软预警阈值（组件最大边 ÷ 整机最大边）。只拦"整机几乎不比某件大"的硬性
# 崩坏；取 0.7 而非 0.5 避免误报正常长显卡（~285/470≈0.6）。理由见
# check_thresholds.py::PROPORTION_WARN_RATIO。
PROPORTION_WARN_RATIO = 0.7


# 结论严重度：同级取先出现者，高级覆盖低级。
# 「缺必装件」最根本（装配体里压根没这东西），其后是「装不下」，
# 「零件比整机大」是装不下的一种表现，与它同级。
_SEVERITY = {ST_OK: 0, ST_RATIO: 2, ST_TOO_SMALL: 2, ST_HOLD_MISSING: 3,
             ST_NO_INPUT: 4, ST_WAIVED: 1}


def _raise(cur: str, new: str) -> str:
    if _SEVERITY.get(new, 0) > _SEVERITY.get(cur, 0):
        return new
    return cur


def _desc(values) -> list:
    """降序排列的尺寸三元组（与轴序无关地比较「能不能装下」）。"""
    return sorted([float(v) for v in values], reverse=True)


def _parse_dims(value):
    """把 dims 解析成三个数。

    接受：`[305, 244, 1.6]` 或 `"305×244×1.6"` / `"305x244x1.6"` /
    `"305*244*1.6"` / `"305,244,1.6"`（含中文逗号）。解析不出返回 None。
    """
    if isinstance(value, (list, tuple)):
        nums = []
        for v in value:
            try:
                nums.append(float(v))
            except (TypeError, ValueError):
                return None
        return nums or None
    if isinstance(value, str):
        txt = value.replace("，", ",").replace("×", "x").replace("X", "x")
        txt = txt.replace("*", "x").replace(";", "x")
        parts = [p.strip() for p in txt.replace(",", "x").split("x") if p.strip()]
        nums = []
        for p in parts:
            try:
                nums.append(float(p))
            except ValueError:
                return None
        return nums or None
    return None


def _load_yaml(path: str) -> dict:
    try:
        import yaml
    except ImportError:
        sys.stderr.write("ERROR 缺少 pyyaml\n")
        sys.exit(EXIT_ENVELOPE_NO_INPUT)
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _load_components(path: str) -> dict:
    """组件实测包围盒。接受两种形状：

        [{"name": "主板", "bbox_mm": [305, 244, 1.6]}, ...]
        {"主板": [305, 244, 1.6], ...}
    """
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    out = {}
    if isinstance(data, dict):
        for k, v in data.items():
            out[str(k)] = v
    elif isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            box = item.get("bbox_mm") or item.get("bbox")
            if name and box:
                out[str(name)] = box
    return out


def _stl_bbox(path: str):
    try:
        import trimesh
    except ImportError:
        return None, "缺少 trimesh，无法从 STL 量取包围盒"
    if not os.path.isfile(path):
        return None, "STL 不存在: %s" % path
    try:
        mesh = trimesh.load(path, force="mesh")
        if mesh is None or not hasattr(mesh, "bounds") or mesh.bounds is None:
            return None, "STL 读不出包围盒: %s" % path
        lo, hi = mesh.bounds
        return [float(hi[i] - lo[i]) for i in range(3)], None
    except Exception as exc:  # noqa: BLE001 —— 读不动就是读不动，如实报
        return None, "STL 读取失败: %s" % exc


def _component_names(contract: dict) -> list:
    asm = contract.get("assembly") or {}
    names = []
    base = asm.get("base_component")
    if base:
        names.append(str(os.path.splitext(os.path.basename(str(base)))[0]))
    for c in asm.get("components") or []:
        if isinstance(c, dict) and c.get("name"):
            names.append(str(c["name"]))
    return names


def _name_present(name: str, pool) -> bool:
    """名单匹配：全等优先，其次子串（「显卡」匹配「显卡-1」）。"""
    if name in pool:
        return True
    return any(name in p or p in name for p in pool)


def judge(contract: dict, overall_bbox, comp_boxes: dict) -> dict:
    """纯判定函数（不碰文件系统），便于 `--selftest` 用合成数据打全分支。"""
    env = contract.get("envelope")
    findings = []
    status = ST_OK

    if not isinstance(env, dict):
        return {"status": ST_NO_INPUT, "findings": ["合同没有 envelope 段："
                                                    "可容纳类装配体必须声明整机包络与必装项"],
                "checks": []}
    if env.get("status") == "waived":
        return {"status": ST_WAIVED,
                "findings": ["envelope 被豁免：%s" % (env.get("waive_reason") or "未写理由")],
                "checks": []}

    if not overall_bbox:
        return {"status": ST_NO_INPUT,
                "findings": ["没有整机实测包围盒：用 --bbox x,y,z 或 --stl <assembly.stl> 提供"],
                "checks": []}

    box = _desc(overall_bbox)
    checks = []

    # --- 1. 整机最小外形 ---
    min_box = env.get("overall")
    if isinstance(min_box, dict):
        want = _parse_dims(min_box.get("min_bbox_mm"))
        if want:
            w = _desc(want)
            ok = all(box[i] + 1e-6 >= w[i] for i in range(min(len(box), len(w))))
            checks.append({"check": "overall_min_bbox", "expect_mm": w,
                           "actual_mm": box, "ok": ok})
            if not ok:
                status = _raise(status, ST_TOO_SMALL)
                findings.append("整机外形 %s 小于声明的最小外形 %s（%s）"
                                % (box, w, min_box.get("source") or "未注明来源"))

    # --- 2. 必装项：在不在 + 装不装得下 ---
    pool = set(_component_names(contract)) | set(comp_boxes.keys())
    for i, hold in enumerate(env.get("holds") or []):
        if not isinstance(hold, dict):
            continue
        name = str(hold.get("name") or ("holds[%d]" % i))
        dims = _parse_dims(hold.get("dims_mm") or hold.get("dims"))
        clearance = float(hold.get("clearance_mm") or 0.0)

        if not dims:
            status = _raise(status, ST_TOO_SMALL)
            checks.append({"check": "hold_dims", "name": name, "ok": False})
            findings.append("必装项 %r 没写 dims_mm：装得下与否无从判断，"
                            "必须写出检索到的真实尺寸（如 [305, 244, 1.6]）" % name)
            continue
        if hold.get("must_exist", True) and not _name_present(name, pool):
            status = _raise(status, ST_HOLD_MISSING)
            checks.append({"check": "hold_exists", "name": name, "ok": False})
            findings.append("必装项 %r 不在零件表里 —— 装配体里根本没有这个件"
                            "（真机事故：机箱零件表缺显卡）" % name)
            continue
        d = _desc(dims)
        ok = all(d[i] + clearance <= box[i] + 1e-6 for i in range(min(len(d), len(box))))
        checks.append({"check": "hold_fits", "name": name, "need_mm": d,
                       "have_mm": box, "clearance_mm": clearance, "ok": ok})
        if not ok:
            status = _raise(status, ST_TOO_SMALL)
            findings.append("必装项 %r 需要 %s mm（含 %g 余量），整机只有 %s mm —— 装不下"
                            % (name, d, clearance, box))

    # --- 3. 比例：有没有零件比整机还大 ---
    for name, raw in (comp_boxes or {}).items():
        cb = _parse_dims(raw)
        if not cb:
            continue
        c = _desc(cb)
        ok = all(c[i] <= box[i] + 1e-6 for i in range(min(len(c), len(box))))
        if not ok:
            status = _raise(status, ST_RATIO)
            checks.append({"check": "component_ratio", "name": name,
                           "component_mm": c, "overall_mm": box, "ok": False})
            findings.append("组件 %r 的外形 %s 大于整机 %s —— 比例不自洽"
                            "（真机事故：风扇单件尺寸对，但整机装不进主板）" % (name, c, box))

    # --- 4. 比例异常预警（软性，不判失败）---
    # 真机教训（2026-10-27）：用户说"风扇和整机比例不对"，其实风扇 120mm 正确，
    # 真因是整机太小（192×320×190）。这条预警把"某件显得过大"自动转成
    # "先怀疑整机是否过小"的方向提示，而非让人去改那个对的零件。
    # 阈值 0.7：只拦"整机几乎不比某件大"的硬性比例崩坏；0.5 会把塔箱里正常的
    # 长显卡（~285/470≈0.6）误报，故取 0.7 并登记理由（见 check_thresholds）。
    proportion_warnings = []
    for name, raw in (comp_boxes or {}).items():
        cb = _parse_dims(raw)
        if not cb:
            continue
        ratio = max(cb) / (max(box) if max(box) > 0 else 1.0)
        if ratio > PROPORTION_WARN_RATIO:
            proportion_warnings.append(
                "组件 %r 最大边占整机最大边 %.0f%%（%s vs %s）—— 若其检索尺寸已对标正确，"
                "优先怀疑整机过小，而非该件画错" % (name, ratio * 100, _desc(cb), box))
    if proportion_warnings:
        findings.extend(proportion_warnings)

    return {"status": status, "findings": findings, "checks": checks,
            "overall_bbox_mm": box, "proportion_warnings": proportion_warnings}


def _report_path(contract_path: str, report: str = None) -> str:
    return report or logio.review_report_path(contract_path, logio.EVIDENCE_ENVELOPE)


def _verdict_md_path(contract_path: str) -> str:
    base = os.path.dirname(logio.review_report_path(contract_path, logio.EVIDENCE_ENVELOPE))
    return os.path.join(base or ".", "ENVELOPE_结论.md")


def _write_verdict_md(path: str, result: dict, contract_path: str):
    """人话结论：让"整机装不装得下 / 比例自不自洽"一眼可见，不埋在 JSON 里。"""
    status = result.get("status")
    box = result.get("overall_bbox_mm")
    lines = ["# 包络与比例闸 · 人话结论", ""]
    if status == ST_OK:
        lines.append("- **结论：通过（ENVELOPE_OK）**。整机实测 %s mm 装得下全部必装件，"
                     "比例自洽。" % (box,))
    elif status == ST_NO_INPUT:
        lines.append("- **结论：缺输入（ENVELOPE_NO_INPUT）**。%s"
                     % ("；".join(result.get("findings", [])) or "合同未声明 envelope 或没给实测尺寸"))
    elif status == ST_WAIVED:
        lines.append("- **结论：豁免（ENVELOPE_WAIVED）**。%s"
                     % (result.get("findings", [""])[0] if result.get("findings") else ""))
    else:
        lines.append("- **结论：不成立（%s）**。装配可以自洽，但整机仍然不成立——"
                     "零件对不等于整机对。" % status)
        for f in result.get("findings", []):
            lines.append("  - %s" % f)
    if box:
        lines.append("")
        lines.append("- 整机实测外包盒：**%s mm**（宽×深×高，排序无关）。" % box)
    pw = result.get("proportion_warnings") or []
    if pw:
        lines.append("")
        lines.append("## 比例异常预警（软性，不判失败）")
        for w in pw:
            lines.append("- %s" % w)
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def _write(report_path: str, payload: dict):
    os.makedirs(os.path.dirname(os.path.abspath(report_path)) or ".", exist_ok=True)
    with open(report_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)


def main(argv: list) -> int:
    if not argv:
        sys.stderr.write("用法: check_envelope.py <cad_job.yaml> "
                         "[--bbox x,y,z | --stl <assembly.stl>] "
                         "[--components <components.json>] [--report <path>]\n"
                         "      check_envelope.py --selftest\n")
        return logio.EXIT_CLI_USAGE
    if "--selftest" in argv:
        return selftest()

    contract_path = argv[0]
    bbox = None
    stl = None
    comp_path = None
    report = None
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == "--bbox" and i + 1 < len(argv):
            bbox = _parse_dims(argv[i + 1])
            i += 2
        elif a == "--stl" and i + 1 < len(argv):
            stl = argv[i + 1]
            i += 2
        elif a == "--components" and i + 1 < len(argv):
            comp_path = argv[i + 1]
            i += 2
        elif a == "--report" and i + 1 < len(argv):
            report = argv[i + 1]
            i += 2
        elif a == "--selftest":
            return selftest()
        else:
            sys.stderr.write("未知参数: %s\n" % a)
            return logio.EXIT_CLI_USAGE

    if not os.path.isfile(contract_path):
        sys.stderr.write("ERROR 合同不存在: %s\n" % contract_path)
        return EXIT_ENVELOPE_NO_INPUT

    contract = _load_yaml(contract_path)
    overall = bbox
    stl_err = None
    if overall is None and stl:
        overall, stl_err = _stl_bbox(stl)

    comp_boxes = {}
    if comp_path and os.path.isfile(comp_path):
        comp_boxes = _load_components(comp_path)

    result = judge(contract, overall, comp_boxes)
    status = result["status"]

    payload = dict(result)
    payload["contract"] = os.path.abspath(contract_path)
    payload["source_of_bbox"] = ("--bbox" if bbox else ("--stl" if stl else None))

    # 人话结论（item 6：包络/比例闸前置为可见结论）
    _write_verdict_md(_verdict_md_path(contract_path), result, contract_path)

    if status == ST_NO_INPUT:
        detail = "; ".join(result["findings"]) + (("；" + stl_err) if stl_err else "")
        _write(_report_path(contract_path, report), payload)
        logio.write_judge_absent(_report_path(contract_path, report), status,
                                 EXIT_ENVELOPE_NO_INPUT, detail, kind="evidence",
                                 missing=result["findings"])
        sys.stderr.write("ERROR ENVELOPE_NO_INPUT %s\n" % detail)
        return EXIT_ENVELOPE_NO_INPUT

    _write(_report_path(contract_path, report), payload)

    if status == ST_WAIVED:
        sys.stdout.write("ENVELOPE_WAIVED %s\n" % (result["findings"][0] if result["findings"] else ""))
        return EXIT_OK

    if status != ST_OK:
        for line in result["findings"]:
            sys.stderr.write("  - %s\n" % line)
        sys.stderr.write("ERROR %s 整机包络不成立：装配可以自洽但仍不成立 —— "
                         "零件对不等于整机对\n" % status)
        return EXIT_ENVELOPE_FAIL

    sys.stdout.write("ENVELOPE_OK overall=%s holds=%d\n"
                     % (result.get("overall_bbox_mm"),
                        len([c for c in result["checks"] if c.get("check") == "hold_fits"])))
    return EXIT_OK


# ---------------------------------------------------------------------------
# 自检：正反两头都要有（只会红的闸和永远绿的闸一样是废的）
# ---------------------------------------------------------------------------
def selftest() -> int:
    import tempfile

    ok_all = True
    tmp = tempfile.mkdtemp(prefix="sw2024-envelope-")

    def case(name, contract, bbox, comps, expect_status, expect_rc=None):
        nonlocal ok_all
        r = judge(contract, bbox, comps)
        st = r["status"]
        good = (st == expect_status)
        if expect_rc is not None:
            good = good and True
        print("[%s] %-46s status=%s" % ("OK" if good else "XX", name, st))
        if not good:
            print("    期望 %s，实际 %s；findings=%s" % (expect_status, st, r["findings"]))
        ok_all = ok_all and good
        return r

    base_contract = {
        "job": {"id": "x", "type": "assembly", "name": "电脑机箱"},
        "assembly": {
            "base_component": "箱体.SLDPRT",
            "components": [
                {"name": "主板", "source": "主板.SLDPRT"},
                {"name": "显卡", "source": "显卡.SLDPRT"},
                {"name": "风扇", "source": "风扇.SLDPRT"},
            ],
        },
        "envelope": {
            "status": "verified",
            "overall": {"min_bbox_mm": [180, 380, 400], "source": "ATX 中塔典型外形"},
            "holds": [
                {"name": "主板", "dims_mm": [305, 244, 1.6], "clearance_mm": 5},
                {"name": "显卡", "dims_mm": [320, 130, 55], "clearance_mm": 5},
            ],
        },
    }

    # 1) 正向：整机够大、必装件都在、组件都不超整机
    case("正向：整机装得下全部必装件", base_contract,
         [200, 400, 450], {"主板": [305, 244, 1.6], "显卡": [320, 130, 55],
                           "风扇": [119, 119, 25.4]}, ST_OK)

    # 2) 负向：整机太小（真机事故的原始形状：192×320×190 装不下 305×244 主板）
    case("负向：整机装不下主板 -> TOO_SMALL", base_contract,
         [190, 320, 190], {"主板": [305, 244, 1.6]}, ST_TOO_SMALL)

    # 3) 负向：零件表缺必装件（真机事故：没有显卡）
    no_gpu = json.loads(json.dumps(base_contract, ensure_ascii=False))
    no_gpu["assembly"]["components"] = [{"name": "主板", "source": "主板.SLDPRT"}]
    case("负向：必装项显卡不在零件表 -> HOLD_MISSING", no_gpu,
         [200, 400, 450], {}, ST_HOLD_MISSING)

    # 4) 负向：组件比整机还大（比例不自洽）
    case("负向：组件外形大于整机 -> RATIO_MISMATCH", base_contract,
         [200, 400, 450], {"风扇": [600, 600, 600]}, ST_RATIO)

    # 5) 负向：必装项没写尺寸
    nodim = json.loads(json.dumps(base_contract, ensure_ascii=False))
    nodim["envelope"]["holds"] = [{"name": "主板"}]
    case("负向：必装项缺 dims_mm -> TOO_SMALL", nodim, [200, 400, 450], {}, ST_TOO_SMALL)

    # 6) 缺输入：合同没有 envelope 段
    case("缺输入：合同无 envelope 段 -> NO_INPUT",
         {"job": {"id": "x", "type": "assembly", "name": "夹具"}, "assembly": {}},
         [100, 100, 100], {}, ST_NO_INPUT)

    # 7) 缺输入：没给实测包围盒
    case("缺输入：无实测 bbox -> NO_INPUT", base_contract, None, {}, ST_NO_INPUT)

    # 8) 豁免：waived 放行但必须留理由
    waived = json.loads(json.dumps(base_contract, ensure_ascii=False))
    waived["envelope"] = {"status": "waived", "waive_reason": "纯教学夹具，无形体约束"}
    case("豁免：waived 放行", waived, [10, 10, 10], {}, ST_WAIVED)

    # 9) dims 解析：中文乘号与列表两种写法等价
    d1 = _parse_dims("305×244×1.6")
    d2 = _parse_dims([305, 244, 1.6])
    good = d1 == d2 == [305.0, 244.0, 1.6]
    print("[%s] dims 解析：'305×244×1.6' 与列表等价" % ("OK" if good else "XX"))
    ok_all = ok_all and good

    # 10) 端到端：写一份真合同跑 CLI，确认退出码与落盘
    try:
        import yaml
        p = os.path.join(tmp, "cad_job.yaml")
        with open(p, "w", encoding="utf-8") as fh:
            yaml.safe_dump(base_contract, fh, allow_unicode=True)
        sys.argv_backup = None
        rc = main([p, "--bbox", "200,400,450", "--report",
                   os.path.join(tmp, "envelope.json")])
        good = rc == EXIT_OK and os.path.isfile(os.path.join(tmp, "envelope.json"))
        print("[%s] 端到端：CLI 正向退出 0 且落盘 envelope.json（rc=%s）"
              % ("OK" if good else "XX", rc))
        ok_all = ok_all and good
    except ImportError:
        print("[--] 端到端跳过：无 pyyaml")

    print("\nENVELOPE_SELFTEST %s" % ("PASS" if ok_all else "FAIL"))
    return EXIT_OK if ok_all else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
