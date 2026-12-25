#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sw_com.py — SolidWorks COM 访问纪律的**单一实现**（v1.5.0）

为什么要有这个文件：
  四连杆排障过程中，同一类坑在不同脚本里各自踩了一遍，修了一个漏了三个。
  典型后果不是报错，而是**静默给出错误结论**——比崩溃危险得多：

  1. `callable()` 判断 COM 成员 → 翻车
     SW2024 晚绑定下 `GetFirstFace` / `GetNextFace` / `GetBox` / `GetModelDoc2`
     / `IsFixed` 有的暴露成属性、有的暴露成方法。而 **COM Dispatch 对象本身
     也是 callable 的**，`callable(v)` 恒为 True，一调就抛"找不到成员"。
     正确判据：`hasattr(v, "_oleobj_")` → COM 对象，直接用；否则才是 python 方法。

  2. `MathTransform.ArrayData` 是【列主序】→ 转置陷阱
     `ArrayData[0:3]` 是矩阵**第一列**，不是第一行。
     按行主序读等于用了转置矩阵：+60° 的杆会被算成 -60°，
     于是"孔位对调 / 杆件装反 / 两端互换"这类结论全是假警报。
     （真机事故：一份完全正确的四连杆被自己的诊断脚本判成错的。）

  3. 单位：`GetTotalTransform` 与 `Face2.GetBox` 的平移量都是【米】，
     而合同、日志、人手讨论全是【毫米】。混用会算出 59940mm 的偏距。
     本模块对外**一律返回毫米**，米只在内部换算一次。

  4. `MathUtility.CreateTransform` 晚绑定不可调用（"找不到成员"）。
     所以"设变换"只能在 VBA 里做；python 侧只读。
     机构能动性验证因此走 `assets/vba_templates/dof_probe.bas`。

自检（纯 python，不需要 SW）：
    python scripts/sw_com.py --selftest
"""

from __future__ import annotations

import math
import re
import sys

# ============================================================================
# 1. COM 成员解析
# ============================================================================
def resolve(v):
    """把"可能是属性、也可能是方法"的 COM 成员统一取值。

    绝不能用 callable()：COM Dispatch 本身可调用，调用后报"找不到成员"。
    判据是 `_oleobj_`——pywin32 给真实 COM 对象的标记。
    """
    if v is None:
        return None
    if hasattr(v, "_oleobj_"):
        return v
    if callable(v):
        return v()
    return v


def iter_faces(body, limit: int = 400):
    """遍历 body 的所有面。`GetFirstFace` / `GetNextFace` 在晚绑定下形态不定，
    统一走 resolve()。limit 是护栏：面数异常多是死循环的征兆。"""
    face = resolve(body.GetFirstFace)
    n = 0
    while face is not None and n < limit:
        n += 1
        yield face
        face = resolve(face.GetNextFace)


def face_box_mm(face):
    """面的包围盒，单位毫米：(cx, cy, cz, ex, ey, ez)。取不到返回 None。

    `GetBox` 是**属性**（晚绑定下不要加括号），单位米 → 这里统一换成毫米。
    """
    try:
        box = resolve(face.GetBox)
    except Exception:
        return None
    if not box or len(box) < 6:
        return None
    x0, y0, z0, x1, y1, z1 = [float(v) for v in box[:6]]
    return ((x0 + x1) / 2 * 1000.0, (y0 + y1) / 2 * 1000.0, (z0 + z1) / 2 * 1000.0,
            (x1 - x0) * 1000.0, (y1 - y0) * 1000.0, (z1 - z0) * 1000.0)


# ============================================================================
# 2. 变换矩阵（列主序读、毫米输出）
# ============================================================================
def to_world_mm(a, p_m):
    """零件局部点（米）→ 装配体世界点（毫米）。

    a 是 `MathTransform.ArrayData`，9 个旋转元素为【列主序】：
        world_i = Σ_j a[j*3 + i] * p_j + a[9 + i]     （结果单位米）
    出口统一乘 1000 换成毫米——SW 的平移量是米，而合同/日志/讨论全是毫米。
    """
    m = tuple(a[0 + i] * p_m[0] + a[3 + i] * p_m[1] + a[6 + i] * p_m[2]
              + a[9 + i] for i in range(3))
    return (m[0] * 1000.0, m[1] * 1000.0, m[2] * 1000.0)


def translation_mm(a):
    """变换的平移分量，毫米。"""
    return (a[9] * 1000.0, a[10] * 1000.0, a[11] * 1000.0)


def rot_z_deg(a):
    """从列主序矩阵里解出绕 Z 的旋转角（度）。绕 Z 无分量时返回 0。"""
    return math.degrees(math.atan2(a[1], a[0]))


def to_world_rowmajor_bug(a, p_m):
    """**仅用于自检与反例演示**：按行主序误读同一份 ArrayData 会得到什么。

    这个函数存在的唯一目的，是让"转置陷阱"可被机械验证——
    它算出的结果与 to_world_mm 恰好把杆件转成反向角，正是当年误判
    "孔位对调 / 杆件装反"的成因。生产代码禁止调用。
    """
    m = tuple(a[i * 3] * p_m[0] + a[i * 3 + 1] * p_m[1] + a[i * 3 + 2] * p_m[2]
              + a[9 + i] for i in range(3))
    return (m[0] * 1000.0, m[1] * 1000.0, m[2] * 1000.0)


def arraydata_from_rowmajor(rot_row, t_m):
    """把行主序 3x3 + 平移(米) 打包成 SW 的 ArrayData 布局（列主序），16 元素。

    ★ `MathUtility::CreateTransform` 的入参 16 元数组，与
      `MathTransform::ArrayData` 的出参**是同一个布局**（列主序）。
      真机验证过一次反例：按行主序写进 CreateTransform，零件位置对、
      姿态却是镜像（rz 变成 -rz），后续配合把杆件拖偏 34.641mm。
      所以函数名的 "rowmajor" 只描述*入参 3x3 的存储习惯*，出口永远是列主序。
    """
    a = [0.0] * 16
    for i in range(3):
        for j in range(3):
            a[j * 3 + i] = rot_row[i][j]
    a[9], a[10], a[11] = t_m
    a[12] = 1.0
    return a


def rotz_row(deg):
    """绕 Z 的行主序旋转矩阵。"""
    r = math.radians(deg)
    c, s = math.cos(r), math.sin(r)
    return [[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]]


# ============================================================================
# 3. 装配体读取
# ============================================================================
_SUFFIX_RE = re.compile(r"-\d+$")


def comp_base(name: str) -> str:
    """'曲柄-1' → '曲柄'。SW 给实例加 `-N` 后缀，合同里写的是基名。"""
    return _SUFFIX_RE.sub("", str(name or ""))


def open_assembly(sw, path: str):
    """打开装配体（docType=2 装配体，silent）。返回 ModelDoc2 或 None。

    注意：STEP 零件必须用 LoadFile2，OpenDoc6 会 RPC 崩溃；
    但 .SLDASM 用 OpenDoc 是安全的。
    """
    p = str(path).replace("\\", "/")
    try:
        return sw.OpenDoc(p, 2)
    except Exception:
        return None


def components(model):
    """枚举顶层组件，过滤掉空项。"""
    if model is None:
        return []
    try:
        arr = model.GetComponents(False)
    except Exception:
        return []
    return [c for c in (arr or []) if c is not None]


def find_comp(model, base: str):
    """按基名找第一个组件（'曲柄' 命中 '曲柄-1'）。"""
    for c in components(model):
        if comp_base(c.Name2) == base:
            return c
    return None


def comp_frame(model_or_comp, base: str | None = None):
    """读组件位姿：{'t_mm': (x,y,z), 'rz_deg': float, 'fixed': bool}。

    允许传 model + base，也允许直接传 component（base=None）。
    """
    if base is None:
        comp = model_or_comp
    else:
        comp = find_comp(model_or_comp, base)
    if comp is None:
        return None
    xf = resolve(comp.GetTotalTransform(False))
    if xf is None:
        return None
    a = xf.ArrayData
    return {"t_mm": translation_mm(a),
            "rz_deg": rot_z_deg(a),
            "fixed": bool(resolve(comp.IsFixed))}


def all_frames(model):
    """{组件基名: frame}。用于配合前后 / 驱动前后位姿对账。"""
    out = {}
    for c in components(model):
        f = comp_frame(c)
        if f is not None:
            out[comp_base(c.Name2)] = f
    return out


def holes_mm(model, hole_dia=8.5, dia_tol=0.8, integer_z_tol=0.05):
    """{组件基名: [(x_mm, y_mm, z_mm, dia_mm), ...]} —— 实例上真实的圆柱孔面。

    判定条件：面包围盒在 XY 上"方"（ex≈ey ⇒ 轴线沿 Z 的圆柱面），
    且 `IsCylinder()` 为真 —— 否则外圆倒角锥面会被误判为圆柱面
    （锥面下沿圆直径正好等于外径，XY 尺寸同样"方"）。

    `hole_dia` 给定时只收该孔径；**`hole_dia=None` 时收全部圆柱面**，
    孔径原样带回，交给调用方按合同期望值筛。后者是通用用法。

    历史教训（v1.6.6）：默认值一度写死成**某一个用例的销孔尺寸**，
    拿去验孔径更大的零件时一个面都取不到，报「未取到孔面」，
    而装配其实完全正确（假阴性）。
    同理，曾有一条「孔心 z 必须落在整数坐标上」的启发式，
    也来自那个用例的层叠结构，对无层高概念的零件直接落空  # threshold-audit: ok
    （`integer_z_tol=None` 可关闭，现已默认关闭）。

    写判据时先问一句：这条在**别的几何类别**上还成立吗？

    `GetModelDoc2` 在某些晚绑定下是属性、某些下是方法 → 走 resolve()。
    """
    out = {}
    for comp in components(model):
        base = comp_base(comp.Name2)
        xf = resolve(comp.GetTotalTransform(False))
        part = resolve(comp.GetModelDoc2)
        if xf is None or part is None:
            out.setdefault(base, [])
            continue
        a = xf.ArrayData
        found = []
        try:
            bodies = part.GetBodies2(0, False) or part.GetBodies2(1, False)
        except Exception:
            bodies = None
        for body in bodies or []:
            for face in iter_faces(body):
                bx = face_box_mm(face)
                if bx is None:
                    continue
                cx, cy, cz, ex, ey, ez = bx
                # 必须是**真圆柱面**。只看包围盒"XY 方向尺寸相同"会把倒角锥面
                # 也算进来：外圆倒角锥的下沿圆直径正好等于外径，XY 尺寸同样方，
                # 实测把 φ26 圆柱认成 z=6.55 的倒角环（(6.1+7.0)/2），凭空多出
                # threshold-audit: ok（复盘引用的是实测到的错误结果）
                # 6.55mm 的 Z 偏差。`IsCylinder` 是方法不是属性 → 走 resolve()。
                sf = resolve(getattr(face, "GetSurface", None))
                if sf is None:
                    continue
                if not resolve(getattr(sf, "IsCylinder", None)):
                    continue
                if hole_dia is None:
                    # 孔径不限，原样带回，交给调用方按合同期望值筛
                    if abs(ex - ey) >= dia_tol:
                        continue
                elif abs(ex - hole_dia) >= dia_tol or abs(ey - hole_dia) >= dia_tol:
                    continue
                # 局部坐标回米，再换世界
                p_m = (cx / 1000.0, cy / 1000.0, cz / 1000.0)
                if (integer_z_tol is not None
                        and abs(cz - round(cz)) >= integer_z_tol):
                    continue
                w = to_world_mm(a, p_m)
                found.append((round(w[0], 3), round(w[1], 3), round(w[2], 3),
                              round((ex + ey) / 2.0, 3)))
        out[base] = found
    return out


# ============================================================================
# 4. 自检
# ============================================================================
def selftest() -> int:
    """纯 python 断言，不需要 SW、不需要 pywin32。

    用曲柄的真实位姿做基准：Rz(+60°)，平移 (10, 17.321, 8)mm，
    局部孔心 ±(-20, 0, 8)mm。设计世界里这两个孔必须在 (0,0,8) 与 (20,34.641,8)。
    """
    t_m = (10 / 1000.0, 17.321 / 1000.0, 8 / 1000.0)
    a = arraydata_from_rowmajor(rotz_row(60.0), t_m)

    frac = []
    ok = True

    def check(label, got, want, tol=0.01):
        nonlocal ok
        good = all(abs(g - w) <= tol for g, w in zip(got, want))
        ok = ok and good
        print("  %s %-34s got=(%.3f,%.3f,%.3f) want=(%.3f,%.3f,%.3f)"
              % ("✓" if good else "✗", label, got[0], got[1], got[2],
                 want[0], want[1], want[2]))
        if not good:
            frac.append(label)

    print("sw_com 自检（曲柄 Rz+60°，平移 (10,17.321,8)mm）")

    # 1) 列主序：A 端孔 (-20,0) → 世界 (0,0)
    check("A 端孔 → 关节 A(0,0)",
          to_world_mm(a, (-0.020, 0.0, 0.0)), (0.0, 0.0, 8.0))
    # 2) 列主序：B 端孔 (+20,0) → 世界 (20,34.641)
    check("B 端孔 → 关节 B(20,34.641)",
          to_world_mm(a, (0.020, 0.0, 0.0)), (20.0, 34.641, 8.0))
    # 3) 平移单位 mm
    check("translation_mm", translation_mm(a), (10.0, 17.321, 8.0))
    # 4) 旋转角可回解
    rz = rot_z_deg(a)
    good_rz = abs(rz - 60.0) < 0.01
    print("  %s %-34s got=%.3f want=60.000" % ("✓" if good_rz else "✗", "rot_z_deg", rz))
    ok = ok and good_rz

    # 5) 转置陷阱反例：按行主序误读，等于把杆件当成转了 -60°，两孔位置整体翻到对侧。
    #    这正是当年误判"孔位对调 / 杆件装反"的成因，必须能被机械复现。
    bug_a = to_world_rowmajor_bug(a, (-0.020, 0.0, 0.0))
    bug_b = to_world_rowmajor_bug(a, (0.020, 0.0, 0.0))
    swapped = (abs(bug_a[0]) < 0.01 and abs(bug_a[1] - 34.641) < 0.01
               and abs(bug_b[0] - 20.0) < 0.01 and abs(bug_b[1]) < 0.01)
    print("  %s %-34s A孔→(%.3f,%.3f) B孔→(%.3f,%.3f)"
          % ("✓" if swapped else "✗", "行主序误读应复现-60°镜像",
             bug_a[0], bug_a[1], bug_b[0], bug_b[1]))
    ok = ok and swapped

    # 6) resolve() 的判据：普通 python 函数要被调用，值要原样返回
    v1 = resolve(lambda: 42)
    v2 = resolve("x")
    good_r = (v1 == 42 and v2 == "x")
    print("  %s %-34s got=(%r,%r)" % ("✓" if good_r else "✗", "resolve() 语义", v1, v2))
    ok = ok and good_r

    print("-" * 60)
    print("SW_COM_SELFTEST_OK" if ok else "SW_COM_SELFTEST_FAILED " + ",".join(frac))
    return 0 if ok else 74      # 74 = SW_COM_SELFTEST_FAILED（70-79 号段）


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        raise SystemExit(selftest())
    sys.stderr.write("用法: python scripts/sw_com.py --selftest\n")
    raise SystemExit(58)        # CLI_USAGE
