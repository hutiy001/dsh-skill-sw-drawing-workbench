#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""interference_control.py — 干涉检测器的阳性 / 阴性对照

问题
====

七道门禁里，干涉是最容易被"空转通过"的一道：探针跑完，`count=0`，
门禁判绿。但这个 0 有两种完全不同的含义：

    (a) 装配真的没有干涉；
    (b) 检测器根本没在检测（管理器为 None、轻量化未解析、COM 方法空转、
        或者我们拿错了对象）。

两者在证据上长得一模一样。workbench 的 `detector_may_be_dead` 只能抓到
「探针压根没落盘」，抓不到「落盘了但检测器是死的」。日志、探针自检
（用假 COM 验解析）也都抓不到 —— 它们只证明代码能跑，不证明 SW 会报。

做法
====

用同一个 `probe_interference.detect()`（不另写一套检测逻辑，否则证明不了
探针自身），在临时装配里造两个**已知答案**的工况：

    CASE_OVERLAP  —— 两个实例摆在同一位置，体积必然重叠 → 必须报 > 0
    CASE_SEPARATE —— 第二个移到远处，必然不接触       → 必须报 == 0

判定：

    ALIVE         两个工况都对 → 检测器可信，此时的 count=0 才有意义
    DEAD          OVERLAP 报 0  → 检测器空转，任何"零干涉"绿都是废的
    OVERREACTIVE  SEPARATE 报 >0 → 检测器乱报，绿没意义（红倒是可信）
    INCONCLUSIVE  建不出工况 / COM 异常 → 没测到，不许当成通过

这个对照**必须有失败态**，否则它和「永远输出的全部连接 OK」没有区别。
`--selftest` 用假观测证明分类器能给出 DEAD / OVERREACTIVE，不需要真机。

用法
----

    python scripts/interference_control.py --part <某个.SLDPRT> [--offset 1000]
    python scripts/interference_control.py --part <...> --report <out.json>
    python scripts/interference_control.py --selftest

退出码:
    0   ALIVE
    118 DEAD（检测器空转）
    119 OVERREACTIVE（检测器乱报）
    120 INCONCLUSIVE（没测成）

注意：本脚本**会打开 SolidWorks 新建一个临时装配体**，不会保存它。
真机是单实例资源，不要在别人跑装配的时候并发调它。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from logio import EXIT_CLI_USAGE

EXIT_OK = 0
EXIT_DEAD = 118
EXIT_OVERREACTIVE = 119
EXIT_INCONCLUSIVE = 120

EXIT_BY_VERDICT = {0: EXIT_OK}
ALIVE = "ALIVE"
DEAD = "DEAD"
OVERREACTIVE = "OVERREACTIVE"
INCONCLUSIVE = "INCONCLUSIVE"


def classify(overlap_count, separate_count):
    """把两个工况的观测映射成结论。纯函数，可离线自检。

    顺序不能反：重叠工况报 0 已经足以判 DEAD（检测器没在工作），
    此时分离工况跑没跑成都救不回来 —— 先判它，才不会把 DEAD 说成 INCONCLUSIVE
    而放过去。
    """
    if overlap_count is None:
        return INCONCLUSIVE, "重叠工况没跑成，没测到任何东西"
    if overlap_count <= 0:
        return DEAD, ("必然重叠的两个实例报 count=%d —— 检测器没有在工作，"
                      "此时任何「零干涉」的绿都不能采信" % overlap_count)
    if separate_count is None:
        return INCONCLUSIVE, ("重叠工况拿到 %d，但分离工况没跑成，"
                              "无法排除「检测器见什么都报干涉」" % overlap_count)
    if separate_count > 0:
        return OVERREACTIVE, ("分离到远处的两个实例报 count=%d —— 检测器乱报，"
                              "绿不可信" % separate_count)
    return ALIVE, ("重叠工况 count=%d、分离工况 count=0，检测器在这一次真实响应"
                   % overlap_count)


def run_case(sw, N, P, part_path, offset_mm, template=None):
    """建一个临时装配，摆两个实例，跑一次 detect。返回 count 或抛异常。"""
    doc, asm = N.new_assembly(sw, template)
    comp1, route1 = N.add_component(sw, asm, doc, part_path, log=P.log,
                                    label="ctrl-1")
    if comp1 is None:
        raise RuntimeError("插入第一个实例失败（route=%s）" % route1)
    N.set_placement(sw, comp1, N.matrix16((0, 0, 0), (0, 0, 0)), asm=asm, log=P.log)
    comp2, route2 = N.add_component(sw, asm, doc, part_path, log=P.log,
                                    label="ctrl-2")
    if comp2 is None:
        raise RuntimeError("插入第二个实例失败（route=%s）" % route2)
    N.set_placement(sw, comp2, N.matrix16((0, 0, 0), (offset_mm, 0, 0)),
                    asm=asm, log=P.log)
    N.resolve_lightweight(doc)

    mgr = asm.InterferenceDetectionManager
    if mgr is None:
        raise RuntimeError("InterferenceDetectionManager 为 None")
    try:
        res = P.detect(mgr, treat_coincidence=False, log=P.log)
    finally:
        try:
            mgr.Done()
        except Exception:
            pass
    try:
        sw.CloseDoc(N.doc_title(doc))
    except Exception:
        pass
    return res.get("count")


def run(part_path, offset_mm, report_path, template=None):
    import sw_native as N
    import probe_interference as P

    if not os.path.isfile(part_path):
        print("FATAL 零件不存在：%s" % part_path)
        return EXIT_INCONCLUSIVE

    print("=" * 74)
    print("干涉检测器对照：%s" % part_path)
    print("=" * 74)

    try:
        sw, how = N.connect()
    except Exception as exc:
        print("FATAL 连不上 SolidWorks：%s" % exc)
        return EXIT_INCONCLUSIVE
    print("CONNECTED how=%s" % how)

    cases = {}
    try:
        cases["overlap"] = {
            "offset_mm": 0,
            "count": run_case(sw, N, P, part_path, 0, template),
        }
    except Exception as exc:
        print("CASE_OVERLAP_ERR %s" % exc)
        cases["overlap"] = {"offset_mm": 0, "count": None, "error": str(exc)}

    if cases["overlap"].get("count") is None:
        # 重叠工况都建不起来，后面那个没有意义（而且会掩盖 DEAD）
        cases["separate"] = {"offset_mm": offset_mm, "count": None,
                             "error": "重叠工况未建立，跳过"}
    else:
        try:
            cases["separate"] = {
                "offset_mm": offset_mm,
                "count": run_case(sw, N, P, part_path, offset_mm, template),
            }
        except Exception as exc:
            print("CASE_SEPARATE_ERR %s" % exc)
            cases["separate"] = {"offset_mm": offset_mm, "count": None,
                                 "error": str(exc)}

    verdict, why = classify(cases["overlap"].get("count"),
                            cases["separate"].get("count"))
    print("\n重叠工况 count=%s" % cases["overlap"].get("count"))
    print("分离工况 count=%s" % cases["separate"].get("count"))
    print("结论：%s —— %s" % (verdict, why))

    if report_path:
        os.makedirs(os.path.dirname(os.path.abspath(report_path)) or ".", exist_ok=True)
        with open(report_path, "w", encoding="utf-8") as fh:
            json.dump({"verdict": verdict, "reason": why, "part": part_path,
                       "offset_mm": offset_mm, "cases": cases,
                       "probe": "probe_interference.detect"},
                      fh, ensure_ascii=False, indent=2)
        print("报告: %s" % report_path)

    if verdict == DEAD:
        return EXIT_DEAD
    if verdict == OVERREACTIVE:
        return EXIT_OVERREACTIVE
    if verdict == INCONCLUSIVE:
        return EXIT_INCONCLUSIVE
    return EXIT_OK


# ---------------------------------------------------------------------------
def selftest():
    """离线验分类器：它必须能给出 DEAD / OVERREACTIVE，不能只会说 ALIVE。"""
    res = []

    def case(label, cond, extra=""):
        res.append((label, bool(cond), extra))

    v, _ = classify(3, 0)
    case("正向：重叠有干涉 + 分离无干涉 → ALIVE", v == ALIVE, v)

    v, why = classify(0, 0)
    case("负向：重叠报 0 → DEAD（检测器空转必须被抓出来）", v == DEAD, v)
    case("负向：DEAD 的理由要指出「零干涉的绿不能采信」", "不能采信" in why, why)

    v, _ = classify(3, 2)
    case("负向：分离仍报干涉 → OVERREACTIVE", v == OVERREACTIVE, v)

    v, _ = classify(None, 0)
    case("负向：重叠工况没跑成 → INCONCLUSIVE（不得当成通过）",
         v == INCONCLUSIVE, v)
    v, _ = classify(0, None)
    case("负向：分离工况没跑成但重叠为 0 → DEAD（0 已经是问题）", v == DEAD, v)

    # ALIVE 才有资格让「零干涉」的绿成立；其余三种都必须有非零退出码
    case("退出码：只有 ALIVE 映射到 0",
         EXIT_BY_VERDICT.get(0) == 0 and EXIT_DEAD != 0
         and EXIT_OVERREACTIVE != 0 and EXIT_INCONCLUSIVE != 0, "")

    for label, ok, extra in res:
        print("  %s %s%s" % ("PASS" if ok else "FAIL", label,
                             ("  [%s]" % extra) if extra and not ok else ""))
    bad = [r for r in res if not r[1]]
    print("\n%d/%d 通过" % (len(res) - len(bad), len(res)))
    if bad:
        print("INTERFERENCE_CONTROL_SELFTEST_FAILED %d 项" % len(bad))
        return False
    print("INTERFERENCE_CONTROL_SELFTEST_OK")
    return True


def main(argv=None):
    ap = argparse.ArgumentParser(description="干涉检测器阳性/阴性对照")
    ap.add_argument("--part", default="", help="用来做对照的 .SLDPRT")
    ap.add_argument("--offset", type=float, default=1000.0,
                    help="分离工况的平移量 mm，默认 1000（远大于常见件尺寸）")
    ap.add_argument("--template", default="", help="装配体模板路径，默认自动探测")
    ap.add_argument("--report", default="", help="对照报告落盘路径")
    ap.add_argument("--selftest", action="store_true", help="离线自检分类器")
    args = ap.parse_args(argv)

    if args.selftest:
        return EXIT_OK if selftest() else EXIT_INCONCLUSIVE
    if not args.part:
        sys.stderr.write("需要 --part <某个.SLDPRT>（或 --selftest）\n")
        return EXIT_CLI_USAGE
    return run(args.part, args.offset, args.report, args.template or None)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
