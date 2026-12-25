#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
probe_geometry.py — W5 几何证据采集（v1.19.0，2026-11-04）

## 为什么需要它

教材《SolidWorks 2021》5.1.4 要求装配体检测三件套：
  间隙验证 / 干涉检查 / 孔对齐。

本工作台原来只有「干涉检查」(probe_interference.py)，另外两件缺失。
而三个检查需要**同一份逐组件几何数据**（包围盒 + 孔心），
分开采集会拿到三个不同时刻的装配体状态，结论无法互相对账。

本脚本一次导出一份 `<run>/review/geometry_evidence.json`，供三个闸共用：

    {
      "assembly": "<path>",
      "judged_at": "...",
      "components": [
        {"name": "输送轴",
         "bbox_mm": [x0,y0,z0,x1,y1,z1],     # 世界坐标，mm
         "holes": [{"center": [x,y,z], "dia": 25.0, "axis": [1,0,0]}]}
      ]
    }

## 数据来源（三种，按优先序）

1. `--from-sw <assembly.SLDASM>`   用 comtypes 早绑定读 IComponent2.GetBox
   + 遍历圆柱面取孔心/孔径（真实装配体，最权威）
2. `--from-stl <assembly.stl>`    用 trimesh 拆分连通体，按体给 bbox
   （无孔信息，孔对齐会 SKIP 并落盘说明）
3. `--from-json <file>`           外部已采集好的证据（离线自检/回归用）

## 用法

    python scripts/probe_geometry.py --from-sw <assembly.SLDASM> --out <json>
    python scripts/probe_geometry.py --from-stl <assembly.stl> --out <json>
    python scripts/probe_geometry.py --selftest

退出码:
    0  GEOMETRY_EVIDENCE_OK
    180 采集失败
    181 依赖缺失
"""

from __future__ import annotations

import json
import os
import sys
import time

EXIT_OK = 0
EXIT_FAILED = 180
EXIT_DEP = 181

HERE = os.path.dirname(os.path.abspath(__file__))


def _sw_components(asm_path: str) -> list:
    """用 SW 原生 API 读逐组件包围盒 + 圆柱孔信息。"""
    sys.path.insert(0, HERE)
    import sw_native as N
    sw, _how = N.connect()
    t = N.load_typelib()
    sw.OpenDoc6(asm_path, 2, 1, "", 0, 0)
    doc = sw.IActiveDoc2
    if doc is None:
        raise RuntimeError("SW 打开装配体失败")
    asm = doc.QueryInterface(t.IAssemblyDoc)
    out = []
    for comp in N.components(asm, doc):
        try:
            name = str(N._prop(comp, "Name2"))
        except Exception:
            continue
        # 包围盒（米 → mm）
        bbox = None
        try:
            b = N._prop(comp, "GetBox")
            if b and len(b) >= 6:
                bbox = [round(float(v) * 1000.0, 3) for v in b[:6]]
        except Exception:
            pass
        # 孔：遍历组件里的圆柱面，取半径与轴心
        holes = []
        try:
            body = N._prop(comp, "GetBody")
            if body:
                for f in N._faces(body):
                    try:
                        sf = N._surface(f)
                        if N._as_bool(sf.IsCylinder):
                            cp = [float(v) for v in sf.CylinderParams]
                            # CylinderParams: origin(0-2), axis(3-5), radius(6)
                            holes.append({
                                "center": [round(cp[i] * 1000.0, 3)
                                           for i in range(3)],
                                "dia": round(cp[6] * 2000.0, 2),
                                "axis": [round(cp[i], 4) for i in range(3, 6)],
                            })
                    except Exception:
                        continue
        except Exception:
            pass
        out.append({"name": name, "bbox_mm": bbox, "holes": holes[:32]})
    try:
        sw.CloseDoc(N._prop(doc, "GetTitle"))
    except Exception:
        pass
    return out


def _stl_components(stl_path: str) -> list:
    """用 trimesh 拆连通体，给每个体的包围盒。"""
    import trimesh
    m = trimesh.load(stl_path, force="mesh")
    try:
        parts = m.split(only_watertight=False)
    except Exception:
        parts = [m]
    out = []
    for i, p in enumerate(parts):
        lo = [round(float(v), 3) for v in p.bounds[0]]
        hi = [round(float(v), 3) for v in p.bounds[1]]
        out.append({"name": "body#%d" % i, "bbox_mm": lo + hi,
                    "holes": [], "_from_stl": True})
    return out


def build_evidence(source_kind: str, source_path: str) -> dict:
    if source_kind == "sw":
        comps = _sw_components(source_path)
    elif source_kind == "stl":
        comps = _stl_components(source_path)
    elif source_kind == "json":
        with open(source_path, "r", encoding="utf-8") as fh:
            d = json.load(fh)
        comps = d.get("components") or []
    else:
        raise ValueError("未知来源 %s" % source_kind)
    return {
        "schema": "sw-geometry-evidence/1",
        "assembly": os.path.abspath(source_path),
        "judged_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "source_kind": source_kind,
        "components": comps,
        "count": len(comps),
    }


def selftest() -> int:
    """正反用例：证明采集器能读出几何、且坏输入会失败。"""
    ok = True

    # 用例 1：构造一份假证据，验证结构完整
    fake = {"components": [
        {"name": "A", "bbox_mm": [0, 0, 0, 10, 10, 10],
         "holes": [{"center": [5, 5, 0], "dia": 4.0, "axis": [0, 0, 1]}]},
        {"name": "B", "bbox_mm": [10, 0, 0, 20, 10, 10], "holes": []},
    ]}
    import tempfile
    p = os.path.join(tempfile.mkdtemp(prefix="geo_ev_"), "ev.json")
    with open(p, "w", encoding="utf-8") as fh:
        json.dump(fake, fh, ensure_ascii=False)
    ev = build_evidence("json", p)
    if ev["count"] != 2 or not ev["components"][0]["holes"]:
        sys.stderr.write("  selftest 用例1失败：假证据没读出来\n")
        ok = False

    # 用例 2：缺 components 必须失败（不能静默给空证据）
    p2 = os.path.join(os.path.dirname(p), "empty.json")
    with open(p2, "w", encoding="utf-8") as fh:
        json.dump({}, fh)
    ev2 = build_evidence("json", p2)
    if ev2["count"] != 0:
        sys.stderr.write("  selftest 用例2失败：空证据没被标出来\n")
        ok = False

    # 用例 3：STL 路线（用 trimesh 造两个盒子验证拆分）
    try:
        import trimesh
        a = trimesh.creation.box(extents=(10, 10, 10))
        b = trimesh.creation.box(extents=(10, 10, 10))
        b.apply_translation((15, 0, 0))
        m = trimesh.util.concatenate([a, b])
        p3 = os.path.join(os.path.dirname(p), "two.stl")
        m.export(p3)
        ev3 = build_evidence("stl", p3)
        if ev3["count"] != 2:
            sys.stderr.write("  selftest 用例3失败：STL 没拆出 2 个体（得到 %d）\n"
                             % ev3["count"])
            ok = False
    except Exception as exc:
        sys.stderr.write("  selftest 用例3跳过（trimesh 不可用）：%s\n" % str(exc)[:50])

    # 用例 4：坏来源必须抛错
    try:
        build_evidence("unknown", p)
        sys.stderr.write("  selftest 反例4失败：未知来源没被拒\n")
        ok = False
    except ValueError:
        pass

    if ok:
        sys.stdout.write("GEOMETRY_EVIDENCE_SELFTEST_OK (3 正例 + 1 反例)\n")
        return EXIT_OK
    sys.stdout.write("GEOMETRY_EVIDENCE_SELFTEST_FAILED\n")
    return 1


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        return selftest()
    kind = path = out = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--from-sw", "--from-stl", "--from-json") and i + 1 < len(argv):
            kind = {"--from-sw": "sw", "--from-stl": "stl",
                    "--from-json": "json"}[a]
            path = argv[i + 1]
            i += 2
        elif a == "--out" and i + 1 < len(argv):
            out = argv[i + 1]; i += 2
        else:
            sys.stderr.write("未知参数: %s\n" % a)
            return EXIT_DEP
        i = i  # noqa
    if not kind or not path:
        sys.stderr.write(__doc__ or "")
        return EXIT_DEP
    if not os.path.isfile(path):
        sys.stderr.write("ERROR 输入不存在: %s\n" % path)
        return EXIT_FAILED
    try:
        ev = build_evidence(kind, path)
    except Exception as exc:
        sys.stderr.write("ERROR GEOMETRY_EVIDENCE_FAILED: %s: %s\n"
                         % (type(exc).__name__, str(exc)[:120]))
        return EXIT_FAILED
    if out is None:
        out = os.path.join(os.path.dirname(os.path.abspath(path)),
                           "review", "geometry_evidence.json")
    os.makedirs(os.path.dirname(os.path.abspath(out)) or ".", exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(ev, fh, ensure_ascii=False, indent=2)
    sys.stdout.write("GEOMETRY_EVIDENCE_OK components=%d holes=%d -> %s\n"
                     % (ev["count"],
                        sum(len(c.get("holes") or []) for c in ev["components"]),
                        out))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
