#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dof_judge.py — 机构能动性的**纯判定库**（不含任何 SolidWorks 调用）

回答一个静态检查永远答不了的问题：**这套装配到底能不能动？**

  位姿对（XFORM_OK）、配合条数对（validate_assembly_tree）、
  孔位对（verify_mate_geometry）、干涉 0 —— 四条门禁全绿，
  仍然可能是"一堆被锁死的刚性件"：配合用的是 lock，或者过定义。
  反过来也可能是"配合特征存在但根本没约束"。两者静态长得一模一样。

**为什么必须有对照组（真机踩出来的）**：
  第一版实现是"转 10° → 看谁跟着动"。结果连**固定机架**都位移 12.7mm，
  曲柄 60° 塌回 0°。拿 0° 做对照才发现：**0° 也动，而且动得一模一样**。
  即位移来自"求解器重解一次就塌到另一个合法构型"，跟给的旋转毫无关系。
  没有对照组，这个假信号会被判成 DOF_OK。

  所以调用方必须跑两遍（驱动组 + 0° 对照组），判定只用差值，噪声被减掉。

判定：
  DOF_OK              驱动件相对对照组动了，且 ≥1 个其他非固定件跟着动
  DOF_NO_TRANSMIT     驱动件动了，其他件没动        → 刚性锁死 / 配合失效
  DOF_NO_RESPONSE     驱动件相对对照组也没动        → 过定义 / 求解器拒绝
  DOF_SOLVE_UNSTABLE  同上，且对照组里固定件也在飘   → 构型本身不稳（配合欠约束）
  DOF_DRIVER_FIXED    驱动件是固定件                → 合同配置错误
  DOF_EXEC_FAILED     探针没跑起来 / 无结论（由执行器判，不在本库）

合同写法（`acceptance.dof_probe` 优先，其次 `assembly.dof_probe`）:

    acceptance:
      dof_probe:
        driver: 曲柄            # 驱动件（组件基名，不带 -1 后缀）
        angle_deg: 10           # 驱动角，默认 10
        axis: z                 # x / y / z，或 [0,0,1]
        pivot: [0, 0, 0]        # 旋转轴过的点，mm，默认原点
        tol_mm: 0.05            # 判"动了"的位移阈值，默认 0.05

用法（只有自检；执行入口是同目录的 check_dof.py）:
    python scripts/dof_judge.py --selftest

退出码：0 自检通过 / 1 自检失败
"""

from __future__ import annotations

import sys

EXIT_OK = 0
EXIT_NO_TRANSMIT = 75
EXIT_NO_RESPONSE = 76
EXIT_DRIVER_FIXED = 77
EXIT_NO_PARAM = 78
EXIT_EXEC_FAILED = 79
EXIT_DRIVE_FAILED = EXIT_NO_RESPONSE

PASS, FAIL_TRANSMIT, FAIL_UNSTABLE, FAIL_NORESP, FAIL_DRIVER = (
    "DOF_OK", "DOF_NO_TRANSMIT", "DOF_SOLVE_UNSTABLE",
    "DOF_NO_RESPONSE", "DOF_DRIVER_FIXED")

# 判定 → 退出码的唯一映射。执行器与离线夹具都走这张表，
# 避免"报告写 DOF_OK、退出码却是 76"这类静默错位。
EXIT_BY_VERDICT = {
    "DOF_OK": EXIT_OK,
    "DOF_NO_TRANSMIT": EXIT_NO_TRANSMIT,
    "DOF_NO_RESPONSE": EXIT_NO_RESPONSE,
    "DOF_SOLVE_UNSTABLE": EXIT_NO_RESPONSE,
    "DOF_DRIVER_FIXED": EXIT_DRIVER_FIXED,
}


def load_params(contract_path):
    try:
        import yaml
    except ImportError:
        return None, "需要 pyyaml"
    with open(contract_path, encoding="utf-8") as fh:
        c = yaml.safe_load(fh) or {}
    return ((c.get("acceptance") or {}).get("dof_probe")
            or (c.get("assembly") or {}).get("dof_probe")), None


def axis_index(axis):
    """'z' / [0,0,1] / [0,0,-1] → 0|1|2；认不出来返回 None。"""
    if isinstance(axis, str):
        return {"x": 0, "y": 1, "z": 2}.get(axis.strip().lower())
    if isinstance(axis, (list, tuple)) and len(axis) == 3:
        vals = [abs(float(v)) for v in axis]
        idx = vals.index(max(vals))
        return idx if max(vals) > 1e-9 else None
    return None


def _dist(a, b):
    return sum((x - y) ** 2 for x, y in zip(a, b)) ** 0.5


def judge_motion(drive, control, driver, tol, tol_deg=1.0,
                 require_transmit=True, commanded_deg=None):
    """纯判定：给定驱动组/对照组位姿快照，返回结论。

    抽成纯函数的原因：判定逻辑决定了这道门禁是"真门"还是"假门"，必须能
    离线用夹具证明**它既能给 OK 也能给 FAILED**。判定逻辑内嵌在 main() 里，
    被文件读写和子进程包着，只能靠真机跑一遍才知道对不对，
    于是"永远返回 OK"这类缺陷根本测不出来。

    ★ 响应量是**平移与转动二者取一**，不是只看平移。
    只看平移时，绕自身轴线旋转的零件（轴承内环、齿轮、带轮）平移量恒为 0，
    会被判 DOF_NO_RESPONSE —— 而它恰恰转得很自由。这是轴承用例实测踩到的：
    内环 rz 0→30、外环不动（正确），结论却是"驱动无响应"。

    ★ `require_transmit` 声明"是否要求运动传递到别的零件"。
    连杆机构要传递（不传递 = 没连上，FAIL_TRANSMIT）；
    轴承/回转副恰恰相反——内环转、外环不跟才是**正确**的，
    要求传递反而会把好装配判死。默认 True 以保持既有连杆行为。

    drive / control 结构：{"before": {名: {t:(x,y,z), rz:..., fixed:...}},
                            "after":  {...}}
    control 为 None 时退化为"驱动组自己前后对比"（不推荐，会漏掉求解坍塌）。
    """
    collapse = []
    if control:
        for comp, b in control["before"].items():
            a = control["after"].get(comp)
            if a:
                d = _dist(b["t"], a["t"])
                if d > tol:
                    collapse.append("%s 位移 %.3fmm%s"
                                    % (comp, d, "（固定件）" if b["fixed"] else ""))

    rows, driver_resp, driver_rot, others_resp = [], 0.0, 0.0, []
    for comp, d in drive["after"].items():
        ref = (control["after"].get(comp) if control
               else drive["before"].get(comp))
        if not ref:
            continue
        resp = _dist(d["t"], ref["t"])
        drot = abs(float(d.get("rz", 0.0)) - float(ref.get("rz", 0.0)))
        rows.append({"component": comp, "response_mm": round(resp, 4),
                     "response_deg": round(drot, 4),
                     "fixed": d["fixed"], "rz": round(d["rz"], 3)})
        if comp == driver or comp.startswith(driver + "-"):
            driver_resp = resp
            driver_rot = drot
        elif not d["fixed"]:
            others_resp.append((comp, resp, drot))

    # 跟动判定同样"平移或转动任一超过容差"——只数平移会漏掉纯转动的从动件
    moved_others = [c for c, r, g in others_resp if r > tol or g > tol_deg]
    max_other = max([r for _, r, _ in others_resp] or [0.0])
    max_other_deg = max([g for _, _, g in others_resp] or [0.0])

    responded = (driver_resp > tol) or (driver_rot > tol_deg)
    if not responded:
        verdict = FAIL_UNSTABLE if collapse else FAIL_NORESP
    elif require_transmit and not moved_others:
        verdict = FAIL_TRANSMIT
    else:
        verdict = PASS

    warnings = []
    if collapse:
        warnings.append("对照组 0° 就发生位移（%d 个组件）：每次重解都塌到另一个"
                        "合法构型，该构型在配合层面不稳定" % len(collapse))
    if commanded_deg and responded and driver_rot < 0.9 * abs(commanded_deg):
        warnings.append("驱动件只转到命令角 %.1f° 的 %.0f%%（实测 %.3f°）："
                        "配合可能限制了转动，未完全到位"
                        % (abs(commanded_deg),
                           100.0 * driver_rot / abs(commanded_deg), driver_rot))
    if not require_transmit:
        warnings.append("本用例声明 require_transmit=false：驱动件自由转动、"
                        "其余件不跟动是**预期**结果（回转副/轴承工况）")

    return {
        "verdict": verdict,
        "rows": rows,
        "driver_response_mm": round(driver_resp, 4),
        "driver_response_deg": round(driver_rot, 4),
        "commanded_deg": commanded_deg,
        "require_transmit": bool(require_transmit),
        "mode": "transmit" if moved_others else "independent",
        "moved_others": moved_others,
        "max_other_mm": round(max_other, 4),
        "max_other_deg": round(max_other_deg, 4),
        "collapse": collapse,
        "warnings": warnings,
    }


def _snap(entries):
    """夹具辅助：{name: (tx,ty,tz, rz, fixed)} → 快照形状。"""
    return {n: {"t": (e[0], e[1], e[2]), "rz": e[3], "fixed": e[4]}
            for n, e in entries.items()}


def selftest(verbose=True):
    """离线证明判定逻辑「该放行时放行、该拦截时拦截」。

    真机跑一次探针要开 SW、十几分钟起步，而判定分支有五种结论；
    只靠真机永远覆盖不全，最后必然是"某几个分支从没被触发过"。
    这里用合成快照把五条分支全打一遍——它测的是**判定**，不是 SW。
    """
    tol = 0.5
    # 基准构型：曲柄驱动，连杆/摇杆跟动，机架固定
    base = {"机架-1": (0, 0, 0, 0, True),
            "曲柄-1": (10, 17.321, 8, 60, False),
            "连杆-1": (20, 34.641, 8, 0, False),
            "摇杆-1": (40, 20, 8, 0, False)}

    # 每条用例：(标题, drive, control, 驱动件基名, 期望结论, 额外判定参数)
    cases = []

    # --- 1. 正常铰链：驱动动了，别人跟着动，0° 对照组纹丝不动 ---
    drive = {"before": _snap(base),
             "after": _snap(dict(base,
                                 **{"曲柄-1": (0, 20, 8, 0, False),
                                    "连杆-1": (19, 32.5, 8, -30, False),
                                    "摇杆-1": (39.5, 21.2, 8, 12, False)}))}
    control = {"before": _snap(base), "after": _snap(base)}
    cases.append(("正常铰链 → 放行", drive, control, "曲柄", "DOF_OK", {}))

    # --- 2. 锁死：驱动动了，其他非固定件一动不动 ---
    drive = {"before": _snap(base),
             "after": _snap(dict(base, **{"曲柄-1": (0, 20, 8, 0, False)}))}
    control = {"before": _snap(base), "after": _snap(base)}
    cases.append(("刚性锁死 → 拦截", drive, control, "曲柄", "DOF_NO_TRANSMIT", {}))

    # --- 3. 求解坍塌：驱动没动，但 0° 对照组自己就在飘 ---
    drift = dict(base, **{"连杆-1": (20, 30.0, 8, 0, False)})
    drive = {"before": _snap(base), "after": _snap(base)}
    control = {"before": _snap(base), "after": _snap(drift)}
    cases.append(("欠约束坍塌 → 拦截", drive, control, "曲柄", "DOF_SOLVE_UNSTABLE", {}))

    # --- 4. 驱动无响应：驱动没动，对照组也干净 ---
    drive = {"before": _snap(base), "after": _snap(base)}
    control = {"before": _snap(base), "after": _snap(base)}
    cases.append(("驱动无响应 → 拦截", drive, control, "曲柄", "DOF_NO_RESPONSE", {}))

    # --- 5. 只有固定件"动"了：不算跟动，仍须拦截 ---
    drive = {"before": _snap(base),
             "after": _snap(dict(base,
                                 **{"曲柄-1": (0, 20, 8, 0, False),
                                    "机架-1": (0, 0, 0, 0, True)}))}
    control = {"before": _snap(base), "after": _snap(base)}
    cases.append(("固定件位移不算跟动 → 拦截", drive, control, "曲柄",
                  "DOF_NO_TRANSMIT", {}))

    # --- 6. 轴承/回转副：驱动件**纯转动**（平移为 0），外环不跟动 ---
    # 只算平移时会判 DOF_NO_RESPONSE（真机实测踩到）。声明 require_transmit=false
    # 后这才是正确结果：内环自由转、外环不跟。
    brg = {"轴承外环-1": (0, 0, 0, 0, True), "轴承内环-1": (0, 0, 0, 0, False)}
    drive = {"before": _snap(brg),
             "after": _snap(dict(brg, **{"轴承内环-1": (0, 0, 0, 30, False)}))}
    control = {"before": _snap(brg), "after": _snap(brg)}
    cases.append(("轴承内环纯转动（不要求传递）→ 放行", drive, control, "轴承内环",
                  "DOF_OK", {"require_transmit": False}))

    # --- 7. 同一份数据，但本用例**要求传递** → 必须拦截 ---
    # 这条是开关的负向对照：没有它，"改成 false 就放行"就是一根永远开门的撬棍。
    cases.append(("轴承内环纯转动（要求传递）→ 拦截", drive, control, "轴承内环",
                  "DOF_NO_TRANSMIT", {"require_transmit": True}))

    # --- 8. 转不动：命令 30° 结果 0°，且不要求传递 → 仍须拦截 ---
    drive0 = {"before": _snap(brg), "after": _snap(brg)}
    cases.append(("回转副转不动（不要求传递）→ 拦截", drive0, control, "轴承内环",
                  "DOF_NO_RESPONSE", {"require_transmit": False}))

    ok = True
    if verbose:
        print("DOF 判定逻辑离线夹具")
        print("-" * 60)
    for title, d, c, drv, expect, kw in cases:
        got = judge_motion(d, c, drv, tol, **kw)
        good = got["verdict"] == expect
        ok = ok and good
        if verbose:
            print("  %s %-26s 期望=%-18s 实得=%s (驱动 %.3fmm, 跟动 %d)"
                  % ("✓" if good else "✗", title, expect, got["verdict"],
                     got["driver_response_mm"], len(got["moved_others"])))

    # 结论覆盖度自检：分支必须都被打到，且不能全是同一个值
    seen = {judge_motion(d, c, drv, tol, **kw)["verdict"]
            for _, d, c, drv, _, kw in cases}
    if len(seen) < 4:
        ok = False
        if verbose:
            print("  ✗ 覆盖不足：只触发了 %d 种结论 %s" % (len(seen), sorted(seen)))
    if verbose:
        print("-" * 60)
        print("DOF_JUDGE_SELFTEST_OK" if ok else "DOF_JUDGE_SELFTEST_FAILED")
    return 0 if ok else 1


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if "--selftest" in argv:
        return selftest()
    sys.stderr.write("用法: dof_judge.py --selftest\n"
                     "（本文件是纯判定库；执行入口是 scripts/check_dof.py）\n")
    return 1


if __name__ == "__main__":
    sys.exit(main())
