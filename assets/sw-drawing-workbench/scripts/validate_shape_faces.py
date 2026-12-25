#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""validate_shape_faces.py — 形态兑现闸（W5 门禁 6，v1.8.3.7）

解决：合同里 `shape_source.derived_from` 是一段散文，写「六棱柱」而
make_parts.py 里实际是 `Cylinder` 光圆柱，全部门禁照样绿灯——因为
**没有任何环节回读几何**。文案与实物可以永远不一致。

做法：把「形状长什么样」降维成一个可被证伪的数字 `min_faces`
（合同层由 validate_contract.py 强制声明），本脚本在 W5 用零件 STEP
的实测面数对账。差别是实打实的：

    光圆柱      3 面   ← 合同写「六棱柱」时的实际产物
    方块        6 面
    六棱柱+内孔+倒角  21 面

尺寸和 bbox 分不出这三者（对角 5.77 与对边 5.0 都在容差内），面数一眼看穿。

用法:
    python scripts/validate_shape_faces.py <cad_job.yaml> --parts-dir <零件目录>
           [--report <out.json>] [--tol 0]

退出码:
    0   全部兑现（实测面数 >= 合同 min_faces）
    124 有零件的实测面数少于合同承诺（CONTRACT_SHAPE_UNDELIVERED）
    38  输入缺失（合同/零件目录不可用）
"""
from __future__ import annotations

import glob
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import geom_measure as G  # noqa: E402

EXIT_OK = 0
EXIT_UNDELIVERED = 124
EXIT_INPUT = 38


def _load_yaml(path):
    try:
        import yaml
        with open(path, "r", encoding="utf-8") as fh:
            return yaml.safe_load(fh) or {}
    except Exception:
        return None


def _basename_key(name: str) -> str:
    """`支撑柱_1` / `支撑柱 #2` 与 `支撑柱` 视为同一基名（与闸 123 的归并口径一致）。

    合同里多实例常写成一个 component + quantity，也可能是 支撑柱_1.._4 四行；
    STEP 只出一个文件。归并后才能对上。
    """
    s = str(name or "").strip()
    for sep in ("_", "#", " "):
        if sep in s:
            head, tail = s.rsplit(sep, 1)
            if head and tail.isdigit():
                return head
    return s


def _index_parts(parts_dir: str) -> dict:
    """文件名(小写基名) -> 绝对路径。STEP/STP 都收。"""
    out = {}
    for ext in ("*.STEP", "*.STP", "*.step", "*.stp"):
        for p in glob.glob(os.path.join(parts_dir, ext)):
            if p.upper().endswith(".PREV"):
                continue
            stem = os.path.splitext(os.path.basename(p))[0]
            out.setdefault(stem.lower(), p)
    return out


def selftest() -> int:
    """正反用例（v1.14.0，2026-11-04）。

    背景：15 个门禁脚本原先只有 5 个有 selftest。没有自检 ⇒ 判据有效性未知。
    本轮已实测到两个门禁的判据本身写错（闸 126 拿 min(gaps) 判漏掉 423mm 断口；
    配方闸从不检查组件引用），所以每个闸都要能被「已知缺陷」证伪。

    本自检现造两个 STEP（圆柱 / 带孔圆柱），验证：
      · 承诺 <= 实测   → 通过
      · 承诺 >  实测   → 必须报 undelivered（模拟「合同写六棱柱，实际画圆柱」）
      · 不承诺 min_faces → 必须报 no_claim（不能静默放行）
      · 零件文件缺失   → 必须报 no_file
    """
    ok = True
    import tempfile
    try:
        from build123d import Cylinder, Align, export_step
    except Exception as exc:
        sys.stderr.write("ERROR 依赖缺失（build123d）: %s\n" % exc)
        return EXIT_INPUT

    tmp = tempfile.mkdtemp(prefix="shape_faces_selftest_")
    parts_dir = os.path.join(tmp, "parts")
    os.makedirs(parts_dir, exist_ok=True)

    cyl = Cylinder(10, 30, align=(Align.CENTER, Align.CENTER, Align.MIN))
    export_step(cyl, os.path.join(parts_dir, "简单件.STEP"))
    tube = (Cylinder(10, 30, align=(Align.CENTER, Align.CENTER, Align.MIN))
            - Cylinder(5, 30, align=(Align.CENTER, Align.CENTER, Align.MIN)))
    export_step(tube, os.path.join(parts_dir, "复杂件.STEP"))

    actual_simple, err1 = G.part_face_count(os.path.join(parts_dir, "简单件.STEP"))
    actual_complex, err2 = G.part_face_count(os.path.join(parts_dir, "复杂件.STEP"))
    if err1 or err2:
        sys.stderr.write("  selftest 前置失败：STEP 面数读不出来 %s %s\n" % (err1, err2))
        return 1

    def _run(comps, tol=0):
        parts = _index_parts(parts_dir)
        checked, undelivered, no_file, unreadable, no_claim = [], [], [], [], []
        for c in comps:
            name = str(c.get("name") or "").strip()
            sh = c.get("shape_source") or {}
            if str(sh.get("kind") or "") != "derived_geometry":
                continue
            mf = sh.get("min_faces")
            if mf is None:
                no_claim.append(name)
                continue
            try:
                claimed = int(str(mf).strip())
            except (TypeError, ValueError):
                no_claim.append(name)
                continue
            path = parts.get(_basename_key(name).lower())
            if not path:
                no_file.append(name)
                continue
            actual, err = G.part_face_count(path)
            if err:
                unreadable.append(name)
                continue
            checked.append({"part": name, "claimed": claimed, "actual": actual})
            if actual + tol < claimed:
                undelivered.append(name)
        return {"checked": checked, "undelivered": undelivered,
                "no_file": no_file, "unreadable": unreadable, "no_claim": no_claim}

    r = _run([{"name": "简单件",
               "shape_source": {"kind": "derived_geometry",
                                "min_faces": max(1, actual_simple)}}])
    if r["undelivered"]:
        sys.stderr.write("  selftest 正例失败：承诺=实测却被判未兑现\n")
        ok = False

    r = _run([{"name": "简单件",
               "shape_source": {"kind": "derived_geometry",
                                "min_faces": actual_simple + 20}}])
    if not r["undelivered"]:
        sys.stderr.write("  selftest 反例1失败：承诺 %d 面而实测 %d 面，没被判未兑现\n"
                         % (actual_simple + 20, actual_simple))
        ok = False

    r = _run([{"name": "简单件", "shape_source": {"kind": "derived_geometry"}}])
    if not r["no_claim"]:
        sys.stderr.write("  selftest 反例2失败：未承诺 min_faces 却静默放行\n")
        ok = False

    r = _run([{"name": "不存在的件",
               "shape_source": {"kind": "derived_geometry", "min_faces": 4}}])
    if not r["no_file"]:
        sys.stderr.write("  selftest 反例3失败：零件文件缺失没被检出\n")
        ok = False

    if ok:
        sys.stdout.write("SHAPE_FACES_SELFTEST_OK (1 正例 + 3 反例；"
                         "圆柱 %d 面 / 带孔圆柱 %d 面)\n"
                         % (actual_simple, actual_complex))
        return EXIT_OK
    sys.stdout.write("SHAPE_FACES_SELFTEST_FAILED\n")
    return 1


def main(argv):
    if argv and "--selftest" in argv:
        return selftest()
    if not argv:
        sys.stderr.write("用法: validate_shape_faces.py <cad_job.yaml> --parts-dir <目录> "
                         "[--report <out.json>] [--tol N]\n"
                         "      validate_shape_faces.py --selftest\n")
        return EXIT_INPUT
    contract_path = argv[0]
    parts_dir = None
    report = None
    tol = 0
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == "--parts-dir" and i + 1 < len(argv):
            parts_dir = argv[i + 1]; i += 2
        elif a == "--report" and i + 1 < len(argv):
            report = argv[i + 1]; i += 2
        elif a == "--tol" and i + 1 < len(argv):
            try:
                tol = int(argv[i + 1])
            except ValueError:
                sys.stderr.write("--tol 必须是整数\n"); return EXIT_INPUT
            i += 2
        else:
            sys.stderr.write("未知参数: %s\n" % a); return EXIT_INPUT

    contract = _load_yaml(contract_path)
    if contract is None:
        sys.stderr.write("ERROR 合同读不出来: %s\n" % contract_path); return EXIT_INPUT
    if not parts_dir or not os.path.isdir(parts_dir):
        sys.stderr.write("ERROR 零件目录不存在: %s\n" % parts_dir); return EXIT_INPUT

    ev = contract.get("evidence") or {}
    if isinstance(ev, dict) and ev.get("status") == "waived":
        sys.stdout.write("SKIP 合同 evidence.status=waived（教学夹具豁免形态兑现）\n")
        return EXIT_OK

    parts = _index_parts(parts_dir)
    comps = [c for c in ((contract.get("assembly") or {}).get("components") or [])
             if isinstance(c, dict)]

    checked, undelivered, no_file, unreadable, no_claim = [], [], [], [], []
    for c in comps:
        name = str(c.get("name") or "").strip()
        sh = c.get("shape_source")
        if not isinstance(sh, dict):
            continue
        k = str(sh.get("kind") or "").strip()
        if k != "derived_geometry":
            continue
        mf = sh.get("min_faces")
        if mf is None or (isinstance(mf, str) and not mf.strip()):
            # 合同层会报（121），这里再兜一次：没承诺就无法对账
            no_claim.append(name)
            continue
        try:
            claimed = int(str(mf).strip())
        except (TypeError, ValueError):
            no_claim.append("%s(min_faces=%r 非整数)" % (name, mf))
            continue

        key = _basename_key(name).lower()
        path = parts.get(key) or parts.get(name.lower())
        if not path:
            no_file.append(name)
            continue
        actual, err = G.part_face_count(path)
        if err:
            unreadable.append("%s -> %s" % (name, err))
            continue
        rec = {"part": name, "file": os.path.basename(path),
               "claimed_min_faces": claimed, "actual_faces": actual}
        checked.append(rec)
        if actual + tol < claimed:
            undelivered.append(rec)

    payload = {
        "status": "PASSED" if not (undelivered or no_file or unreadable or no_claim)
                  else "FAILED",
        "checked": len(checked),
        "undelivered": undelivered,
        "missing_step": no_file,
        "unreadable": unreadable,
        "no_min_faces": no_claim,
        "tol": tol,
        "detail": checked,
    }
    if report:
        d = os.path.dirname(os.path.abspath(report))
        if d:
            os.makedirs(d, exist_ok=True)
        with open(report, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)

    if not (undelivered or no_file or unreadable or no_claim):
        sys.stdout.write(
            "SHAPE_FACES_OK  已核对 %d 件 derived_geometry 零件，实测面数均 >= 合同承诺\n"
            % len(checked))
        for r in checked:
            sys.stdout.write("  %-16s %-22s 承诺>=%-3d 实测 %d\n"
                             % (r["part"], r["file"], r["claimed_min_faces"],
                                r["actual_faces"]))
        return EXIT_OK

    sys.stderr.write("CONTRACT_SHAPE_UNDELIVERED(124) 形态未兑现：\n")
    for r in undelivered:
        sys.stderr.write(
            "  - %s: 合同承诺至少 %d 面，实测只有 %d 面（%s）\n"
            % (r["part"], r["claimed_min_faces"], r["actual_faces"], r["file"]))
    for n in no_file:
        sys.stderr.write("  - %s: 零件目录里找不到对应 STEP（无法对账，不能当通过）\n" % n)
    for n in unreadable:
        sys.stderr.write("  - %s: STEP 读不出面数\n" % n)
    for n in no_claim:
        sys.stderr.write("  - %s: derived_geometry 没声明 min_faces（无承诺即无法对账）\n" % n)
    sys.stderr.write(
        "\n  面数是最便宜的回读标尺：光圆柱 3 面 / 方块 6 面 / 六棱柱带内孔倒角 21 面。\n"
        "  尺寸与 bbox 分不出这三者（对角 5.77 与对边 5.0 都在容差内），面数一眼看穿。\n"
        "  回退：要么改几何去兑现承诺，要么把合同改成实际形态——但不许两边都不动。\n")
    return EXIT_UNDELIVERED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
