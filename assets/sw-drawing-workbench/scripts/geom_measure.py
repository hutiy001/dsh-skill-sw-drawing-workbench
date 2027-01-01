# -*- coding: utf-8 -*-
"""geom_measure.py — W7 透明化交付共用的几何量测与原生维度解析。

为什么单独成模块：规格落地对照表 / 交付清单 / 尺寸标注图 / 实体有效性闸
都要量同一个零件、解析同一串 dims，重复代码会先在四处各写一遍、再各自漂。

所有量测走 OCP（build123d 只是 import 入口），不依赖任何可能"静默误报"的
wrapper 层（2026-10-27 实测：build123d 顶层 is_valid() 在 wrapper 层对全实体
返回 False，必须用 OCP BRepCheck_Analyzer 直查才真）。

用法（被其它脚本 import，不直接跑）：
    from geom_measure import part_bbox, assembly_bbox, solids_validity, parse_dims
"""
from __future__ import annotations

import os
import re

# build123d 仅作 STEP 导入入口；OCP 才是量测/有效性权威。
# 可选导入：环境没装 build123d/OCP 时模块仍可 import（parse_dims/dims_match
# 纯文本逻辑不依赖 OCP），量测函数走各自的 except 分支返回降级值，
# 并在 import 时打一条明确警告，绝不静默假装量过。
try:
    import build123d as bld  # noqa: F401  (确保 import 顺序；bld 提供 import_step)
    from OCP.BRepCheck import BRepCheck_Analyzer  # noqa: E402
    from OCP.BRepMesh import BRepMesh_IncrementalMesh  # noqa: E402
    from OCP.StlAPI import StlAPI_Writer  # noqa: E402
    HAVE_OCP = True
except Exception as _e:  # noqa: BLE001  ImportError 及其链式包装
    bld = None  # noqa: F811
    HAVE_OCP = False
    import sys as _sys
    _sys.stderr.write(
        "WARNING GEOM_MEASURE_NO_OCP build123d/OCP 不可用 (%s)；"
        "量测函数将返回降级值，量测源需改用 STL/SW 实测并在交付物中标注\n" % _e)


def _comp_bbox(comp) -> tuple:
    """build123d Compound 的包围盒（X,Y,Z 尺寸）。量测失败返回 None。"""
    try:
        bb = comp.bounding_box()
        return (round(bb.size.X, 2), round(bb.size.Y, 2), round(bb.size.Z, 2))
    except Exception:
        return None


def part_bbox(path: str):
    """单个零件 STEP：返回 (bbox_x,y,z, n_solids)。量测失败返回 (None,0)。"""
    try:
        comp = bld.import_step(path)
        return (_comp_bbox(comp), len(comp.solids()))
    except Exception:
        return (None, 0)


def assembly_bbox(path: str):
    """装配体 STEP：返回 (bbox_x,y,z, n_solids)。"""
    try:
        comp = bld.import_step(path)
        return (_comp_bbox(comp), len(comp.solids()))
    except Exception:
        return (None, 0)


def solids_validity(path: str):
    """逐个实体 OCP BRepCheck 有效性。返回 (n_total, [invalid_index_names])。

    为什么用 OCP 直查：build123d 顶层 is_valid() 在 wrapper 层对全实体返回 False
    （2026-10-27 实测），会假报警。OCP BRepCheck_Analyzer 才是权威。
    """
    bad = []
    try:
        comp = bld.import_step(path)
        for i, s in enumerate(comp.solids()):
            if not BRepCheck_Analyzer(s.wrapped).IsValid():
                bad.append(i)
        return (len(comp.solids()), bad)
    except Exception as e:  # noqa: BLE001
        return (0, ["READ_ERR:%s" % e])


def part_face_count(path: str):
    """数一个 STEP 零件的面数。返回 (n_faces, error_string_or_None)。

    v1.8.3.7 用：合同里 `shape_source.min_faces` 是「这个形状至少几面」的承诺，
    本函数给出实测值让它们对账。选面数而不是体积/尺寸，是因为面数直接反映
    **拓扑形态**——光圆柱 3 面、方块 6 面、六棱柱带内孔+倒角 21 面，
    尺寸和 bbox 都区分不出来的差别，面数一眼看穿。
    """
    try:
        comp = bld.import_step(path)
        return (len(comp.faces()), None)
    except Exception as e:  # noqa: BLE001
        return (0, "READ_ERR:%s" % e)


def solids_watertight(path: str, tmpdir: str = None):
    """逐个实体网格水密（trimesh is_watertight），临时 STL 用 ASCII 名避免中文路径崩溃。

    返回 (n_total, [non_watertight_indices], [error_indices])。
    """
    import tempfile
    import trimesh
    if tmpdir is None:
        tmpdir = tempfile.mkdtemp(prefix="swt_")
    os.makedirs(tmpdir, exist_ok=True)
    not_wt, errs = [], []
    try:
        comp = bld.import_step(path)
        solids = comp.solids()
        for i, s in enumerate(solids):
            BRepMesh_IncrementalMesh(s.wrapped, 0.05, True, 0.5, True)
            stl = os.path.join(tmpdir, "e%05d.stl" % (i + 1))
            StlAPI_Writer().Write(s.wrapped, stl)
            try:
                m = trimesh.load(stl)
                if not bool(m.is_watertight):
                    not_wt.append(i)
            except Exception:
                errs.append(i)
        return (len(solids), not_wt, errs)
    except Exception as e:  # noqa: BLE001
        return (0, [], ["READ_ERR:%s" % e])


def parse_dims(text):
    """从 spec_source.dims 里取前三个数（忽略中文/单位）。

    '305×244×1.6'            -> [305, 244, 1.6]
    '158 高 × 140 深 × 125 宽' -> [158, 140, 125]
    '215×461.2×3，3×φ115...'  -> [215, 461.2, 3]
    'φ6×8'                   -> [6, 8]
    解析不出返回 []。
    """
    if not text:
        return []
    nums = re.findall(r"[-+]?\d*\.?\d+", str(text))
    out = []
    for n in nums:
        try:
            out.append(float(n))
        except ValueError:
            continue
        if len(out) >= 3:
            break
    return out


def dims_match(contracted: list, measured: list, tol_mm=8.0, tol_ratio=0.08) -> bool:
    """排序后逐轴比对（与姿态/轴序无关，沿用 check_envelope 的思路）。"""
    if not contracted or not measured:
        return None  # 无法比对
    c = sorted(contracted, reverse=True)
    m = sorted(measured, reverse=True)
    n = min(len(c), len(m))
    for i in range(n):
        allowed = max(tol_mm, tol_ratio * max(abs(c[i]), abs(m[i]), 1e-9))
        if abs(c[i] - m[i]) > allowed:
            return False
    return True
