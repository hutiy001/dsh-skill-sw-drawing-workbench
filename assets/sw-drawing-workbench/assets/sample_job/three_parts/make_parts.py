# -*- coding: utf-8 -*-
"""三零件装配夹具的零件建模（build123d）。

零件（全部 mm，Z 向上，底面在 Z=0）：
  1. 底座板  120x90x12，中心 phi30.4 通孔，四角 phi8 沉孔
  2. 立柱    phi24 柱身高 50 + 下端 phi30 定位凸台高 6（总高 56）
  3. 法兰盖  phi44x8，中心 phi24.4 通孔

配合用 CYL 半径法，故各处均为 0.2 mm 单边间隙，装配后干涉应为 0。
"""
import os
from build123d import *

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "step")
os.makedirs(OUT, exist_ok=True)


def rrect(w, h, r):
    """带圆角的矩形草图。"""
    return RectangleRounded(w, h, r)


# ---------------- 1. 底座板 ----------------
base = extrude(rrect(120, 90, 8), amount=12)
base -= Pos(0, 0, -1) * Cylinder(15.2, 14, align=(Align.CENTER, Align.CENTER, Align.MIN))
for sx in (-1, 1):
    for sy in (-1, 1):
        base -= Pos(sx * 50, sy * 35, -1) * Cylinder(
            4.0, 14, align=(Align.CENTER, Align.CENTER, Align.MIN))
export_step(base, os.path.join(OUT, "base_plate.step"))

# ---------------- 2. 立柱 ----------------
column = Pos(0, 0, 0) * Cylinder(15.0, 6, align=(Align.CENTER, Align.CENTER, Align.MIN))
column += Pos(0, 0, 6) * Cylinder(12.0, 50, align=(Align.CENTER, Align.CENTER, Align.MIN))
# 柱身顶端倒角
column = fillet(column.edges().filter_by(GeomType.CIRCLE).group_by(Axis.Z)[-1], 1.0)
export_step(column, os.path.join(OUT, "column.step"))

# ---------------- 3. 法兰盖 ----------------
cap = Pos(0, 0, 0) * Cylinder(22.0, 8, align=(Align.CENTER, Align.CENTER, Align.MIN))
cap -= Pos(0, 0, -1) * Cylinder(12.2, 10, align=(Align.CENTER, Align.CENTER, Align.MIN))
cap = fillet(cap.edges().filter_by(GeomType.CIRCLE).group_by(Axis.Z)[-1], 1.0)
export_step(cap, os.path.join(OUT, "flange_cap.step"))

for f, s in (("base_plate", base), ("column", column), ("flange_cap", cap)):
    b = s.bounding_box()
    print("%-12s vol=%9.1f mm3  bbox %.1f x %.1f x %.1f"
          % (f, s.volume, b.size.X, b.size.Y, b.size.Z))

print("\n装配位姿（Z 向上）：")
print("  底座板 Z 0~12")
print("  立柱   凸台 Z 12~18，柱身 Z 18~68")
print("  法兰盖 Z 68~76")
print("  装配总高 76")
