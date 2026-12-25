#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
selftest_all.py — 全门禁自检总入口（v1.14.0，2026-11-04）

## 为什么需要它

本轮复盘发现：15 个门禁脚本里**只有 5 个**带 selftest，包括主闸
`validate_contract` 在内的 8 道「能不能拦住错误」从未被证明过。

而这个技能的两种真实事故，恰恰都出在「判据本身有洞」：

  1. 闸 126（路径连续性）第一版拿 `min(gaps)` 判——三轴里只要一轴重叠就放过，
     于是「X 相距 423mm、Y/Z 完全重叠」被判通过。这正是真实事故的形状。
     是我给 `validate_contract` 补自检时才发现的。
  2. 配方闸从不检查 `mates[].entities[].component` 是否真在配方里，
     「配合引用了不存在的零件」一路放行到 SW 构建才炸，现场离根因很远。

所以：**每个闸都必须能被「已知缺陷」证伪**，否则它只是装饰。

## 用法

    python scripts/selftest_all.py            # 跑全部可离线自检
    python scripts/selftest_all.py --list     # 只看清单与状态

## 分两类

  · 离线自检（不依赖 SW / 不依赖历史项目）：本脚本负责跑
  · 在线自检（要 SW 实例或真实装配体）：只登记，需人工在 W5 之后跑

退出码：0 全通过 / 1 有失败
"""

from __future__ import annotations

import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable

# (脚本名, 说明, 是否离线可跑)
GATES = [
    # ── 离线自检：造数据即可验证判据 ──
    ("validate_contract.py", "合同 schema + 闸 125 配合覆盖 + 闸 126 路径连续", True),
    ("validate_recipe.py", "VBA 配方 schema + 组件引用存在性", True),
    ("validate_mesh.py", "STL 水密/体积/包围盒/体数", True),
    ("validate_assembly_mesh.py", "闸 128 装配体网格健康度（负体积等）", True),
    ("validate_shape_faces.py", "形态兑现（面数对账）", True),
    ("freeze_acceptance.py", "阈值冻结 / 篡改检测 / amend 留痕", True),
    ("function_checks.py", "W3.5 功能验算（公式代入实测几何）", True),
    ("regression.py", "回归用例库（历史项目不被改坏）", True),
    ("vision_read.py", "本地 mmproj 视觉读图", True),
    ("craft_rules.py", "14 条工程规律设计合理性", True),
    ("assembly_plan.py", "W2.5 教材装配规划（接口编译+自由度审计）", True),
    ("probe_geometry.py", "W5 几何证据采集", True),
    ("check_clearance.py", "W5 间隙验证（教材 5.1.4 第一件）", True),
    ("check_scatter.py", "W5 装配散落检测（连通簇 + max_bbox 上限）", True),
    ("check_hole_alignment.py", "W5 孔对齐（教材 5.1.4 第三件）", True),
    ("w5_detection.py", "W5 检测三件套统一入口", True),
    ("check_envelope.py", "整机包络", True),
    ("workbench_decide.py", "推进裁决 + 缺陷台账（停止条件由脚本判定，同缺陷两轮升级）", True),
    ("check_wiring.py", "哑字段（schema 放行但无脚本读取）", False),
    # ── 在线自检：必须 SW 实例或真实装配体，本脚本只登记 ──
    ("validate_assembly_tree.py", "装配体身份（需要 SLDASM）", False),
    ("validate_interference.py", "干涉门禁（需要 SLDASM + 日志）", False),
    ("validate_solids.py", "实体 BREP/水密（需要零件 STEP 目录）", False),
    ("verify_mate_geometry.py", "配合构型（需要 SLDASM）", False),
    ("verify_structure.py", "结构取证对账（需要 SLDASM + STL）", False),
    ("check_dof.py", "机构能动性（需要 SLDASM）", False),
    ("probe_interference.py", "干涉明细导出（需要 SLDASM）", False),
]


def _has_selftest(script: str) -> bool:
    """判定脚本是否**真的**支持 `--selftest` 参数。

    ★ 坑（2026-11-04）：第一版只 grep "selftest" 字符串，
      `check_wiring.py` 因为文件清单里恰好含 "selftest.py" 就被误判为「有」，
      然后跑 `--selftest` 报 unrecognized arguments。
      改成同时匹配 `--selftest` 字面量，才算数。
    """
    p = os.path.join(HERE, script)
    if not os.path.isfile(p):
        return False
    try:
        with open(p, "r", encoding="utf-8") as fh:
            return "--selftest" in fh.read()
    except Exception:
        return False


def cmd_list() -> int:
    print("=" * 78)
    print("%-32s %-8s %s" % ("门禁脚本", "自检", "说明"))
    print("=" * 78)
    missing = 0
    for name, desc, offline in GATES:
        has = _has_selftest(name)
        if not has:
            missing += 1
        print("  %-30s %-8s %s" % (name, "有" if has else "缺", desc))
    print()
    print("合计 %d 个，缺自检 %d 个" % (len(GATES), missing))
    if missing:
        print("⚠️  缺自检的门禁，「能不能拦住错误」是未知的——"
              "本轮两次真实事故都出在判据有洞。")
    return 0


def run_offline() -> int:
    print("=" * 78)
    print("全门禁离线自检（每个闸都要能被已知缺陷证伪）")
    print("=" * 78)
    results = []
    for name, desc, offline in GATES:
        if not offline:
            results.append((name, "SKIP", "在线闸，需 SW/装配体，本脚本不跑"))
            continue
        if not _has_selftest(name):
            results.append((name, "MISSING", "没有 selftest"))
            continue
        p = os.path.join(HERE, name)
        try:
            r = subprocess.run([PY, p, "--selftest"],
                               capture_output=True, text=True, timeout=600)
            out = (r.stdout or "") + (r.stderr or "")
            if r.returncode == 0:
                last = [l for l in out.strip().splitlines() if l.strip()]
                results.append((name, "PASS", last[-1] if last else ""))
            else:
                tail = [l for l in out.strip().splitlines() if l.strip()][-2:]
                results.append((name, "FAIL", " | ".join(tail)))
        except subprocess.TimeoutExpired:
            results.append((name, "TIMEOUT", ">600s"))
        except Exception as exc:
            results.append((name, "ERROR", str(exc)[:60]))

    n_pass = n_fail = n_skip = n_miss = 0
    for name, st, msg in results:
        mark = {"PASS": "✅", "FAIL": "❌", "SKIP": "⏭", "MISSING": "⚠️",
                "TIMEOUT": "⏱", "ERROR": "💥"}.get(st, "?")
        print("%s %-30s %-8s %s" % (mark, name, st, msg[:70]))
        if st == "PASS":
            n_pass += 1
        elif st in ("FAIL", "TIMEOUT", "ERROR"):
            n_fail += 1
        elif st == "SKIP":
            n_skip += 1
        else:
            n_miss += 1

    print()
    print("通过 %d / 失败 %d / 跳过 %d / 缺自检 %d"
          % (n_pass, n_fail, n_skip, n_miss))
    if n_fail:
        print("ERROR SELFTEST_ALL_FAILED: 有闸的自检没通过——"
              "先修闸再谈项目结果")
        return 1
    if n_miss:
        print("WARN 仍有 %d 个闸缺自检（见 --list）" % n_miss)
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--list" in argv:
        return cmd_list()
    return run_offline()


if __name__ == "__main__":
    sys.exit(main())
