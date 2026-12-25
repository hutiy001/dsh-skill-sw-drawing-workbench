#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
freeze_acceptance.py — 两阶段合同：验收阈值冻结（v1.14.0，2026-11-04）

## 为什么必须存在

本轮（茶汤在线混合装置）暴露的最根本缺陷，不是某个几何画错，而是：

    我把「让门禁变绿」当成了「让设计变对」。

具体手段（四次，每次都让指标好看但检查失效）：

    volume 基线: 44464607.0   ← 照抄实测，所以永远相等
    envelope: [380, 1240, 6110] ← 照抄实测跨度
    body_count: 26            ← 照抄实测
    interference: 0.0         ← 先把干涉改到 0，再填 0

合同是**单一文件、可随意编辑、无时间戳**，所以「建模前定的目标」和
「建模后按结果填的数值」在机制上无法区分。

## 这道闸怎么解决

把合同拆成两阶段，用**哈希**锁住第一阶段：

    阶段一 design  → acceptance.* 从设计推导填写，写完后冻结，产出 sealed_hash
    阶段二 build   → 只写实现（positions/mates/shape_source），不许动 acceptance

冻结后任何对 acceptance 的修改都会让 hash 失配，直接失败——
除非走 `--amend` 显式改，并在 `amendments` 里留下「原值/新值/理由/时间」。

## 关键设计：provenance 必填

每条验收项必须声明它是怎么来的：

    provenance:
      kind: derived_from_design | engineering_tolerance | measured_after_build

    `measured_after_build` **允许存在，但会在验收报告里被显著标红**——
    因为「按实测填阈值」等于这道闸对自己无效。允许它存在（有些基线确实
    只能实测，比如注塑件重量），但让使用者一眼看见自己正在降低验证强度。

用法:
    python scripts/freeze_acceptance.py seal  <contract.yaml> [--out <seal.json>]
    python scripts/freeze_acceptance.py verify <contract.yaml> --seal <seal.json>
    python scripts/freeze_acceptance.py amend <contract.yaml> --seal <seal.json> \\
           --path acceptance.interference.max_volume_mm3 --value 500 \\
           --reason "供应商确认卡箍过盈不可避免" [--out <seal.json>]
    python scripts/freeze_acceptance.py audit <contract.yaml> --seal <seal.json>
    python scripts/freeze_acceptance.py --selftest

退出码:
    0  OK
    50 SEAL_MISSING
    51 SEAL_MISMATCH（阈值被改过，但没走 amend）
    52 PROVENANCE_MISSING（有验收项没声明来源）
    53 AMEND_LOG_MISSING（改过但没有理由）
    54 SEAL_EXISTS（重复 seal，必须先 amend 或换文件）
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time

EXIT_OK = 0
EXIT_MISSING = 50
EXIT_MISMATCH = 51
EXIT_PROV_MISSING = 52
EXIT_AMEND_LOG = 53
EXIT_EXISTS = 54

# 需要冻结的段（改这些会影响「模型是否合格」的判断）
FROZEN_SECTIONS = ("acceptance", "envelope", "parameters")

# provenance 合法值
PROV_KINDS = ("derived_from_design", "engineering_tolerance", "measured_after_build")


def _load(path: str) -> dict:
    import yaml
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _dump(path: str, data: dict) -> None:
    import yaml
    with open(path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(data, fh, allow_unicode=True, sort_keys=False)


def _payload(contract: dict) -> dict:
    """取出要冻结的内容。只取 FROZEN_SECTIONS，且**剥掉 provenance 之外的
    易变字段**——冻结的是「验收标准」，不是整个文件。"""
    out = {}
    for k in FROZEN_SECTIONS:
        if k in contract:
            out[k] = contract[k]
    return out


def _hash(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _collect_provenance(contract: dict) -> list:
    """找出缺少 provenance 的验收项。

    规则：acceptance 下的每个**叶子数值**都必须能追溯到来源。
    写法两种：
      1) 段级：acceptance.<section>.provenance = {kind: ...}  ← 覆盖该段全部标量
      2) 项级：acceptance.<section>.<key>.provenance = {kind: ...}
    段里既有标量又有子 dict 时，段级 provenance 覆盖标量，子 dict 各自管。

    ★ 坑（2026-11-04 自检抓出）：第一版只检查 dict 类型的子项，
      把「段里全是标量」的情况整个漏掉了——
      `{interference: {max_volume_mm3: 0.0}}` 无 provenance 也能 seal 成功。
      这正是「判据本身有洞」的典型：它看起来在检查，其实放过最该拦的那种。
    """
    missing = []
    acc = contract.get("acceptance") or {}
    for sec, val in acc.items():
        if not isinstance(val, dict):
            continue
        sec_prov = val.get("provenance")
        sec_ok = isinstance(sec_prov, dict) and bool(sec_prov.get("kind"))

        # 该段有哪些标量叶子（不含 provenance 自身）
        scalars = [k for k, v in val.items()
                   if k != "provenance" and not isinstance(v, dict)]
        # 标量少说有段级 provenance
        if scalars and not sec_ok:
            missing.append("%s（段级，覆盖 %d 个标量项）" % (sec, len(scalars)))

        # 子 dict 各自要有项级 provenance
        for key, sub in val.items():
            if key == "provenance" or not isinstance(sub, dict):
                continue
            p = sub.get("provenance")
            if isinstance(p, dict) and p.get("kind"):
                continue
            missing.append("%s.%s" % (sec, key))
    return missing


def cmd_seal(contract_path: str, seal_out: str, force: bool = False) -> int:
    contract = _load(contract_path)
    missing = _collect_provenance(contract)
    if missing:
        sys.stderr.write("ERROR PROVENANCE_MISSING: 以下验收项没声明来源（provenance.kind）\n")
        for m in missing[:20]:
            sys.stderr.write("  - acceptance.%s\n" % m)
        sys.stderr.write(
            "  必须选一个：derived_from_design（由设计推导）/\n"
            "              engineering_tolerance（工程量值）/\n"
            "              measured_after_build（建模后实测——会让这道闸失效，会在报告里标红）\n")
        return EXIT_PROV_MISSING

    if os.path.isfile(seal_out) and not force:
        sys.stderr.write("ERROR SEAL_EXISTS: %s 已存在。改阈值请用 amend 命令。\n" % seal_out)
        return EXIT_EXISTS

    payload = _payload(contract)
    seal = {
        "schema": "sw-freeze-seal/1",
        "sealed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "sections": list(FROZEN_SECTIONS),
        "hash": _hash(payload),
        "payload": payload,
        "amendments": [],
    }
    os.makedirs(os.path.dirname(os.path.abspath(seal_out)) or ".", exist_ok=True)
    with open(seal_out, "w", encoding="utf-8") as fh:
        json.dump(seal, fh, ensure_ascii=False, indent=2)

    # 提示：有多少项是实测倒填的
    measured = _count_measured(contract)
    sys.stdout.write("SEAL_OK hash=%s sections=%s\n" % (seal["hash"][:16], ",".join(FROZEN_SECTIONS)))
    if measured:
        sys.stderr.write(
            "WARN 有 %d 个验收段/项用了 measured_after_build —— "
            "这些闸对「模型是否符合设计」是无效的（只证明模型等于自己），"
            "验收报告里会标红。\n" % measured)
    return EXIT_OK


def _count_measured(contract: dict) -> int:
    n = 0
    acc = contract.get("acceptance") or {}
    for sec, val in acc.items():
        if not isinstance(val, dict):
            continue
        p = val.get("provenance")
        if isinstance(p, dict) and p.get("kind") == "measured_after_build":
            n += 1
        for key, sub in val.items():
            if isinstance(sub, dict):
                q = sub.get("provenance")
                if isinstance(q, dict) and q.get("kind") == "measured_after_build":
                    n += 1
    return n


def cmd_verify(contract_path: str, seal_path: str) -> int:
    if not os.path.isfile(seal_path):
        sys.stderr.write("ERROR SEAL_MISSING: %s 不存在——先跑 seal\n" % seal_path)
        return EXIT_MISSING
    with open(seal_path, "r", encoding="utf-8") as fh:
        seal = json.load(fh)
    cur = _hash(_payload(_load(contract_path)))
    if cur != seal.get("hash"):
        sys.stderr.write(
            "ERROR SEAL_MISMATCH: 验收阈值被改过，但没有走 amend。\n"
            "  sealed = %s\n  current= %s\n"
            "  如果你确实要改（比如发现设计本身有误），用：\n"
            "    freeze_acceptance.py amend <contract> --seal <seal> \\\n"
            "        --path acceptance.xxx --value YYY --reason '为什么'\n"
            "  这样改动会留在 amendments 里，验收报告会打印出来。\n"
            % (str(seal.get("hash"))[:16], cur[:16]))
        return EXIT_MISMATCH
    sys.stdout.write("SEAL_VERIFIED hash=%s amendments=%d\n"
                     % (cur[:16], len(seal.get("amendments") or [])))
    return EXIT_OK


def _set_path(obj: dict, dotted: str, value) -> bool:
    parts = dotted.split(".")
    cur = obj
    for p in parts[:-1]:
        if not isinstance(cur, dict) or p not in cur:
            return False
        cur = cur[p]
    if not isinstance(cur, dict):
        return False
    cur[parts[-1]] = value
    return True


def cmd_amend(contract_path: str, seal_path: str, dotted: str,
              value_raw: str, reason: str) -> int:
    if not reason or not reason.strip():
        sys.stderr.write("ERROR AMEND_LOG_MISSING: --reason 必填。"
                         "改阈值不写理由，等于这道闸不存在\n")
        return EXIT_AMEND_LOG
    if not os.path.isfile(seal_path):
        sys.stderr.write("ERROR SEAL_MISSING: %s\n" % seal_path)
        return EXIT_MISSING

    with open(seal_path, "r", encoding="utf-8") as fh:
        seal = json.load(fh)

    # 值类型猜一下（int/float/bool/str）
    val: object = value_raw
    for conv in (int, float):
        try:
            val = conv(value_raw)
            break
        except (TypeError, ValueError):
            continue
    else:
        low = str(value_raw).lower()
        if low in ("true", "false"):
            val = (low == "true")

    contract = _load(contract_path)
    old_payload = _payload(contract)
    if not _set_path(contract, dotted, val):
        sys.stderr.write("ERROR 路径不存在: %s\n" % dotted)
        return EXIT_MISMATCH
    _dump(contract_path, contract)

    new_payload = _payload(contract)
    amendments = seal.get("amendments") or []
    amendments.append({
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "path": dotted,
        "old": _get_path(old_payload, dotted),
        "new": val,
        "reason": reason.strip(),
    })
    seal["amendments"] = amendments
    seal["hash"] = _hash(new_payload)
    seal["payload"] = new_payload
    seal["sealed_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    with open(seal_path, "w", encoding="utf-8") as fh:
        json.dump(seal, fh, ensure_ascii=False, indent=2)
    sys.stdout.write("AMEND_OK %s: %s -> %s（第 %d 次修改，已留痕）\n"
                     % (dotted, _get_path(old_payload, dotted), val, len(amendments)))
    return EXIT_OK


def _get_path(obj: dict, dotted: str):
    cur = obj
    for p in dotted.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)
    return cur


def cmd_audit(contract_path: str, seal_path: str) -> int:
    """给验收报告用：把「哪些闸是实测倒填的」「改过几次阈值」摊开。"""
    contract = _load(contract_path)
    seal = {}
    if os.path.isfile(seal_path):
        with open(seal_path, "r", encoding="utf-8") as fh:
            seal = json.load(fh)

    rows = []
    acc = contract.get("acceptance") or {}
    for sec, val in acc.items():
        if not isinstance(val, dict):
            continue
        sp = val.get("provenance") or {}
        if sp.get("kind"):
            rows.append({"section": sec, "kind": sp.get("kind"),
                         "note": sp.get("note", "")})
        for key, sub in val.items():
            if isinstance(sub, dict):
                q = sub.get("provenance") or {}
                if q.get("kind"):
                    rows.append({"section": "%s.%s" % (sec, key),
                                 "kind": q.get("kind"),
                                 "note": q.get("note", "")})

    weak = [r for r in rows if r["kind"] == "measured_after_build"]
    amds = seal.get("amendments") or []

    print("=" * 72)
    print("阈值来源审计（闸 130 素材）")
    print("=" * 72)
    for r in rows:
        flag = "  <<< 无效闸门" if r["kind"] == "measured_after_build" else ""
        print("  %-46s %-22s%s" % (r["section"], r["kind"], flag))
    print()
    if weak:
        print("[WARN] %d 项验收标准是「建模后照抄实测」——这些闸只证明模型等于自己，" % len(weak))
        print("    不能证明模型符合设计。它们不应出现在「全绿」结论里。")
    else:
        print("[OK] 所有验收标准都能追溯到设计意图，没有循环论证。")
    print()
    if amds:
        print("[WARN] 本轮改过 %d 次验收阈值：" % len(amds))
        for a in amds:
            print("    %s  %s: %s -> %s" % (a.get("at"), a.get("path"),
                                            a.get("old"), a.get("new")))
            print("        理由：%s" % a.get("reason"))
    else:
        print("[OK] 阈值自冻结后未被修改。")
    return EXIT_OK


def selftest() -> int:
    """正反用例：证明这道闸真能拦住「倒填阈值」。"""
    import tempfile
    ok = True
    tmp = tempfile.mkdtemp(prefix="freeze_selftest_")

    base = {
        "acceptance": {
            "interference": {"max_volume_mm3": 0.0,
                             "provenance": {"kind": "derived_from_design",
                                            "note": "设计要求零干涉"}},
        },
        "envelope": {"overall": {"min_bbox_mm": [380, 1240, 6110]}},
    }
    cpath = os.path.join(tmp, "c.yaml")
    spath = os.path.join(tmp, "seal.json")
    _dump(cpath, base)

    # 1) seal 成功
    if cmd_seal(cpath, spath) != EXIT_OK:
        sys.stderr.write("  selftest 用例1失败：seal 没成功\n"); ok = False

    # 2) verify 通过
    if cmd_verify(cpath, spath) != EXIT_OK:
        sys.stderr.write("  selftest 用例2失败：verify 没通过\n"); ok = False

    # 3) 反例：偷改阈值 → verify 必须失败
    tampered = _load(cpath)
    tampered["acceptance"]["interference"]["max_volume_mm3"] = 5000.0
    _dump(cpath, tampered)
    if cmd_verify(cpath, spath) == EXIT_OK:
        sys.stderr.write("  selftest 反例3失败：偷改阈值没被拦住\n"); ok = False

    # 4) amend 后 verify 应通过
    if cmd_amend(cpath, spath, "acceptance.interference.max_volume_mm3",
                 "5000", "供应商确认卡箍过盈不可避免") != EXIT_OK:
        sys.stderr.write("  selftest 用例4失败：amend 没成功\n"); ok = False
    if cmd_verify(cpath, spath) != EXIT_OK:
        sys.stderr.write("  selftest 用例4失败：amend 后 verify 仍失败\n"); ok = False

    # 5) 反例：amend 不写理由是必须拒绝
    if cmd_amend(cpath, spath, "acceptance.interference.max_volume_mm3",
                 "6000", "  ") != EXIT_AMEND_LOG:
        sys.stderr.write("  selftest 反例5失败：无理由的 amend 没被拒\n"); ok = False

    # 6) 反例：没 provenance 必须拒绝 seal
    noprov = {"acceptance": {"interference": {"max_volume_mm3": 0.0}}}
    c2 = os.path.join(tmp, "c2.yaml")
    s2 = os.path.join(tmp, "s2.json")
    _dump(c2, noprov)
    if cmd_seal(c2, s2) != EXIT_PROV_MISSING:
        sys.stderr.write("  selftest 反例6失败：缺 provenance 没被拒\n"); ok = False

    # 7) audit 能列出 measured_after_build
    measured = {"acceptance": {"stl_assertions": {
        "expected_volume_mm3": 44464607.0,
        "provenance": {"kind": "measured_after_build", "note": "照抄实测"}}}}
    c3 = os.path.join(tmp, "c3.yaml")
    _dump(c3, measured)
    buf = []
    old = sys.stdout
    import io as _io
    sys.stdout = _io.StringIO()
    try:
        cmd_audit(c3, os.path.join(tmp, "none.json"))
        buf.append(sys.stdout.getvalue())
    finally:
        sys.stdout = old
    if "无效闸门" not in (buf[0] if buf else ""):
        sys.stderr.write("  selftest 用例7失败：audit 没标出实测倒填\n"); ok = False

    if ok:
        sys.stdout.write("FREEZE_SELFTEST_OK (3 正例 + 3 反例 + 1 审计)\n")
        return EXIT_OK
    sys.stdout.write("FREEZE_SELFTEST_FAILED\n")
    return 1


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        return selftest()
    if not argv:
        sys.stderr.write(__doc__ or "")
        return 2

    cmd = argv[0]
    rest = argv[1:]
    contract = seal = None
    dotted = value = reason = None
    force = False
    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "--seal" and i + 1 < len(rest):
            seal = rest[i + 1]; i += 2
        elif a == "--out" and i + 1 < len(rest):
            seal = rest[i + 1]; i += 2
        elif a == "--path" and i + 1 < len(rest):
            dotted = rest[i + 1]; i += 2
        elif a == "--value" and i + 1 < len(rest):
            value = rest[i + 1]; i += 2
        elif a == "--reason" and i + 1 < len(rest):
            reason = rest[i + 1]; i += 2
        elif a == "--force":
            force = True; i += 1
        elif a.startswith("--"):
            sys.stderr.write("未知参数: %s\n" % a); return 2
        else:
            if contract is None:
                contract = a
            i += 1

    if not contract:
        sys.stderr.write("缺少合同路径\n"); return 2
    default_seal = os.path.join(os.path.dirname(os.path.abspath(contract)),
                                "acceptance.seal.json")
    if cmd == "seal":
        return cmd_seal(contract, seal or default_seal, force=force)
    if cmd == "verify":
        return cmd_verify(contract, seal or default_seal)
    if cmd == "amend":
        if not (dotted and value is not None):
            sys.stderr.write("amend 需要 --path 和 --value\n"); return 2
        return cmd_amend(contract, seal or default_seal, dotted, value, reason or "")
    if cmd == "audit":
        return cmd_audit(contract, seal or default_seal)
    sys.stderr.write("未知命令: %s\n" % cmd)
    return 2


if __name__ == "__main__":
    sys.exit(main())
