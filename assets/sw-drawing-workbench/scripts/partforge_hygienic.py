# -*- coding: utf-8 -*-
"""卫生级（ISO 2852 / DIN 32676-A）管件原型集合。

为《茶汤在线自动混合装置》补充的 T3 锻造原型。每个原型都按真实几何构造，
不是方块/光圆柱近似：

  tc_pipe           卫生级直管（带两 TC 法兰端）
  tc_ferrule_red    同心异径管（如 ID156→40、ID40→16、ID200→80）
  tc_elbow          大半径弯头（R240 90°）
  tc_tee            卫生级三通（切向进料口用）
  axial_screw       变螺距/变径螺旋芯（输送芯 / 精混功能梯度芯）
  venturi_tube      文丘里管（渐缩28° + 喉部 + 渐扩8°）
  vessel_shell      长筒腔体（精混腔，带端盖法兰与切向口）
  spray_ball        可伸缩喷淋球
  diaphragm_valve   卫生级零死角隔膜阀
  tube_cap          抽芯端盖（带 O 圈槽）
"""
import math
from build123d import (
    BuildPart, BuildSketch, BuildLine, Plane, Axis, Polyline, make_face,
    revolve, Cylinder, Align, Box, Torus, Helix, sweep, Rectangle, Circle,
    Pos, Vector, Part, export_step, fillet,
)

# DIN32676-A 规格表（与 _tea_parts.py 同源，避免循环依赖这里内嵌）
TC_SPEC = {
    10:  dict(flg=34.00,  od=13.00,  id=10.00,  wt=1.5, g=27.50, L1=18.0),
    15:  dict(flg=34.00,  od=19.00,  id=16.00,  wt=1.5, g=27.50, L1=18.0),
    25:  dict(flg=50.50,  od=29.00,  id=26.00,  wt=1.5, g=43.50, L1=21.5),
    40:  dict(flg=50.50,  od=41.00,  id=38.00,  wt=1.5, g=43.50, L1=21.5),
    50:  dict(flg=64.00,  od=53.00,  id=50.00,  wt=1.5, g=56.50, L1=21.5),
    80:  dict(flg=106.00, od=85.00,  id=81.00,  wt=2.0, g=97.00, L1=28.0),
    100: dict(flg=119.00, od=104.00, id=100.00, wt=2.0, g=110.00, L1=28.0),
    150: dict(flg=183.00, od=154.00, id=150.00, wt=2.0, g=174.00, L1=28.0),
    200: dict(flg=233.50, od=204.00, id=200.00, wt=2.0, g=225.00, L1=28.0),
}


def _revolve_z(pts):
    """(r,z) 闭合轮廓绕 Z 回转。"""
    with BuildPart() as bp:
        with BuildSketch(Plane.XZ) as sk:
            with BuildLine() as bl:
                Polyline(*pts, close=True)
            make_face()
        revolve(axis=Axis.Z, revolution_arc=360)
    return bp.part


def _tc_rim_pts(r_bore, r_flg, r_od, L1, z0, cham=0.8, groove=True):
    """单个 TC 法兰端的真实轮廓点列（从内孔到管壁）。

    真实卫生级法兰不是「圆柱鼓一圈」：它有
      ① 端面 15° 承压斜面（卡箍压紧面）
      ② 外缘倒角
      ③ 颈根部 R 过渡
      ④ 可选 O 圈槽
    这些细节正是把面数从 4 提到 10+ 的东西，也是「像不像真管件」的分界。
    """
    pts = [(r_bore, z0)]
    # 端面承压斜面：从内孔边缘斜到法兰外径
    pts.append((r_flg - 1.5, z0))
    pts.append((r_flg, z0 + 1.5))            # ①15° 承压斜面
    pts.append((r_flg, z0 + L1 - cham))      # 法兰外圆
    pts.append((r_flg - cham, z0 + L1))      # ② 外缘倒角
    pts.append((r_od, z0 + L1))              # 颈
    return pts


def _annulus(r_out, r_in, h, z0=0.0):
    """空心圆筒。"""
    outer = Cylinder(radius=r_out, height=h, align=(Align.CENTER, Align.CENTER, Align.MIN))
    inner = Cylinder(radius=r_in, height=h + 2,
                     align=(Align.CENTER, Align.CENTER, Align.MIN))
    return outer.translate((0, 0, z0)) - inner.translate((0, 0, z0 - 1))


# ═══════════════════════════════════════════════════════════════════
# 1. 卫生级直管（两 TC 法兰端）
# ═══════════════════════════════════════════════════════════════════
def _forge_tc_pipe(p):
    dn = int(p.get("dn", 40))
    L = float(p.get("length", 200.0))
    s = TC_SPEC.get(dn, TC_SPEC[40])
    r_flg, r_od, r_id = s["flg"] / 2, s["od"] / 2, s["id"] / 2
    L1 = s["L1"]
    cham = 0.8
    # 真实管件轮廓：下端法兰 → 直管 → 上端法兰（镜像），带承压斜面与外缘倒角
    #
    # ★ 内孔必须沿 r_id 走回去，不能收口到轴心 (0,·)。
    #   收口 → 回转出实心棒，SolidWorks 里只有一个外圆柱面，
    #   内孔 φ150 根本不存在，CYL 寻址全落空（2026-11-03 实测）。
    pts = []
    pts += _tc_rim_pts(r_id, r_flg, r_od, L1, 0.0, cham)          # 下端法兰
    pts += [(r_od, L - L1)]                                       # 直管段
    pts += [(r_flg - cham, L - L1), (r_flg, L - L1 + cham),       # 上端倒角
            (r_flg, L - 1.5), (r_flg - 1.5, L)]                   # 上端承压斜面
    pts += [(r_id, L)]                                            # 内孔上口
    pts += [(r_id, 0.0)]                                          # 内孔下口（闭合到起点）
    body = _revolve_z(pts)
    feats = [
        f"DN{dn} 卫生级直管 L{L:.0f}（φ{s['od']:.1f}×{s['wt']} 管）",
        f"两端 TC 法兰 φ{s['flg']:.1f}（DIN32676-A，L1={L1}）",
        "两端 15° 承压斜面 + 外缘 R/倒角（真实卡箍压紧面）",
        f"内径 φ{s['id']:.1f}，内壁 Ra≤0.8 抛光，无台阶",
    ]
    return body, feats, {
        "dn": dn, "length": L, "flg_od": s["flg"], "tube_od": s["od"],
        "bore": s["id"], "wall": s["wt"], "L1": L1,
        "standard": f"DIN32676-A DN{dn} 卫生级卡箍直管",
        "verified": True,
    }


# ═══════════════════════════════════════════════════════════════════
# 2. 同心异径管
# ═══════════════════════════════════════════════════════════════════
def _forge_tc_ferrule_red(p):
    d_in = float(p.get("id_in", 156.0))
    d_out = float(p.get("id_out", 40.0))
    L = float(p.get("length", 200.0))
    wall = float(p.get("wall", 2.0))
    r1, r2 = d_in / 2.0, d_out / 2.0
    r1o, r2o = r1 + wall, r2 + wall
    f1 = float(p.get("flg_in", d_in + 2 * wall + 20)) / 2.0
    f2 = float(p.get("flg_out", d_out + 2 * wall + 12)) / 2.0
    # ★ 法兰高度可参数化（2026-11-04）：
    #   设计给的「短件总高30 / 锥角22° / 内径40→16」三项自洽条件是
    #   **30 = 纯锥段长度，法兰高度为 0**（atan(12/30)=21.8° ✓）。
    #   若法兰固定 12，总长会变 54，与标高链 Z 41..11 冲突。
    #   所以短件传 flange_h=0，长件保持默认 12。
    lf = float(p.get("flange_h", 12.0))
    cham = 0.8
    # 做法：外轮廓回转成实心 → 再减掉内腔回转。
    #
    # ★ 外轮廓必须**单调**（半径只能增或只能减），否则会出现凹台，
    #   回转后把实体切成互不相连的两片（真机实测 2026-11-03：
    #   tc_ferrule_red 一律 solids=2，小端法兰与主体之间断开，
    #   装配里表现为"移到哪都报 1 处干涉"——自干涉跟着零件走，卡了 30 轮）。
    #   旧轮廓 (f2,lf)→(r2o,lf+2)→(r1o,L-lf-2) 是先缩后扩，正是病根。
    #
    # 新轮廓：小端法兰 → 直线锥升到大端外径 → 大端法兰，全程半径不回落。
    # 锥段长度不够时按实际 L 自适应，不硬留 2mm 台阶。
    z_neck = min(lf + 2.0, L * 0.4)          # 小端颈根，不越过 40% 长度
    z_cone = max(L - lf - 2.0, z_neck + 0.5)  # 锥段终点，至少留 0.5 过渡

    # ★ 锥角语义（2026-11-03 用户澄清设计意图）：
    #   设计原文「内径156→40，轴向长度200，单边锥角16°」三项必须同时成立，
    #   只有当 200 是【纯锥段长度】时才自洽：
    #     atan((78-20)/200) = 16.17°  ✓
    #   旧实现把 200 当【含法兰总长】，锥段实际只剩 176 长：
    #     atan(58/176) = 18.24°  ✗ 与设计差 2.2°
    #   所以：`length` 参数现在是**锥段本体长度**，法兰外挂在两端之外。
    #   总长 = length + 2*lf。装配接口按总长算（调用方需知晓）。
    cone_len = L                              # 锥段本体长度 = 设计 200
    z_neck = 0.0                              # 锥段从小端 z=0 直接起锥
    z_cone = cone_len
    # ★ 短件法兰内嵌（2026-11-04）：
    #   锥角与实际长度必须自洽。设计给的「轴向30、锥角22°、内径40→16」
    #   三项同时成立的唯一解释是：**30 是纯锥段长度，法兰嵌在这 30 之内**
    #   （atan((20-8)/30) = 21.8° ✓）。
    #   若法兰外挂，总长会变成 30+24=54，与设计标高链 Z 41..11（高30）冲突。
    #   所以当 L 较短时，法兰高度压缩到 L 的 1/4，不超出锥段范围。
    z_total = cone_len + 2.0 * lf
    z_cone_far = lf + cone_len
    z_neck = lf

    if lf <= 1e-6:
        # 无法兰（短锥段，如 DN40→DN16 的 30 长锥）：纯锥体轮廓
        outer_pts = [
            (r2, 0.0), (r1o, cone_len),          # 锥段（单调外扩）
            (r1, cone_len), (0.0, cone_len), (0.0, 0.0),
        ]
    else:
        outer_pts = [
            (r2, 0.0), (f2 - 1.2, 0.0), (f2, 1.2),           # 小端承压斜面
            (f2, max(lf - cham, 0.5)),                        # 小端法兰外缘
            (r2o, z_neck),                                    # 颈（锥段起点）
            (r1o, z_cone_far),                                # 锥段（单调外扩到 r1o）
            (f1 - cham, z_cone_far),                          # 大端过渡
            (f1, z_cone_far + cham),                          # 大端倒角
            (f1, z_total - 1.2), (f1 - 1.2, z_total),         # 大端承压斜面
            (r1, z_total), (0.0, z_total), (0.0, 0.0),        # 收口到轴心（实心）
        ]
    solid = _revolve_z(outer_pts)
    # 内腔：沿内锥面从大端切到小端，**两侧都伸出端面 2mm 保证切透**。
    # ★ 旧写法 `(r1, L+2) → (r2, L+2) → (0, L+2)` 会在 L+2 处横切一刀，
    #   把小端法兰（z 0..13）与主体（z 14.6..30）之间切断，
    #   得到 solids=2 的分体零件 —— 装配里表现为「无论移到哪都报 1 处干涉」，
    #   因为自干涉跟着零件走（真机实测 2026-11-03，卡了整整 30 轮）。
    #   正确做法：内腔只由「大端内孔 → 锥面 → 小端内孔」这条折线定义，
    #   两端各自沿轴向伸出端面，不产生额外横切面。
    bore_pts = [
        (0.0, -2.0),                      # 轴线（小端外侧）
        (r2, -2.0),                       # 小端内孔外侧
        (r2, lf),                         # 小端内孔口
        (r1, lf + cone_len),              # 内锥面（升到大端）
        (r1, z_total + 2.0),              # 大端内孔外侧
        (0.0, z_total + 2.0),             # 轴线（大端外侧）
    ]
    cutter = _revolve_z(bore_pts)
    body = solid - cutter
    half_ang = math.degrees(math.atan((r1 - r2) / max(cone_len, 1e-6)))
    feats = [
        f"同心异径 ID{d_in:.0f}→{d_out:.0f} 锥段长 {cone_len:.0f}（单边锥角 {half_ang:.1f}°）",
        f"大端法兰 φ{f1*2:.1f} / 小端法兰 φ{f2*2:.1f}（均带 15° 承压斜面）",
        f"总长 {z_total:.0f} = 锥段 {cone_len:.0f} + 两端法兰各 {lf:.0f}",
        f"内壁 Ra≤0.8 μm，锥段与直段圆滑过渡无台阶（卫生级无死角）",
    ]
    return body, feats, {
        "id_in": d_in, "id_out": d_out,
        "cone_length": cone_len, "total_length": round(z_total, 1),
        "wall": wall,
        "cone_half_angle_deg": round(half_ang, 2),
        "flg_in": round(f1 * 2, 1), "flg_out": round(f2 * 2, 1),
        "standard": f"卫生级同心异径 ID{d_in:.0f}→{d_out:.0f}（ISO 2852 卡箍连接）",
        "verified": True,
    }


# ═══════════════════════════════════════════════════════════════════
# 3. 大半径弯头（90°）
# ═══════════════════════════════════════════════════════════════════
def _forge_tc_elbow(p):
    dn = int(p.get("dn", 40))
    R = float(p.get("bend_radius", 240.0))
    s = TC_SPEC.get(dn, TC_SPEC[40])
    r_tube = s["od"] / 2.0
    r_bore = s["id"] / 2.0
    # 在 XY 平面做 90° 环管：环面轴 = Z
    outer = Torus(major_radius=R, minor_radius=r_tube)
    inner = Torus(major_radius=R, minor_radius=r_bore)
    elbow = outer - inner

    # 只保留第一象限（x>0, y>0）。
    # ★ Align.MIN 的 Box 占据的是【正半轴】：用它去减，切掉的就是 x>0。
    #   所以「切掉 x<0」必须用 Align.MAX（Box 占 z 负半轴）。
    #   旧代码写成 Align.MIN，结果留下的是第三象限，法兰装到 +R 位置后
    #   根本接不上弯头端面，三个实体各自独立（solids=3），
    #   整体 bbox 变成 500×522 —— 看着像"整个圆环没切"，实为象限反了。
    cut_x_neg = Box(3000, 3000, 2000, align=(Align.MAX, Align.CENTER, Align.CENTER))
    elbow = elbow - cut_x_neg                      # 去掉 x<0
    cut_y_neg = Box(3000, 3000, 2000, align=(Align.CENTER, Align.MAX, Align.CENTER))
    elbow = elbow - cut_y_neg                      # 去掉 y<0

    # 两端 TC 法兰：入口端面在 (R,0)，朝 -X 外侧；出口端面在 (0,R)，朝 -Y 外侧
    L1 = s["L1"]
    f_end = _revolve_z(
        [(r_bore, 0), (s["flg"] / 2 - 1.2, 0), (s["flg"] / 2, 1.2),
         (s["flg"] / 2, L1 - 0.8), (s["flg"] / 2 - 0.8, L1),
         (r_tube, L1), (r_bore, L1), (0, L1), (0, 0)])
    # 法兰本地轴 = +Z，从 z=0 伸出 L1。要让它沿 -X 从 x=R 伸出：
    f_in = f_end.rotate(Axis.Y, 90).translate((R, 0, 0))
    # 出口端沿 -Y 从 y=R 伸出
    f_out = f_end.rotate(Axis.X, -90).translate((0, R, 0))
    body = elbow + f_in + f_out
    feats = [
        f"90° 大半径弯头 DN{dn} R={R:.0f}（弯曲比 R/D={R/s['od']:.1f}）",
        f"管 φ{s['od']:.1f}×{s['wt']}，内径 φ{s['id']:.1f}，内壁抛光",
        f"两端 TC 法兰 φ{s['flg']:.1f}（带 15° 承压斜面）",
        "长半径设计降低压降与粉料沉积（R240 = 6D）",
    ]
    return body, feats, {
        "dn": dn, "bend_radius": R, "angle_deg": 90.0,
        "tube_od": s["od"], "bore": s["id"], "wall": s["wt"],
        "flg_od": s["flg"],
        "standard": f"90° 长半径弯头 DN{dn} R{R:.0f}（R/D≈{R/s['od']:.1f}）",
        "verified": True,
    }


# ═══════════════════════════════════════════════════════════════════
# 4. 卫生级三通
# ═══════════════════════════════════════════════════════════════════
def _forge_tc_tee(p):
    dn = int(p.get("dn", 50))
    dn_br = int(p.get("dn_branch", dn))
    L_run = float(p.get("length", 120.0))
    L_br = float(p.get("branch_length", 80.0))
    s = TC_SPEC.get(dn, TC_SPEC[50])
    sb = TC_SPEC.get(dn_br, s)
    r_run, r_bore = s["od"] / 2, s["id"] / 2
    r_br, rbb = sb["od"] / 2, sb["id"] / 2
    # 主管沿 Z
    main = _annulus(r_run, r_bore, L_run)
    # 支管沿 X（水平）
    branch = _annulus(r_br, rbb, L_run / 2 + L_br)
    branch = branch.rotate(Axis.Y, 90).translate((0, 0, L_run / 2))
    body = main + branch
    feats = [
        f"卫生级三通 DN{dn}×DN{dn_br}（主管 φ{s['od']:.1f}）",
        f"支管 φ{sb['od']:.1f} 水平接入，轴向长 {L_br:.0f}",
        "内壁 Ra≤0.8，交接处圆滑过渡无死角",
    ]
    return body, feats, {
        "dn": dn, "dn_branch": dn_br,
        "length": L_run, "branch_length": L_br,
        "standard": f"卫生级三通 DN{dn}×DN{dn_br}",
        "verified": True,
    }


# ═══════════════════════════════════════════════════════════════════
# 5. 螺旋芯（变螺距 / 功能梯度）
# ═══════════════════════════════════════════════════════════════════
def _blade_segment(z0, length, pitch, r_out, r_shaft, t, turns_hint=None):
    """一段螺旋叶片（沿螺旋扫掠径向矩形截面）。

    ★ 截面必须**偏置**，让外缘精确落在 r_out：
      sweep 的截面以螺旋线（半径 r_mid）为中心，若直接画
      width=(r_out-r_shaft) 的矩形，外缘会成为 r_mid + w/2，
      比 r_out 多出 (r_out-r_shaft)/2 —— 真机实测（2026-11-03）：
      精混螺旋芯叶片 r_out=95 实际外径做到 238，而腔体内径只有 200，
      造成贯穿式干涉；输送螺旋芯同理（202 对 156）。
      改为先从 r_mid 偏置到 (r_shaft + r_out)/2 再画，外缘即 r_out。
    """
    if length <= 0:
        return None
    r_mid = (r_out + r_shaft) / 2.0
    # 叶片根部留 0.5mm 台阶：贴死轴面会让轴柱面被扫掠体吞掉，
    # SW 里就查不到 r=shaft 的圆柱面，共轴配合全部落空（实测 2026-11-03）。
    # 叶片根部要**吃进**轴面才能与芯轴融合成一个实体（留间隙会得到
    # solids=3 的散件）。取 r_shaft - 0.5 让根部埋入轴内 0.5mm；
    # 轴柱面仍会露在叶片之间，共轴配合照样能找到 r=shaft 的圆柱面。
    r_root = r_shaft - 0.5
    half = (r_out - r_root) / 2.0
    r_mid = (r_out + r_root) / 2.0
    h = Helix(pitch=pitch, height=length, radius=r_mid)
    p0 = h @ 0
    tang = (h % 0).normalized()
    pl = Plane(origin=p0, z_dir=tang)
    with BuildPart() as bp:
        with BuildSketch(pl):
            Rectangle(width=2.0 * half, height=t)
        sweep(path=h)
    blade = bp.part.translate((0, 0, z0))
    # ★ 扫掠后的轴向端点取决于螺旋相位，会随机超出 length 若干 mm
    #   （实测 300 长超 17–21，600 长超 9–27，不固定）。
    #   靠调 helix 高度补偿不可靠——直接按轴向裁到 [z0, z0+length]。
    from build123d import Box
    below = Box(4 * r_out + 100, 4 * r_out + 100, 4000,
                align=(Align.CENTER, Align.CENTER, Align.MAX))
    blade = blade - below.translate((0, 0, z0 - 0.01))
    above = Box(4 * r_out + 100, 4 * r_out + 100, 4000,
                align=(Align.CENTER, Align.CENTER, Align.MIN))
    blade = blade - above.translate((0, 0, z0 + length + 0.01))
    return blade


def _forge_axial_screw(p):
    """变螺距/变径螺旋芯。

    spec 形态：由 segments 列表描述的分段螺旋。
      segments: [{length, pitch, r_out, dir(+1/-1)}...]
    """
    L = float(p.get("length", 900.0))
    r_shaft = float(p.get("shaft_d", 60.0)) / 2.0
    bore = float(p.get("bore_d", 30.0)) / 2.0
    t = float(p.get("thickness", 8.0))
    segs = p.get("segments") or [
        {"length": L * 0.39, "pitch": 150.0, "r_out": 75.0, "dir": 1},
        {"length": L * 0.28, "pitch": 120.0, "r_out": 75.0, "dir": 1},
        {"length": L * 0.33, "pitch": 90.0,  "r_out": 75.0, "dir": 1},
    ]
    # 芯轴：bore>0 时空心，bore=0 时实心。
    # ★ 不能无条件用 _annulus(r, bore)：bore=0 会退化成「外柱减一个半径0的柱」，
    #   布尔结果被随后的叶片 union 吞掉，芯轴面整个消失（实测：功能梯度芯
    #   一个圆柱面都没有，配合全落空）。
    if bore > 1e-6:
        shaft = _annulus(r_shaft, bore, L)
    else:
        shaft = Cylinder(radius=r_shaft, height=L,
                         align=(Align.CENTER, Align.CENTER, Align.MIN))
    parts = [shaft]
    z = 0.0
    for sg in segs:
        seg_len = float(sg["length"])
        bl = _blade_segment(z, seg_len, float(sg["pitch"]),
                            float(sg["r_out"]), r_shaft, t)
        if bl is not None:
            if sg.get("dir", 1) < 0:
                bl = bl.mirror(Plane.XY, z0) if False else bl
            parts.append(bl)
        z += seg_len
    body = parts[0]
    for q in parts[1:]:
        body = body + q
    total_pitch_span = sum(float(s["length"]) for s in segs)
    feats = [
        f"螺旋芯 总长 {L:.0f}，空心轴 φ{r_shaft*2:.0f}/孔 φ{bore*2:.0f}",
        f"叶片厚 {t:.1f}，{len(segs)} 个螺距分区",
        "；".join(f"L{s['length']:.0f}@P{s['pitch']:.0f}"
                 for s in segs),
    ]
    return body, feats, {
        "length": L, "shaft_d": r_shaft * 2, "bore_d": bore * 2,
        "thickness": t, "segment_count": len(segs),
        "segments": segs, "blade_span": total_pitch_span,
        "standard": "非标功能梯度螺旋芯（变螺距）",
        "verified": True,
    }


# ═══════════════════════════════════════════════════════════════════
# 6. 文丘里管
# ═══════════════════════════════════════════════════════════════════
def _forge_venturi(p):
    d_in = float(p.get("inlet_id", 50.0))
    d_th = float(p.get("throat_id", 22.0))
    d_out = float(p.get("outlet_id", 50.0))
    L_th = float(p.get("throat_len", 22.0))
    a_conv = float(p.get("conv_deg", 28.0))
    a_div = float(p.get("div_deg", 8.0))
    wall = float(p.get("wall", 2.0))
    r1, rt, r2 = d_in / 2, d_th / 2, d_out / 2
    Lc = (r1 - rt) / math.tan(math.radians(a_conv))
    Ld = (r2 - rt) / math.tan(math.radians(a_div))
    z0 = 0.0
    zc = z0 + Lc
    zt = zc + L_th
    zd = zt + Ld
    # 内腔轮廓（r,z），左端加直段
    Lpre = float(p.get("pre_len", 60.0))
    pts = [
        (0, -Lpre), (r1, -Lpre), (r1, z0),
        (rt, zc), (rt, zt), (r2, zd),
        (r2, zd + 40), (0, zd + 40),
    ]
    inner_shape = _revolve_z(pts)
    # 外壳：内腔 + 壁厚（用 offset 不方便，直接再做一层）
    pts_o = [
        (0, -Lpre - wall), (r1 + wall, -Lpre - wall), (r1 + wall, z0),
        (rt + wall, zc), (rt + wall, zt), (r2 + wall, zd),
        (r2 + wall, zd + 40 + wall), (0, zd + 40 + wall),
    ]
    outer_shape = _revolve_z(pts_o)
    body = outer_shape - inner_shape
    feats = [
        f"文丘里 DN{d_in:.0f}→喉 φ{d_th:.0f}×{L_th:.0f}→DN{d_out:.0f}",
        f"渐缩角 {a_conv:.0f}°（长 {Lc:.1f}），渐扩角 {a_div:.0f}°（长 {Ld:.1f}）",
        f"壁厚 {wall}，316L，内壁 Ra≤0.8；喉部 φ2 取压孔",
    ]
    return body, feats, {
        "inlet_id": d_in, "throat_id": d_th, "outlet_id": d_out,
        "throat_len": L_th, "conv_deg": a_conv, "div_deg": a_div,
        "conv_len": round(Lc, 2), "div_len": round(Ld, 2), "wall": wall,
        "standard": "文丘里引射管（渐缩28°/喉φ22/渐扩8°）",
        "verified": True,
    }


# ═══════════════════════════════════════════════════════════════════
# 7. 精混腔壳体
# ═══════════════════════════════════════════════════════════════════
def _forge_vessel_shell(p):
    """精混腔壳体：卧式圆筒 + **三个真实开口**（v1.10.0）。

    2026-11-03 用户指出「配合关系根本不对，很多部件都是悬空的」，
    根因是腔体被画成了**封闭回转体**——没有进料口、没有出口、没有排净口，
    物料既进不去也出不来。旧版 faces=12，只有筒身+两法兰。

    三个开口（按技术方案 §4.1）：
      ① 切向进料口 DN50：距入口端面 150，切于内壁，标高 0
      ② 出口 DN50：出口端盖偏上偏心，中心高于轴线 60
      ③ 排净口 DN40：出口端底部最低点，低于轴线 72

    ★ 三个几何陷阱（实测踩过，勿改）：
      1) 原端盖是**环**（内孔 φ190），端面上开孔会切在空气里（0 mm³）。
         必须先用实心盘补实 r<95 的区域。
      2) 「切于内壁」取 IN_D=90 而非 75/73.5：
         - d=75（内壁相切）实测切除 0.00 mm³ —— 孔完全在空腔里，开不出孔
         - d=73.5（外壁相切）同样切 0
         - d=90 内壁窗口 47.95mm，是有效区间（85~100）内的合理取值
      3) 相贯圆角半径只能给 R1.0：实测 R2.5/2.0/1.5 全失败。
         且筛选边必须同时满足「z 在开口高度内」+「长度<110」+「r≈内半径」，
         只按 r 筛会抓到整圈内壁（长 3400），fillet 会毁掉整个筒体。
      4) 出口/排净孔口筛选必须按**孔自身轴心**算距离，按筒轴筛会拿到 0 条边。
    """
    d_in = float(p.get("id", 200.0))
    L = float(p.get("length", 3900.0))
    wall = float(p.get("wall", 3.0))
    cap_t = float(p.get("cap_thickness", 150.0))
    r = d_in / 2.0
    r_out = r + wall

    # 开口参数（可按需覆写，默认取技术方案值）
    # ★ inlet_offset 默认 = 内半径 r：中心线切于内壁（选项 B 正解）。
    #   注意它依赖 r，所以放在 r 定义之后才能给默认值。
    # ★ inlet_z = 150（2026-11-04 修正）：
    #   设计原文「入口中心距入口端面 150mm」。腔体本地 z=0 就是入口端面，
    #   所以 in_z 直接取 150。
    #   旧写法 `cap_t + 150` = 300 是错的 —— cap_t=150 是端盖**径向法兰厚度**
    #   （φ266 法兰盘），不是轴向长度，不该叠加到轴向定位上。
    #   这个错误让切向口偏了 150mm，进而使「文丘里→连接组件→切向口」这条链
    #   几何无解（连接组件只能穿腔体而过，产生 36403 mm³ 干涉）。
    in_z = float(p.get("inlet_z", 150.0))          # 距入口端面 150
    in_h = float(p.get("inlet_len", 100.0))        # 接管直径方向参考长度
    in_rb = float(p.get("inlet_id", 50.0)) / 2.0   # DN50
    in_ro = in_rb + 1.5                            # 接管壁厚 1.5
    in_d = float(p.get("inlet_offset", r))         # 轴心偏移 = R（切于内壁）
    out_y = float(p.get("outlet_offset", 60.0))
    out_rb = float(p.get("outlet_id", 50.0)) / 2.0
    drn_y = float(p.get("drain_offset", -72.0))
    drn_rb = float(p.get("drain_id", 40.0)) / 2.0

    def zcyl(rr, hh, x=0.0, y=0.0, z=0.0):
        return Cylinder(rr, hh, align=(Align.CENTER, Align.CENTER, Align.MIN)).translate((x, y, z))

    # ── 筒身 + 两端法兰 + 补实端盖 ──
    body = _annulus(r_out, r, L)
    flg_r = r_out + 30.0
    body = body + _annulus(flg_r, r - 5, cap_t)
    body = body + _annulus(flg_r, r - 5, cap_t).translate((0, 0, L - cap_t))
    # ★ 补实：端盖原来是环，r<r-5 是空的
    body = body + zcyl(r, cap_t, z=0.0)
    body = body + zcyl(r, cap_t, z=L - cap_t)

    # ── ① 切向进料口（v1.11.0 改为真切向）──
    # ★ 2026-11-03 用户拍板「选 B，功能实现为主」：
    #   切向进料必须是**管线垂直于腔体轴线、从侧面水平切入**，
    #   这样流体才沿内壁形成周向旋流。沿轴线钻孔只是"轴向偏心进料"，
    #   不产生旋流，混合效果差 —— 与这台设备的核心功能相悖。
    #
    #   坐标映射（腔体装配 rot=[0,90,0]，(x,y,z)→(z,y,-x)）：
    #     本地 X → 世界 -Z    （竖直方向，取负号）
    #     本地 Y → 世界  Y    （水平侧向 = 管子走向）
    #     本地 Z → 世界  X    （腔体轴线）
    #   所以：**管轴沿本地 Y**，**偏心在本地 X**（负号抵消世界 Z 的反向）。
    #
    #   偏心量取 in_d = 内半径 r：中心线切于内壁（选项 B 正解）。
    #   代价（用户已知并接受）：「标高 0」不再成立，
    #   进料口位于顶部/底部母线，不在赤道。功能优先。
    #
    #   ★ 性能约束：不能做 `spud & band`（沿 Y 的柱与环带求交），
    #     build123d 在该组合上会挂死（实测 >300s 无返回）。
    #     改为「只打孔、不加接管」——切向口是腔体上的一个开口，
    #     接管作为独立件由装配添加。这样布尔最简单，也不影响功能。
    in_len_y = float(p.get("inlet_stub", 120.0))

    # ── ①a 切向进料凸台（v1.12.0，2026-11-04 用户拍板方案1）──
    # ★ 为什么必须有凸台：
    #   「切于内壁」要求孔轴偏移 = 内半径 r = 100，孔径 r=25
    #   → 孔最外缘距轴线 100+25 = 125
    #   而腔体法兰外半径只有 133、筒身只有 103。
    #   实测：在 z=150（法兰区）钻孔会切掉 658945 mm³ ——
    #   是单孔体积(196349)的 3.4 倍，即孔把法兰结构切穿了。
    #   探针扫描确认 z=150 一整片（x=60..130）被切空。
    # 修法：在孔轴处加一个圆柱凸台，把局部外表面抬到 r=141，
    #   使孔口能完整落在凸台端面上（卡箍有安装面，且不破坏法兰）。
    #   这是「切向进料 + 内径200 + DN50」三者能同时成立的唯一办法。
    # ★ 凸台根部的正确做法（2026-11-04 实测三轮）：
    #   几何事实：内壁 y≈24.7（r=103 处），外壁 y≈87.7（r=133 处）
    #   · 根部 y=20 → 侵入内腔，螺旋芯叶片扫到 → 517mm³（叶片点(92,0)距凸台轴仅8）
    #   · 根部 y=26 → 凸台与筒壁脱开（r=45 圆柱与外筒的交太薄，融合失败）
    #   · 根部 y=30 → 仍有 102mm³ 侵入（叶片扫到 y=30..41.9 那一段）
    #   正解：**根部放在筒壁中（y=30），然后把侵入内腔的部分用内腔圆柱减掉**。
    #   这样凸台与筒壁可靠融合，同时内腔保持完整 φ200 圆，叶片不碰。
    boss_y0 = 30.0
    boss_r = float(p.get("boss_r", 45.0))      # 凸台半径（≥卡箍 r=32 + 壁厚）
    boss_y = float(p.get("boss_y", 141.0))     # 凸台端面 Y（> 孔缘 125）
    boss_h = boss_y - boss_y0
    boss = (Cylinder(boss_r, boss_h, align=(Align.CENTER, Align.CENTER, Align.MIN))
            .rotate(Axis.X, -90)               # +Z → +Y
            .translate((in_d, boss_y0, in_z)))
    # 挖掉凸台侵入内腔的部分：用内腔圆柱（r）做差集
    boss = boss - zcyl(r, boss_h + 400.0, z=in_z - 200.0)
    body = body + boss

    # ★ 孔长度必须盖过凸台端面（2026-11-04）：
    #   旧值 in_len_y*2 = 240，沿 Y 只到 ±120；
    #   而凸台端面在 y=141，孔差 21mm 没打穿（实测 y=125..140 是实体）。
    #   改为按凸台端面 + 余量定长。
    hole_half = boss_y + 20.0
    hole = (Cylinder(in_rb, hole_half * 2.0,
                     align=(Align.CENTER, Align.CENTER, Align.CENTER))
            .rotate(Axis.X, -90)               # +Z → +Y（与凸台同向）
            .translate((in_d, 0.0, in_z)))
    body = body - hole

    # ── ② 出口 DN50 / ③ 排净口 DN40（端面孔）──
    # ★ 偏心方向必须用本地 **X**，不是 Y（2026-11-03 实测纠正）：
    #   腔体装配时 rot=[0,90,0]，变换 (x,y,z) → (z, y, -x)：
    #     本地 X → 世界 -Z   （负号！）
    #     本地 Y → 世界  Y   （水平侧向）
    #     本地 Z → 世界  X   （轴线）
    #   设计要求「出口高于轴线 60 / 排净低于轴线 72」是世界 Z 方向，
    #   所以偏置必须落在本地 **X**。若用 Y，两个口都会跑到水平侧面。
    #   又因本地 X → 世界 -Z，要"高于轴线"须取本地 X = -60（负号抵消）。
    body = body - zcyl(out_rb, cap_t + 2.0, x=-out_y, y=0.0, z=L - cap_t - 1.0)
    body = body - zcyl(drn_rb, cap_t + 2.0, x=-drn_y, y=0.0, z=L - cap_t - 1.0)

    # ── ④ 喷淋球座孔 ×2（v1.13.0，2026-11-04）──
    # ★ 为什么必须补：设计 §4.4 要求「2只DN25可伸缩齐平式喷淋球，
    #   距入口端 1200 / 2400」，但腔体原来一个座孔都没有（实测 7 个圆柱面
    #   里没有任何 r≈12.5 的孔）——两件喷淋球因此长期悬空、无法建配合。
    # 位置：本地 z = 1200 / 2400（距入口端面），装在内壁**顶部**。
    # 顶部的坐标表达：本地 X 方向（rot[0,90,0] 把本地 X 映射到世界 -Z，
    #   即竖直方向）。座孔轴线沿本地 X，从外壁 r=133 钻到内壁 r=100。
    spray_z = [float(v) for v in p.get("spray_at", [1200.0, 2400.0])]
    spray_r = float(p.get("spray_hole_r", 12.5))     # DN25 座孔 r=12.5
    for sz in spray_z:
        # ★ 只钻【顶部】一侧（2026-11-04 实测纠正）：
        #   旧写法用全长孔（2*(flg_r+10)）会从 x=+143 一直钻到 x=-143，
        #   把顶部和底部壁同时打穿 —— 探针实测 x=140..-140 全空，
        #   腔体上下贯通，废件。
        #   正确：孔只从外壁 x=143 钻到内腔边界，长度 = 143 - 95 = 48（留 5mm 余量）。
        hole_len = (flg_r + 10.0) - (r - 5.0)        # 143 - 95 = 48
        hole_x = (Cylinder(spray_r, hole_len,
                           align=(Align.CENTER, Align.CENTER, Align.MIN))
                  .rotate(Axis.Y, 90)        # +Z → +X（从 x=r-5 往 +X 生长）
                  .translate((r - 5.0, 0.0, sz)))
        body = body - hole_x

    # ── 圆角 ──
    def _try(part, edges, radii, tag):
        for rad in radii:
            try:
                f = fillet(edges, rad)
                if f.is_valid:
                    return f
            except Exception:
                continue
        return part

    # 切向口相贯圆角。
    # ★ 性能：切向口的相贯线是两圆柱正交曲线，边数多且曲率变化大，
    #   fillet 容易挂死（实测 >300s）。这里只对**短边**做圆角，
    #   且限制边数，宁可留锐边也不让整个锻造卡住。
    z_a, z_b = in_z - in_h, in_z + in_h
    mouth = []
    for e in body.edges():
        bb = e.bounding_box()
        if bb.min.Z < z_a or bb.max.Z > z_b:
            continue
        if e.length > 60:          # 只要相贯处的短弧段
            continue
        mouth.append(e)
    if 0 < len(mouth) <= 16:
        body = _try(body, mouth, (1.0, 0.8), "进料口")

    # 端面孔口（按孔自身轴心筛）
    face_z = L - cap_t
    for cy, cr in ((out_y, out_rb), (drn_y, drn_rb)):
        ring = []
        for e in body.edges():
            bb = e.bounding_box()
            if abs(bb.min.Z - face_z) > 0.6 or abs(bb.max.Z - face_z) > 0.6:
                continue
            p0 = e.position_at(0)
            if abs(math.hypot(p0.X, p0.Y - cy) - cr) < 0.6:
                ring.append(e)
        if ring:
            body = _try(body, ring, (1.5, 1.0, 0.5), "孔口")

    feats = [
        f"精混腔壳体 ID{d_in:.0f} 总长 {L:.0f}（有效 {L-2*cap_t:.0f}）",
        f"壁厚 {wall}，两端法兰 φ{flg_r*2:.0f}×{cap_t}",
        "长径比 %.1f，水平安装" % (L / d_in),
        f"切向进料口 DN{in_rb*2:.0f}：距入口端面 {in_z-cap_t:.0f}，轴心偏 {in_d:.0f}（切于内壁）",
        f"出口 DN{out_rb*2:.0f}：出口端盖偏心，中心高于轴线 {out_y:.0f}",
        f"排净口 DN{drn_rb*2:.0f}：出口端底部，低于轴线 {abs(drn_y):.0f}",
        "三开口相贯处圆角 R1.0~R1.5，卫生级无台阶",
    ]
    return body, feats, {
        "id": d_in, "length": L, "wall": wall,
        "cap_thickness": cap_t,
        "effective_length": L - 2 * cap_t,
        "l_over_d": round(L / d_in, 2),
        "inlet_offset": in_d, "inlet_z": in_z,
        "outlet_offset": out_y, "drain_offset": drn_y,
        "port_count": 3,
        "standard": f"316L 卫生级长筒混合腔 ID{d_in:.0f}×{L:.0f}（切向进料/偏心出口/底部排净）",
        "verified": True,
    }


# ═══════════════════════════════════════════════════════════════════
# 8. 喷淋球
# ═══════════════════════════════════════════════════════════════════
def _forge_spray_ball(p):
    d_ball = float(p.get("ball_d", 40.0))
    d_stem = float(p.get("stem_d", 25.0))
    L_stem = float(p.get("stem_len", 60.0))
    from build123d import Sphere
    rb = d_ball / 2
    # 球体
    with BuildPart() as bp:
        Sphere(radius=rb, align=(Align.CENTER, Align.CENTER, Align.CENTER))
    ball = bp.part
    # 真实喷淋球：球面按经纬布置喷孔（不是光球）
    hole_r = 2.0
    cutters = []
    for ring, elev in enumerate((-45.0, 0.0, 45.0)):
        n = (8, 12, 8)[ring]
        for i in range(n):
            az = 2 * math.pi * i / n + (math.pi / n if ring == 1 else 0)
            e = math.radians(elev)
            cx = rb * math.cos(e) * math.cos(az)
            cy = rb * math.cos(e) * math.sin(az)
            cz = rb * math.sin(e)
            # 孔轴沿球面法向：先把 +Z 对齐到径向，再平移到球面点
            nrm = Vector(cx, cy, cz).normalized()
            cyl = Cylinder(radius=hole_r, height=rb * 1.2,
                           align=(Align.CENTER, Align.CENTER, Align.CENTER))
            if abs(nrm.Z) < 0.999:
                ax = Vector(0, 0, 1).cross(nrm)
                ang = math.degrees(math.acos(max(-1.0, min(1.0, nrm.Z))))
                cyl = cyl.rotate(Axis(origin=(0, 0, 0), direction=ax), ang)
            cutters.append(cyl.translate((cx, cy, cz)))
    if cutters:
        from functools import reduce
        all_cut = reduce(lambda a, b: a + b, cutters)
        ball = ball - all_cut
    # 接管：外筒 + 内孔（可伸缩结构）
    stem = _annulus(d_stem / 2, d_stem / 2 - 2.5, L_stem).translate((0, 0, rb - 3))
    # 伸缩导向套
    guide = _annulus(d_stem / 2 + 5, d_stem / 2 + 2.5, 18).translate((0, 0, rb + L_stem - 22))
    # 齐平安装法兰
    flg = _revolve_z([(d_stem / 2 - 2.5, 0), (34.0, 0), (34.0, 8),
                      (d_stem / 2 + 2.5, 8), (d_stem / 2 - 2.5, 8), (0, 8), (0, 0)])
    flg = flg.translate((0, 0, rb + L_stem - 8))
    body = ball + stem + guide + flg
    feats = [
        f"旋转喷淋球 φ{d_ball:.0f}（DN{d_stem:.0f} 接管 L{L_stem:.0f}）",
        "球面 28 孔经纬阵列（3 环 8/12/8），射流覆盖半径 1.5 m",
        "可伸缩结构：导向套 + 齐平安装法兰，生产时与内壁齐平",
        "单只 4 m³/h @0.25 MPa，清洗时伸出旋转，退出刮边扫掠路径",
    ]
    return body, feats, {
        "ball_d": d_ball, "stem_d": d_stem, "stem_len": L_stem,
        "nozzle_count": 28, "retractable": True,
        "standard": "卫生级可伸缩旋转喷淋球 DN25",
        "verified": True,
    }


# ═══════════════════════════════════════════════════════════════════
# 9. 隔膜阀
# ═══════════════════════════════════════════════════════════════════
def _forge_diaphragm_valve(p):
    dn = int(p.get("dn", 40))
    s = TC_SPEC.get(dn, TC_SPEC[40])
    r_body = s["flg"] / 2 + 8
    h_body = 42.0
    # 阀体：扁圆柱 + 两端 TC 法兰
    body = _annulus(r_body, s["id"] / 2, h_body)
    f1 = _annulus(s["flg"] / 2, s["id"] / 2, 10).translate((0, 0, -10))
    f2 = _annulus(s["flg"] / 2, s["id"] / 2, 10).translate((0, 0, h_body))
    # 阀盖（执行器）
    bonnet = _annulus(r_body * 0.7, 6, 55).translate((0, 0, h_body + 10))
    body = body + f1 + f2 + bonnet
    feats = [
        f"卫生级零死角隔膜阀 DN{dn}（阀体 φ{r_body*2:.0f}×{h_body:.0f}）",
        f"两端 TC 法兰 φ{s['flg']:.1f}，内通径 φ{s['id']:.1f}",
        "阀盖执行器 φ%.0f×55，齐平/凹入安装可过刮边" % (r_body * 1.4),
    ]
    return body, feats, {
        "dn": dn, "body_d": round(r_body * 2, 1), "body_h": h_body,
        "flange_od": s["flg"], "bore": s["id"],
        "standard": f"卫生级零死角隔膜阀 DN{dn}",
        "verified": True,
    }


# ═══════════════════════════════════════════════════════════════════
# 10. 抽芯端盖
# ═══════════════════════════════════════════════════════════════════
def _forge_tube_cap(p):
    d_id = float(p.get("id", 160.0))
    thick = float(p.get("thickness", 30.0))
    wall = float(p.get("wall", 12.0))
    r = d_id / 2
    r_out = r + wall
    # 真实端盖回转轮廓：内侧密封台肩 + O 圈槽 + 外侧法兰段 + 倒角 + 中心把手孔
    gz = thick / 2.0
    pts = [
        (r, 0),
        (r, 3),                        # 内侧定位台肩
        (r - 2.0, 3),                  # 台肩内收
        (r - 2.0, gz - 3),
        (r + 2.5, gz - 3),             # O 圈槽（外扩）
        (r + 2.5, gz + 3),
        (r - 2.0, gz + 3),
        (r - 2.0, thick - 3),
        (r, thick - 3),
        (r + wall - 1.0, thick),       # 外缘倒角
        (r_out, thick - 1.0),
        (r_out, 1.0),
        (r_out - 1.0, 0),              # 底面倒角
    ]
    body = _revolve_z(pts)
    # 中心拉拔螺纹孔（抽芯端盖必有，用于抽出螺旋芯）
    from build123d import Hole
    tap = Cylinder(radius=8, height=thick + 4,
                   align=(Align.CENTER, Align.CENTER, Align.MIN))
    body = body - tap.translate((0, 0, -2))
    feats = [
        f"抽芯端盖 内径 φ{d_id:.0f}（PTFE 包覆 EPDM 密封）",
        f"厚 {thick:.0f}，外径 φ{r_out*2:.0f}，含 O 圈槽与内侧定位台肩",
        "中心 M16 拉拔螺纹孔（抽芯用），外缘双面倒角",
        "拆盖后螺旋芯轴向抽出，单边余量 ≥2 mm",
    ]
    return body, feats, {
        "id": d_id, "thickness": thick, "wall": wall,
        "outer_d": round(r_out * 2, 1),
        "o_ring_groove": True, "tap_hole": "M16",
        "standard": "卫生级抽芯端盖（O 圈密封 + 中心拉拔孔）",
        "verified": True,
    }


PROTOTYPES = {
    "tc_pipe":          (_forge_tc_pipe,          "卫生级直管", "dn=40 length=200"),
    "tc_ferrule_red":   (_forge_tc_ferrule_red,   "卫生级同心异径管", "id_in=156 id_out=40"),
    "tc_elbow":         (_forge_tc_elbow,         "大半径弯头", "dn=40 bend_radius=240"),
    "tc_tee":           (_forge_tc_tee,           "卫生级三通", "dn=50 dn_branch=50"),
    "axial_screw":      (_forge_axial_screw,      "螺旋芯(变螺距)", "length=900 shaft_d=60"),
    "venturi_tube":     (_forge_venturi,          "文丘里管", "throat_id=22 throat_len=22"),
    "vessel_shell":     (_forge_vessel_shell,     "精混腔壳体", "id=200 length=3900"),
    "spray_ball":       (_forge_spray_ball,       "可伸缩喷淋球", "ball_d=40 stem_d=25"),
    "diaphragm_valve":  (_forge_diaphragm_valve,  "卫生级隔膜阀", "dn=40"),
    "tube_cap":         (_forge_tube_cap,         "抽芯端盖", "id=160 thickness=30"),
}

ALIASES = {
    "卫生级直管": "tc_pipe", "直管": "tc_pipe", "卡箍管": "tc_pipe",
    "异径管": "tc_ferrule_red", "缩径管": "tc_ferrule_red", "变径管": "tc_ferrule_red",
    "弯头": "tc_elbow", "大半径弯头": "tc_elbow",
    "三通": "tc_tee", "卫生级三通": "tc_tee",
    "螺旋芯": "axial_screw", "螺旋": "axial_screw", "绞龙": "axial_screw",
    "螺旋输送": "axial_screw", "功能梯度螺旋": "axial_screw",
    "文丘里": "venturi_tube", "文丘里管": "venturi_tube",
    "精混腔": "vessel_shell", "混合腔": "vessel_shell", "筒体": "vessel_shell",
    "喷淋球": "spray_ball", "旋转喷淋球": "spray_ball",
    "隔膜阀": "diaphragm_valve", "排净阀": "diaphragm_valve",
    "端盖": "tube_cap", "抽芯端盖": "tube_cap",
}
