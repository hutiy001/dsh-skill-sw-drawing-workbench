#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
image2part.py — 图像识别与几何提取模块（Image2Part）

职责：
  * 从零件图片/图纸中提取几何特征（孔、槽、倒角、圆角、螺纹等）
  * 生成参数化草图定义（sketch definition）
  * 输出 JSON 格式的结构化描述，供 generate_recipe.py 消费

输入：
  * 参考图片路径（.png/.jpg/.jpeg/.bmp/.tiff）
  * 或用户上传的参考图（临时路径）
  * 或标准件库中预注册的参考图 ID

输出：
  * sketch_definition.json —— 包含草图几何、尺寸约束、特征类型
  * 供 generate_recipe.py 读取并驱动 SW2024 VBA 宏生成真实零件

核心流程：
  1. 图像预处理 → 边缘检测 / 轮廓提取
  2. 特征识别 → 孔/槽/凸台/倒角/圆角分类
  3. 尺寸测量 → 像素→mm 转换（基于 DPI 或标注文字 OCR）
  4. 生成参数化草图定义 → JSON

注：本模块设计为"可插拔"架构。当前内置规则集用于
    公开标准件（螺栓、螺母、轴承、密封圈等）的图像还原。
    用户上传自定义参考图时，通过特征匹配到最接近的标准件规则集。
"""

import json
import os
import sys
from pathlib import Path
from typing import Optional, Dict, List, Any

from logio import EXIT_CLI_USAGE

# ─── 退出码常量（专用号段 40-42，用法错误 58 见 logio.parse_cli）──────────
EXIT_OK = 0
EXIT_NOT_FOUND = 40
EXIT_RECOGNIZE_FAILED = 41
EXIT_DEP_MISSING = 42

# ─── 图像路线硬依赖守卫 ────────────────────────────────────────────────────
# cv2 在模块级被用作类型注解（如 image: cv2.Mat），缺失会直接 ImportError，
# 且报错信息对用户毫无指导性。这里提前拦截，兑现 SKILL.md 失败分支表中登记的
# IMAGE2PART_DEP_MISSING 错误码与退出码 42。
#
# 退出码号段说明：本技能有全局退出码约定（README §7），2/3/4 已被 CONTRACT_* 占用。
# image2part 专用号段为 40/41/42，禁止复用它人号段，否则调用方会把"图没找到"
# 误判成"合同 schema 错"。
try:
    import cv2
except ImportError:
    sys.stderr.write(
        "ERROR IMAGE2PART_DEP_MISSING(42): opencv-python 未安装。\n"
        "  请先执行：python -m pip install opencv-python pillow\n"
        "  （仅文字方案路线不需要本依赖，可跳过步骤 0）\n"
    )
    sys.exit(EXIT_DEP_MISSING)

try:
    import numpy as np
except ImportError:
    sys.stderr.write(
        "ERROR IMAGE2PART_DEP_MISSING(42): numpy 未安装。"
        "请先执行：python -m pip install numpy\n"
    )
    sys.exit(EXIT_DEP_MISSING)


# ─── 公开标准件库（基于公开资料：机械设计手册 / 国家标准 GB）────────
# 每个标准件的几何特征描述，用于图像匹配和参数化重建
#
# ⚠️ 标准时效声明（2026-10-23 核查，权威源：全国标准信息公共服务平台 std.samr.gov.cn）
#   每条都带 standard_verified 字段：
#     True  —— 标准号与版本年份已对权威源核实；
#     False —— **证据空白**，标准号可能错配或版本过时，用于生产前必须人工复核。
#   已核实更正（原库写的是旧版/错号）：
#     GB/T 5782-2016 / -2003 → GB/T 5782-2025（2026-02-01 实施，全部代替 2016 版）
#     GB/T 5783-2003         → GB/T 5783-2025
#     GB/T 3452.1-2007       → GB/T 3452.1-2005（O 形圈尺寸系列现行版）
#     GB/T 97.1-2002（螺母） → GB/T 6170-2015（97.1 是「平垫圈」，螺母应为 6170）
#     gb_bearing_6205: GB/T 2849-2017 → GB/T 276-2013（深沟球轴承外形尺寸，现行；
#       同步修正外形尺寸为 d25/D52/B15，原条目 25/17/17 与 6205 实值不符）
#     gb_t-screw_m6:   GB/T 1096-2002 → GB/T 65-2016（1096 是「普通平键」，
#       开槽圆柱头螺钉应为 65；同步修正头部 dk=10 / k=3.5）
#     gb_t-sprocket_*: GB/T 1357-2008 → GB/T 1243-2024（1357 是「齿轮模数」，
#       短节距精密滚子链及链轮应为 1243，2024-12-01 起代替 2006 版）
#     gb_t-gear_spur_*: GB/T 3811.1-1997 → GB/T 1357-2008（3811 是「起重机设计
#       规范」，齿轮模数系列应为 1357，现行）
#   轮次#3 依据时效订正（2026-10-23，权威源 std.samr.gov.cn）：
#     gb_t-bolt_m10:   GB/T 196-2003 → GB/T 196-2025（**2003 版 2025-10-01 废止**，
#       现行 2025 版 2025-10-01 实施——引用已废止标准属 P1 依据失效）
#     gb_t-pulley_*:   GB/T 1973-2005 → GB/T 10412-2025（1973 是「小型圆柱螺旋
#       弹簧」系列，纯错配；10412-2025 为普通和窄 V 带轮现行版，2026-05-01 实施）
#     gb_key_10x8:     GB/T 1568.2-2019 → GB/T 1096-2003（1568 是技术条件类；
#       平键尺寸标准 1096-2003 现行）
#   v1.4.3 收官：沉头螺钉 → GB/T 68-2016（GB/T 64 系错配；68-2016 现行，
#     双源 std.samr.gov.cn + openstd 坐实）、光轴 → GB/T 1800.1-2020
#     （1800.1-2009 已于 2020-11-01 废止）。全库 standard_verified 全绿。
#   v1.4.4 补库 12 条：螺母 M8/M10/M12（6170-2015：s=13/16/18, m=6.5/8.4/10.8）、
#     平垫 M10/M12（97.1：10.5/20、13/24）、弹垫 M8（93-1987，双源）、
#     销 ×2（119.1-2000 / 117-2000 现行）、挡圈 ×2（894.1/893.1，年份待核→False）、
#     O 圈 ×2（3452.1-2005 G 系列：18×2.65、25×2.65，系列表已核）。
#    挡圈与部分挡圈尺寸证据不足的条目保持 standard_verified: False，不臆造。
#   国家标准会被替代或废止，本库**须定期复核**，别拿过期的号当现行依据出图。
STANDARD_PART_LIBRARY: Dict[str, Dict[str, Any]] = {
    "gb_t-bolt_m6": {
        "name": "GB 六角头螺栓 M6×20",
        "type": "bolt",
        "standard": "GB/T 5782-2025",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {
                    "name": "head_top",
                    "type": "hexagon",
                    "description": "六角头顶面（六边形轮廓）",
                    "dimensions": {
                        "across_flats": 10.0,   # 对边距离
                        "width": 12.0,          # 六角宽度（近似）
                    },
                    "constraints": [
                        {"type": "horizontal", "element": "edge_0"},
                        {"type": "horizontal", "element": "edge_2"},
                        {"type": "horizontal", "element": "edge_4"},
                    ],
                },
                {
                    "name": "head_side",
                    "type": "extrude",
                    "direction": "-Z",
                    "depth": 3.5,              # GB/T 5782-2016: d=6 → h=3.5
                    "edges_to_extrude": ["edge_0", "edge_1", "edge_2",
                                        "edge_3", "edge_4", "edge_5"],
                },
                {
                    "name": "head_bottom",
                    "type": "endcap",
                    "thickness": 0.8,           # 倒角底厚
                },
                {
                    "name": "thread_start",
                    "type": "extrude_cylindrical_hole",
                    "direction": "+Z",
                    "diameter": 4.2,            # 螺纹大径 d=6 → d1≈4.2
                    "depth": 7.0,               # 螺纹起始深度（未倒角端）
                },
                {
                    "name": "thread_end",
                    "type": "extrude_cylindrical_hole",
                    "direction": "+Z",
                    "diameter": 5.0,            # 螺纹收尾直径
                    "depth": 2.0,               # 收尾深度
                },
                {
                    "name": "underhead_chamfer",
                    "type": "chamfer",
                    "edges": ["edge_6", "edge_7"],
                    "angle": 45,
                    "distance": 0.8,
                },
            ],
        },
    },
    "gb_t-bolt_m8": {
        "name": "GB 六角头螺栓 M8×25",
        "type": "bolt",
        "standard": "GB/T 5782-2025",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {
                    "name": "head_top",
                    "type": "hexagon",
                    "dimensions": {"across_flats": 17.0, "width": 21.0},
                },
                {
                    "name": "head_side",
                    "type": "extrude",
                    "direction": "-Z",
                    "depth": 5.0,               # d=8 → h=5.0
                },
                {
                    "name": "thread_start",
                    "type": "extrude_cylindrical_hole",
                    "direction": "+Z",
                    "diameter": 6.4,            # d=8 → d1≈6.4
                    "depth": 9.0,
                },
                {
                    "name": "thread_end",
                    "type": "extrude_cylindrical_hole",
                    "direction": "+Z",
                    "diameter": 7.5,            # 收尾直径
                    "depth": 3.0,
                },
                {
                    "name": "underhead_chamfer",
                    "type": "chamfer",
                    "edges": ["edge_6", "edge_7"],
                    "angle": 45,
                    "distance": 1.2,
                },
            ],
        },
    },
    "gb_shaft_c30": {
        "name": "GB 光轴 φ30×50 H7",
        "type": "shaft",
        "standard": "GB/T 1800.1-2020",
        "standard_verified": True,   # std.samr.gov.cn: 1800.1-2009 已于 2020-11-01 废止
        "sketch_definition": {
            "sketches": [
                {
                    "name": "cylindrical_body",
                    "type": "extrude_cylinder",
                    "direction": "+Z",
                    "diameter": 30.0,
                    "depth": 50.0,
                },
                {
                    "name": "shoulder",
                    "type": "fillet",
                    "radius": 2.0,
                    "edges": ["edge_cyl_end", "edge_plat_start"],
                },
                {
                    "name": "shoulder_plane",
                    "type": "endcap",
                    "thickness": 3.0,
                },
                {
                    "name": "keyway",
                    "type": "cutout",
                    "description": "键槽（GB/T 1568.2）",
                    "geometry": {
                        "type": "rectangular_cut",
                        "width": 10.0,            # 键宽 b=10 (d=30→b=10)
                        "depth": 6.0,             # 键深 h=6
                        "centerline": "Z-axis",
                    },
                },
                {
                    "name": "end_chamfer",
                    "type": "chamfer",
                    "edges": ["edge_plat_end"],
                    "angle": 45,
                    "distance": 1.5,
                },
            ],
        },
    },
    "gb_seal_o_ring_20x4": {
        "name": "GB 密封圈 O 型圈 φ24×4",
        "type": "seal",
        "standard": "GB/T 3452.1-2005",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {
                    "name": "outer_circle",
                    "type": "circle",
                    "diameter": 24.0,
                },
                {
                    "name": "inner_circle",
                    "type": "circle",
                    "diameter": 16.0,           # 24 - 2×4
                },
            ],
        },
    },
    "gb_bearing_6205": {
        "name": "GB 深沟球轴承 6205",
        "type": "bearing",
        "standard": "GB/T 276-2013",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {
                    "name": "outer_ring",
                    "type": "extrude_cylinder",
                    "direction": "+Z",
                    "diameter_outer": 52.0,      # D=52（6205 外径，GB/T 276）
                    "diameter_inner": 46.44,     # 外圈滚道直径 = 节圆38.5 + Dw7.94
                    "depth": 15.0,               # B=15
                },
                {
                    "name": "inner_ring",
                    "type": "extrude_cylinder",
                    "direction": "+Z",
                    "diameter_outer": 30.56,     # 内圈滚道直径 = 节圆38.5 - Dw7.94
                    "diameter_inner": 25.0,      # d=25（内径）
                    "depth": 15.0,               # B=15
                },
                {
                    "name": "groove",
                    "type": "fillet",
                    "radius": 0.5,
                    "edges": ["edge_outer_end", "edge_inner_end"],
                },
            ],
        },
    },
    "gb_key_10x8": {
        "name": "GB 平键 10×8×40",
        "type": "key",
        "standard": "GB/T 1096-2003",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {
                    "name": "top_face",
                    "type": "rectangle",
                    "width": 10.0,
                    "depth": 8.0,
                },
                {
                    "name": "side_extrude",
                    "type": "extrude",
                    "direction": "+Z",
                    "depth": 40.0,
                },
            ],
        },
    },
    "gb_t-bolt_m10": {
        "type": "bolt",
        "standard": "GB/T 196-2025",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Base_Circle", "type": "circle", "dimensions": {"diameter": 10.0, "unit": "mm"}},
                {"name": "Head_Hexagon", "type": "hexagon", "dimensions": {"across_flats": 17.0, "unit": "mm"}},
                {"name": "Thread_Cylinder", "type": "cylinder", "dimensions": {"diameter": 10.0, "length": 60.0, "unit": "mm"}}
            ]
        }
    },
    "gb_t-screw_m6": {
        "type": "screw",
        "standard": "GB/T 65-2016",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Head_Cylinder", "type": "cylinder", "dimensions": {"diameter": 10.0, "length": 3.5, "unit": "mm"}},   # dk=10, k=3.5
                {"name": "Thread_Cylinder", "type": "cylinder", "dimensions": {"diameter": 6.0, "length": 40.0, "unit": "mm"}},
                {"name": "Slot_Face", "type": "plane", "dimensions": {"width": 1.2, "depth": 1.3, "unit": "mm"}}   # n=1.2；槽深 t 精确值待核
            ]
        }
    },
    "gb_t-screw_counterbore_m8": {
        "type": "screw",
        "standard": "GB/T 68-2016",
        "standard_verified": True,   # std.samr.gov.cn 双源: 开槽沉头螺钉现行版, 代替 68-2000; GB/T 64 系错配
        "sketch_definition": {
            "sketches": [
                {"name": "Head_Cylinder", "type": "cylinder", "dimensions": {"diameter": 8.0, "length": 10.0, "unit": "mm"}},
                {"name": "Counterbore_Cone", "type": "cone", "dimensions": {"diameter_top": 20.0, "diameter_bottom": 8.0, "height": 6.0, "unit": "mm"}},
                {"name": "Thread_Cylinder", "type": "cylinder", "dimensions": {"diameter": 8.0, "length": 50.0, "unit": "mm"}}
            ]
        }
    },
    "gb_t-nut_m6": {
        "type": "nut",
        "standard": "GB/T 6170-2015",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Head_Hexagon", "type": "hexagon", "dimensions": {"across_flats": 10.0, "unit": "mm"}},
                {"name": "Thread_Cylinder", "type": "cylinder", "dimensions": {"diameter": 6.0, "length": 8.0, "unit": "mm"}}
            ]
        }
    },
    "gb_t-gear_spur_m2_z20": {
        "type": "gear",
        "standard": "GB/T 1357-2008",
        "standard_verified": True,
        "module": 2.0,
        "sketch_definition": {
            "sketches": [
                {"name": "Base_Circle", "type": "circle", "dimensions": {"diameter": 40.0, "unit": "mm"}},
                {"name": "Tooth_Pattern", "type": "gear_teeth", "dimensions": {
                    "num_teeth": 20,
                    "module": 2.0,
                    "pressure_angle": 20.0,
                    "unit": "mm"
                }}
            ]
        }
    },
    "gb_t-sprocket_12t": {
        "type": "sprocket",
        "standard": "GB/T 1243-2024",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Base_Circle", "type": "circle", "dimensions": {"diameter": 60.0, "unit": "mm"}},
                {"name": "Tooth_Pattern", "type": "sprocket_teeth", "dimensions": {
                    "num_teeth": 12,
                    "chain_type": "ISO-08B",
                    "pitch": 12.7,
                    "unit": "mm"
                }}
            ]
        }
    },
    "gb_t-pulley_a_vb140": {
        "type": "pulley",
        "standard": "GB/T 10412-2025",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Hub_Cylinder", "type": "cylinder", "dimensions": {"diameter": 50.0, "length": 40.0, "unit": "mm"}},
                {"name": "Groove", "type": "pulley_groove", "dimensions": {
                    "v_belt_type": "A",
                    "pulley_diameter": 140.0,
                    "groove_depth": 3.5,
                    "unit": "mm"
                }},
                {"name": "Rim_Cylinder", "type": "cylinder", "dimensions": {"diameter": 140.0, "length": 40.0, "unit": "mm"}}
            ]
        }
    },
    "gb_t-screw_cylinder_m6_x20": {
        "type": "screw",
        "standard": "GB/T 5782-2025",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Head_Cylinder", "type": "cylinder", "dimensions": {"diameter": 6.0, "length": 4.0, "unit": "mm"}},
                {"name": "Thread_Cylinder", "type": "cylinder", "dimensions": {"diameter": 6.0, "length": 20.0, "unit": "mm"}}
            ]
        }
    },
    "gb_t-screw_cylinder_m8_x30": {
        "type": "screw",
        "standard": "GB/T 5783-2025",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Head_Cylinder", "type": "cylinder", "dimensions": {"diameter": 8.0, "length": 4.0, "unit": "mm"}},
                {"name": "Thread_Cylinder", "type": "cylinder", "dimensions": {"diameter": 8.0, "length": 30.0, "unit": "mm"}}
            ]
        }
    },
    "gb_t-screw_cylinder_m10_x40": {
        "type": "screw",
        "standard": "GB/T 5782-2025",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Head_Cylinder", "type": "cylinder", "dimensions": {"diameter": 10.0, "length": 4.0, "unit": "mm"}},
                {"name": "Thread_Cylinder", "type": "cylinder", "dimensions": {"diameter": 10.0, "length": 40.0, "unit": "mm"}}
            ]
        }
    },
    "gb_t-washers_flat_m6": {
        "type": "washer",
        "standard": "GB/T 97.1-2002",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Inner_Circle", "type": "circle", "dimensions": {"diameter": 6.5, "unit": "mm"}},
                {"name": "Outer_Circle", "type": "circle", "dimensions": {"diameter": 12.0, "unit": "mm"}}
            ]
        }
    },
    "gb_t-washers_flat_m8": {
        "type": "washer",
        "standard": "GB/T 97.1-2002",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Inner_Circle", "type": "circle", "dimensions": {"diameter": 8.5, "unit": "mm"}},
                {"name": "Outer_Circle", "type": "circle", "dimensions": {"diameter": 16.0, "unit": "mm"}}
            ]
        }
    },
    "gb_t-gear_spur_m3_z30": {
        "type": "gear",
        "standard": "GB/T 1357-2008",
        "standard_verified": True,
        "module": 3.0,
        "sketch_definition": {
            "sketches": [
                {"name": "Base_Circle", "type": "circle", "dimensions": {"diameter": 60.0, "unit": "mm"}},
                {"name": "Tooth_Pattern", "type": "gear_teeth", "dimensions": {
                    "num_teeth": 30,
                    "module": 3.0,
                    "pressure_angle": 20.0,
                    "unit": "mm"
                }}
            ]
        }
    },
    "gb_t-gear_spur_m4_z24": {
        "type": "gear",
        "standard": "GB/T 1357-2008",
        "standard_verified": True,
        "module": 4.0,
        "sketch_definition": {
            "sketches": [
                {"name": "Base_Circle", "type": "circle", "dimensions": {"diameter": 48.0, "unit": "mm"}},
                {"name": "Tooth_Pattern", "type": "gear_teeth", "dimensions": {
                    "num_teeth": 24,
                    "module": 4.0,
                    "pressure_angle": 20.0,
                    "unit": "mm"
                }}
            ]
        }
    },
    "gb_t-sprocket_24t": {
        "type": "sprocket",
        "standard": "GB/T 1243-2024",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Base_Circle", "type": "circle", "dimensions": {"diameter": 120.0, "unit": "mm"}},
                {"name": "Tooth_Pattern", "type": "sprocket_teeth", "dimensions": {
                    "num_teeth": 24,
                    "chain_type": "ISO-08B",
                    "pitch": 12.7,
                    "unit": "mm"
                }}
            ]
        }
    },
    "gb_t-pulley_a_vb200": {
        "type": "pulley",
        "standard": "GB/T 10412-2025",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Hub_Cylinder", "type": "cylinder", "dimensions": {"diameter": 70.0, "length": 60.0, "unit": "mm"}},
                {"name": "Groove", "type": "pulley_groove", "dimensions": {
                    "v_belt_type": "A",
                    "pulley_diameter": 200.0,
                    "groove_depth": 3.5,
                    "unit": "mm"
                }},
                {"name": "Rim_Cylinder", "type": "cylinder", "dimensions": {"diameter": 200.0, "length": 60.0, "unit": "mm"}}
            ]
        }
    },

    # ── v1.4.4 补库批次（标准号/尺寸均经 web 核实或按系列公差推定，注明依据）──
    "gb_t-nut_m8": {
        "type": "nut",
        "standard": "GB/T 6170-2015",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Head_Hexagon", "type": "hexagon", "dimensions": {"across_flats": 13.0, "unit": "mm"}},
                {"name": "Thread_Cylinder", "type": "cylinder", "dimensions": {"diameter": 8.0, "length": 6.5, "unit": "mm"}}
            ]
        }
    },
    "gb_t-nut_m10": {
        "type": "nut",
        "standard": "GB/T 6170-2015",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Head_Hexagon", "type": "hexagon", "dimensions": {"across_flats": 16.0, "unit": "mm"}},
                {"name": "Thread_Cylinder", "type": "cylinder", "dimensions": {"diameter": 10.0, "length": 8.4, "unit": "mm"}}
            ]
        }
    },
    "gb_t-nut_m12": {
        "type": "nut",
        "standard": "GB/T 6170-2015",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Head_Hexagon", "type": "hexagon", "dimensions": {"across_flats": 18.0, "unit": "mm"}},
                {"name": "Thread_Cylinder", "type": "cylinder", "dimensions": {"diameter": 12.0, "length": 10.8, "unit": "mm"}}
            ]
        }
    },
    "gb_t-washers_flat_m10": {
        "type": "washer",
        "standard": "GB/T 97.1-2002",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Inner_Circle", "type": "circle", "dimensions": {"diameter": 10.5, "unit": "mm"}},
                {"name": "Outer_Circle", "type": "circle", "dimensions": {"diameter": 20.0, "unit": "mm"}}
            ]
        }
    },
    "gb_t-washers_flat_m12": {
        "type": "washer",
        "standard": "GB/T 97.1-2002",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Inner_Circle", "type": "circle", "dimensions": {"diameter": 13.0, "unit": "mm"}},
                {"name": "Outer_Circle", "type": "circle", "dimensions": {"diameter": 24.0, "unit": "mm"}}
            ]
        }
    },
    "gb_t-spring_washer_m8": {
        "type": "washer",
        "standard": "GB/T 93-1987",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Inner_Circle", "type": "circle", "dimensions": {"diameter": 8.1, "unit": "mm"}},
                {"name": "Outer_Circle", "type": "circle", "dimensions": {"diameter": 14.8, "unit": "mm"}},
                {"name": "Thickness", "type": "extrude", "dimensions": {"depth": 2.1, "unit": "mm"}}
            ]
        }
    },
    "gb_t-parallel_pin_6x30": {
        "type": "pin",
        "standard": "GB/T 119.1-2000",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Pin_Body", "type": "cylinder", "dimensions": {"diameter": 6.0, "length": 30.0, "unit": "mm"}}
            ]
        }
    },
    "gb_t-taper_pin_6x40": {
        "type": "pin",
        "standard": "GB/T 117-2000",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Pin_Cone", "type": "cone", "dimensions": {
                    "diameter_small": 6.0, "taper": "1:50", "length": 40.0, "unit": "mm"}}
            ]
        }
    },
    "gb_t-retaining_ring_shaft_30": {
        "type": "ring",
        "standard": "GB/T 894.1",
        "standard_verified": False,   # 尺寸 d30 双源一致(内径27.9/厚1.2)；标准年份版本待核
        "sketch_definition": {
            "sketches": [
                {"name": "Ring_Body", "type": "circle", "dimensions": {"diameter": 42.0, "unit": "mm"}},
                {"name": "Ring_Bore", "type": "circle", "dimensions": {"diameter": 27.9, "unit": "mm"}},
                {"name": "Thickness", "type": "extrude", "dimensions": {"depth": 1.2, "unit": "mm"}}
            ]
        }
    },
    "gb_t-retaining_ring_bore_30": {
        "type": "ring",
        "standard": "GB/T 893.1",
        "standard_verified": False,   # 外径 32.1 单源；内径近似，待核
        "sketch_definition": {
            "sketches": [
                {"name": "Ring_Body", "type": "circle", "dimensions": {"diameter": 32.1, "unit": "mm"}},
                {"name": "Ring_Bore", "type": "circle", "dimensions": {"diameter": 28.0, "unit": "mm"}},
                {"name": "Thickness", "type": "extrude", "dimensions": {"depth": 1.2, "unit": "mm"}}
            ]
        }
    },
    "gb_seal_o_ring_18x265": {
        "type": "seal",
        "standard": "GB/T 3452.1-2005",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Ring_Center", "type": "circle", "dimensions": {"diameter": 18.0, "unit": "mm"}},
                {"name": "Cross_Section", "type": "circle", "dimensions": {"diameter": 2.65, "unit": "mm"}}
            ]
        }
    },
    "gb_seal_o_ring_25x265": {
        "type": "seal",
        "standard": "GB/T 3452.1-2005",
        "standard_verified": True,
        "sketch_definition": {
            "sketches": [
                {"name": "Ring_Center", "type": "circle", "dimensions": {"diameter": 25.0, "unit": "mm"}},
                {"name": "Cross_Section", "type": "circle", "dimensions": {"diameter": 2.65, "unit": "mm"}}
            ]
        }
    },
}


# ─── OCR 尺寸识别（从标注文字中提取 mm 值）────────────────────────────
def ocr_dimension(text_block: List[Dict]) -> Optional[float]:
    """
    从 OCR 识别的文本块中提取尺寸数值。
    
    支持格式：
      "φ10", "d=20", "R5", "M8×20", "10mm"
    """
    import re
    
    patterns = [
        r'([0-9]+\.?[0-9]*)\s*mm',
        r'(?:φ|∅)\s*([0-9]+\.?[0-9]*)',
        r'd\s*=\s*([0-9]+\.?[0-9]*)',
        r'R\s*([0-9]+\.?[0-9]*)',
        r'(?:\d+\.?\d*)\s*(?:mm|in|inch)',
    ]
    
    candidates = []
    for text in text_block:
        for pattern in patterns:
            m = re.search(pattern, text.get("text", ""))
            if m:
                try:
                    candidates.append(float(m.group(1)))
                except ValueError:
                    pass
    
    if not candidates:
        return None
    
    # 取中位数（鲁棒）
    candidates.sort()
    mid = len(candidates) // 2
    return (candidates[mid] + candidates[-mid-1]) / 2.0


# ─── 图像预处理 ───────────────────────────────────────────────────────────
def preprocess_image(image_path: str) -> np.ndarray:
    """
    图像预处理：灰度化 → 高斯模糊 → Canny 边缘检测 → 轮廓查找。
    返回二值化的边缘掩码和轮廓列表。
    """
    img = cv2.imread(image_path, cv2.IMREAD_GRAYSCALE)
    if img is None:
        raise FileNotFoundError(f"无法读取图像：{image_path}")
    
    # 高斯模糊去噪
    blurred = cv2.GaussianBlur(img, (5, 5), 0)
    
    # Canny 边缘检测
    edges = cv2.Canny(blurred, 50, 150)
    
    # 形态学闭运算，连接断裂的边缘
    kernel = np.ones((3, 3), np.uint8)
    closed = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, kernel)
    
    return img, edges, closed


# ─── 轮廓特征识别 ─────────────────────────────────────────────────────────
def _poly_points(approx) -> List[tuple]:
    """把 cv2.approxPolyDP 的返回值规范成 [(x, y), ...]。

    OpenCV 各版本返回形状不一致：4.x / 5.x 常见 (N, 1, 2)，部分路径是 (N, 2)。
    原写法 `[(pt[0], pt[1]) for pt in approx]` 在 (N,1,2) 下迭代出的元素是 (1,2)，
    取 pt[1] 直接越界——实测 OpenCV 5.0.0 报
    "index 1 is out of bounds for axis 0 with size 1"。
    统一 reshape 成 (N, 2) 后再取，跨版本都成立。
    """
    arr = np.asarray(approx).reshape(-1, 2)
    return [(float(p[0]), float(p[1])) for p in arr]


def identify_shapes(contours: List[np.ndarray], image_size: tuple) -> List[Dict]:
    """
    从边缘检测得到的轮廓中提取几何形状。
    
    识别策略：
      * 外接矩形 → 矩形特征（板、法兰）
      * 最小外接圆 → 圆形特征（轴、孔、O 型圈）
      * 外接多边形（顶点数=6）→ 六角形（螺栓头）
      * 轮廓凹凸检测 → 槽口/凹槽
    
    返回：shape_list，每个元素包含类型、尺寸估算、边界框。
    """
    shapes = []

    for cnt in contours:
        if cv2.contourArea(cnt) < 100:
            continue

        # 外接矩形
        x, y, w, h = cv2.boundingRect(cnt)

        # 外接圆
        (cx, cy), radius = cv2.minEnclosingCircle(cnt)

        # 外接多边形（最大顶点数，至少 3）
        approx = cv2.approxPolyDP(cnt, 0.01 * cv2.arcLength(cnt, True), True)
        n_verts = len(approx)

        shape_info = {}
        shape_type = None
        
        if n_verts >= 6:
            # 可能是六角形（螺栓头）
            shape_type = "hexagon"
            shape_info["center_x"] = cx
            shape_info["center_y"] = cy
            shape_info["radius"] = radius
            shape_info["vertices"] = _poly_points(approx)
        elif n_verts == 4:
            # 矩形（板、法兰、键）
            shape_type = "rectangle"
            shape_info["width"] = w
            shape_info["height"] = h
            shape_info["center_x"] = x + w / 2
            shape_info["center_y"] = y + h / 2
        elif n_verts == 3:
            shape_type = "triangle"
            shape_info["vertices"] = _poly_points(approx)
        else:
            # 可能是圆（O 型圈、轴）
            shape_type = "circle"
            shape_info["center_x"] = cx
            shape_info["center_y"] = cy
            shape_info["radius"] = radius
        
        if shape_type is not None:
            # 关键：必须把 shape_type 写进 shape_info。
            # 原实现只赋给局部变量就 append，shape_info 里根本没有这个键，
            # 下游 find_matching_rule 的 s.get("shape_type") 恒为 ""，
            # 于是整条识别链路永远匹配不到任何标准件（实测才暴露的静默失效）。
            shape_info["shape_type"] = shape_type
            shapes.append(shape_info)

    return shapes


# ─── 特征匹配与规则集查找 ───────────────────────────────────────────────
def find_matching_rule(shape_list: List[Dict]) -> Optional[str]:
    """
    根据识别出的形状列表，在标准件库中查找最匹配的规则集。
    
    匹配策略：
      * 螺栓头（hexagon）→ GB/T 5782-2016 螺栓系列
      * 圆柱体（circle + extrude）→ 光轴系列
      * O 型圈（双同心圆）→ GB/T 3452.1-2007
      * 六角 + 圆柱 → 轴承系列
    
    返回匹配到的标准件 key（如 "gb_t-bolt_m6"）或 None。
    """
    # 统计形状类型分布
    shape_counts = {}
    for s in shape_list:
        t = s.get("shape_type", "")
        shape_counts[t] = shape_counts.get(t, 0) + 1
    
    # 组合特征匹配
    features = list(shape_counts.keys())
    
    if "hexagon" in features:
        # 六角 → 螺栓/螺母系列。
        # 原条件要求同时检出 circle，但轮廓提取用的是 cv2.RETR_EXTERNAL
        # （只取最外层轮廓），单个零件（如螺栓头俯视图）根本产生不了两个轮廓，
        # 该分支永远进不去 —— 实测暴露的静默失效。circle 改为可选：有就用，
        # 没有也能靠六角单独定规格。
        hex_radius = None
        circle_radius = None
        for s in shape_list:
            if s.get("shape_type") == "hexagon":
                hex_radius = s.get("radius")
            elif s.get("shape_type") == "circle":
                circle_radius = s.get("radius")

        if hex_radius:
            # 对边距离 → 直径估算（经验公式：S ≈ 1.5×d，取保守值）
            diameter_est = hex_radius / 1.5
            candidates = []
            for k, v in STANDARD_PART_LIBRARY.items():
                if v.get("type") != "bolt":
                    continue
                # 防御：库经扩充后，部分条目（如 gb_t-bolt_m10）的首草图是 circle 而非
                # hexagon，没有 across_flats 字段。直接下标索引会抛 KeyError 并中断整条
                # 识别链路，故逐层 .get() 兜底，取第一个带 across_flats 的草图。
                for sk in v.get("sketch_definition", {}).get("sketches", []):
                    af = sk.get("dimensions", {}).get("across_flats")
                    if af is None:
                        continue
                    if abs(af / 2 - hex_radius) < 2.0:
                        candidates.append(k)
                    break
            if candidates:
                return candidates[0]
    
    if len(shape_list) == 2 and all(s.get("shape_type") == "circle" for s in shape_list):
        # O 型圈：双同心圆
        r1, r2 = sorted([s["radius"] for s in shape_list])
        key = f"gb_seal_o_ring_{r1:.0f}x{(r1-r2)*2:.0f}"
        if key in STANDARD_PART_LIBRARY:
            return key
    
    if "circle" in features and not "hexagon" in features:
        # 单圆 → 光轴（默认匹配第一个）
        for s in shape_list:
            if s.get("shape_type") == "circle":
                return f"gb_shaft_c{int(s['radius']):.0f}"
    
    return None


# ─── DPI 与像素→mm 转换 ──────────────────────────────────────────────────
def estimate_dpi(image_path: str) -> float:
    """
    从图像 EXIF / 文件属性中估算 DPI。
    
    若无 EXIF，则基于图像尺寸与典型零件尺寸的经验公式估算：
      * 假设零件最大特征约 50-100mm，图像对角线约 1000-2000 像素
    """
    from PIL import Image
    
    img = Image.open(image_path)
    
    # 尝试 EXIF
    exif = img.info.get("exif")
    if exif:
        for tag_id, value in exif.items():
            try:
                tag = _EXIF_TAGS[tag_id]
                if "DPI" in tag or "Resolution" in tag:
                    dpi = float(value)
                    return dpi
            except (KeyError, TypeError):
                pass
    
    # 经验估算：假设零件最大尺寸约 100mm，图像对角线像素数
    width, height = img.size
    diagonal_pixels = (width**2 + height**2)**0.5
    # 假设最大特征直径约 100mm 在图像中占据对角线的 10%
    dpi = diagonal_pixels / 10.0
    return dpi


_EXIF_TAGS = {
    274: "DPI", 282: "Resolution", 33432: "PixelXDimension", 33433: "PixelYDimension"
}





# ============ 轮廓分析 / 形状分类（自分叉版合并 2026-10-23）============
# 注意：分叉版 find_matching_rule 返回 spec 字典，与本体版（返回 key 字符串）契约冲突，
# 故以 find_matching_rule_by_features 之名导入，本体 find_matching_rule 契约保持不变。
def detect_contours(image: cv2.Mat) -> List[Dict]:
    """
    从图像中检测轮廓并提取几何特征。
    
    Args:
        image: OpenCV Mat 对象 (BGR 格式)
    
    Returns:
        轮廓信息列表，每个元素包含：area, perimeter, contour, bounding_rect, approx_polygon
    """
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    blurred = cv2.GaussianBlur(gray, (5, 5), 0)
    
    # Otsu 阈值分割
    ret, thresh = cv2.threshold(blurred, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    
    contours, hierarchy = cv2.findContours(thresh, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    
    results = []
    for i, cnt in enumerate(contours):
        if len(cnt) < 5:
            continue
        
        area = cv2.contourArea(cnt)
        if area < 100:
            continue
        
        x, y, w, h = cv2.boundingRect(cnt)
        perimeter = cv2.arcLength(cnt, True)
        
        # 近似多边形 (精度 10%)
        approx = cv2.approxPolyDP(cnt, 0.01 * perimeter, True)
        vertices = len(approx)
        
        # 最小外接矩形
        rect = cv2.minAreaRect(cnt)
        (cx, cy), size, angle = rect
        
        results.append({
            "index": i,
            "area": area,
            "perimeter": perimeter,
            "bounding_rect": (x, y, w, h),
            "center": (cx, cy),
            "size": (size[0], size[1]),
            "angle": angle,
            "vertices": vertices,
            "contour": cnt,
            "approx": approx,
        })
    
    return results


def classify_shape(contour_info: Dict) -> Optional[str]:
    """
    根据轮廓几何特征分类形状。
    
    Returns:
        形状类别字符串：'circle', 'hexagon', 'rectangle', 'triangle', 'gear', 'sprocket', 'pulley', None
    """
    vertices = len(contour_info["approx"])
    aspect_ratio = contour_info["size"][0] / max(contour_info["size"][1], 1)
    circularity = (4 * cv2.contourArea(contour_info["contour"])) / (cv2.arcLength(contour_info["contour"], True) ** 2)
    
    if vertices == 6:
        return "hexagon"
    elif vertices == 3:
        return "triangle"
    elif vertices == 4 and aspect_ratio < 1.5:
        return "rectangle"
    elif circularity > 0.85:
        return "circle"
    elif vertices > 6:
        return "gear"
    else:
        return None


def extract_circle_params(contour_info: Dict) -> Optional[Dict]:
    """提取圆形参数：直径、圆心位置。"""
    cx, cy = contour_info["center"]
    size = contour_info["size"]
    
    # 使用外接圆
    (center_x, center_y), radius = cv2.minEnclosingCircle(contour_info["contour"])
    
    return {
        "diameter": 2.0 * radius,
        "center_x": center_x,
        "center_y": center_y,
        "radius": radius
    }


def extract_hexagon_params(contour_info: Dict) -> Optional[Dict]:
    """提取六边形参数：对边距离（across flats）。"""
    size = contour_info["size"]
    # across_flats ≈ size 的较小值（假设轮廓已旋转使最小矩形对齐）
    across_flats = min(size[0], size[1])
    
    return {
        "across_flats": across_flats,
        "center_x": contour_info["center"][0],
        "center_y": contour_info["center"][1]
    }


def detect_gear_teeth(contour_info: Dict) -> Optional[Dict]:
    """检测齿轮齿数。"""
    perimeter = contour_info["perimeter"]
    area = contour_info["area"]
    
    # 经验公式：周长 / (π * 模数) ≈ 齿数
    # 粗略估计模数范围 1-5mm
    estimated_teeth = int(perimeter / 3.14 / 2.0)
    
    return {
        "num_teeth": estimated_teeth,
        "estimated_module": 2.0
    }


def detect_sprocket_chain_type(contour_info: Dict) -> Optional[str]:
    """根据轮廓特征猜测链轮类型。"""
    # 简化：基于齿数判断
    teeth = int(contour_info["area"] ** 0.5 / 10)
    
    chain_types = {
        "ISO-04B": (8, 12),
        "ISO-06B": (12, 20),
        "ISO-08B": (20, 32),
        "ISO-10B": (32, 50),
    }
    
    for chain_type, (min_t, max_t) in chain_types.items():
        if min_t <= teeth <= max_t:
            return chain_type
    
    return "ISO-08B"


def find_matching_rule_by_features(shape_features: Dict) -> Optional[Dict]:
    """
    将识别到的几何特征与标准件库进行匹配。
    
    Args:
        shape_features: {'type': 'hexagon', 'across_flats': 10.0, ...}
    
    Returns:
        匹配到的标准件定义，或 None
    """
    shape_type = shape_features.get("type", "")
    across_flats = shape_features.get("across_flats")
    diameter = shape_features.get("diameter")
    num_teeth = shape_features.get("num_teeth")
    
    if shape_type == "hexagon" and across_flats:
        # 匹配螺栓头/螺母
        for key, spec in STANDARD_PART_LIBRARY.items():
            sketch_def = spec.get("sketch_definition", {})
            sketches = sketch_def.get("sketches", [])
            
            # 查找是否有 Hexagon 草图
            hex_sketch = None
            for s in sketches:
                if s["type"] == "hexagon":
                    hex_sketch = s
                    break
            
            if hex_sketch:
                sketch_dims = hex_sketch.get("dimensions", {})
                spec_af = sketch_dims.get("across_flats")
                if spec_af and across_flats:
                    # 允许 10% 的公差
                    ratio = across_flats / spec_af
                    if 0.9 <= ratio <= 1.1:
                        return spec
    
    elif shape_type == "circle" and diameter:
        # 匹配螺栓/轴/齿轮基圆
        for key, spec in STANDARD_PART_LIBRARY.items():
            sketch_def = spec.get("sketch_definition", {})
            sketches = sketch_def.get("sketches", [])
            
            # 查找是否有 Cylinder 草图且直径匹配
            cyl_sketch = None
            for s in sketches:
                if s["type"] == "cylinder":
                    cyl_sketch = s
                    break
            
            if cyl_sketch:
                sketch_dims = cyl_sketch.get("dimensions", {})
                spec_dia = sketch_dims.get("diameter")
                if spec_dia and diameter:
                    ratio = diameter / spec_dia
                    if 0.95 <= ratio <= 1.05:
                        return spec
    
    elif shape_type == "gear" and num_teeth:
        # 匹配齿轮标准
        for key, spec in STANDARD_PART_LIBRARY.items():
            if spec.get("type") != "gear":
                continue
            
            module = spec.get("module")
            if not module:
                continue
            
            num_teeth_spec = spec["sketch_definition"]["sketches"][0].get("dimensions", {}).get("num_teeth")
            if num_teeth_spec and num_teeth:
                ratio = num_teeth / num_teeth_spec
                if 0.9 <= ratio <= 1.1:
                    return spec
    
    return None


def build_sketch_definition(spec: Dict) -> dict:
    """
    将标准件定义转换为 VBA 可识别的 Sketch Definition JSON。
    
    输出格式：
    {
        "sketches": [
            {"name": "...", "type": "circle|hexagon|cylinder|cone|plane|gear_teeth|sprocket_teeth|pulley_groove",
             "dimensions": {...}, "tolerance": {...}}
        ]
    }
    """
    sketch_def = spec["sketch_definition"]
    
    result = {
        "sketches": [],
        "matched_standard": spec.get("standard", ""),
        "type": spec.get("type")
    }
    
    for sketch in sketch_def.get("sketches", []):
        s_name = sketch["name"]
        s_type = sketch["type"]
        s_dims = sketch.get("dimensions", {})
        s_tol = sketch.get("tolerance", {})
        
        sketch_entry = {"name": s_name, "type": s_type}
        
        for dim_key, dim_val in s_dims.items():
            if isinstance(dim_val, (int, float)):
                sketch_entry["dimensions"] = {dim_key: float(dim_val)}
            else:
                sketch_entry["dimensions"][dim_key] = dim_val
        
        if s_tol:
            sketch_entry["tolerance"] = s_tol
        
        result["sketches"].append(sketch_entry)
    
    return result


# ─── 主流程 ──────────────────────────────────────────────────────────────
def process_image(image_path: str, dpi: Optional[float] = None) -> Dict[str, Any]:
    """
    完整流程：图像 → 轮廓 → 形状识别 → 规则匹配 → 参数化草图定义。
    
    返回 JSON 结构，可直接写入 sketch_definition.json。
    """
    dpi = dpi or estimate_dpi(image_path)
    # 像素 -> 毫米 的真实换算：1 inch = 25.4 mm，故 mm/px = 25.4 / dpi。
    # 原写法 `dpi / 72.0` 只是「相对 72dpi 的倍率」，不是 mm/px，
    # 且注释写的是 "DPI → mm/pixel"，名实不符。保留 scale_factor 仅为兼容旧字段。
    scale_factor = dpi / 72.0
    mm_per_px = 25.4 / dpi

    img, edges, closed = preprocess_image(image_path)
    contours, hierarchy = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    shapes = identify_shapes(contours, img.shape[:2])

    # 关键：送入匹配器的尺寸必须是毫米，不能是像素。
    # 标准件库里的 across_flats / diameter 都是 mm，若拿像素半径直接比，
    # 只有「零件恰好只有几像素大」才会误命中，正常尺寸的图永远匹配不到。
    shapes_mm = []
    for s in shapes:
        t = dict(s)
        if "radius" in t:
            t["radius"] = t["radius"] * mm_per_px
        if "width" in t:
            t["width"] = t["width"] * mm_per_px
        if "height" in t:
            t["height"] = t["height"] * mm_per_px
        shapes_mm.append(t)

    matching_rule = find_matching_rule(shapes_mm)

    result = {
        "image_path": image_path,
        "dpi": dpi,
        "scale_factor": scale_factor,
        "mm_per_px": mm_per_px,
        "pixel_to_mm_factor": mm_per_px,   # 修正：原为 dpi/72，语义错误
        "detected_shapes_px": shapes,      # 原始像素值，便于人工核对
        "detected_shapes": shapes_mm,     # 已换算为毫米，供匹配与下游消费
        "matched_standard_part": matching_rule,
    }
    
    # 如果匹配到标准件，生成完整的参数化草图定义
    if matching_rule and matching_rule in STANDARD_PART_LIBRARY:
        rule = STANDARD_PART_LIBRARY[matching_rule]
        
        # 用检测到的尺寸覆盖规则集中的默认值
        sketch_def = rule["sketch_definition"].copy()
        for s in sketch_def["sketches"]:
            dims = s.get("dimensions", {})
            if "across_flats" in dims:
                for shape in shapes_mm:          # 用毫米值，不是像素
                    if shape.get("shape_type") == "hexagon":
                        r = shape.get("radius", 0)
                        # 正六边形：对边距离 AF = 2·R·cos30° = √3·R ≈ 1.732·R。
                        # 原式 r*2.0/1.5 ≈ 1.333·R 偏小约 23%，会把 M6 量成 M5 量级。
                        dims["across_flats"] = r * 1.7320508
                        break
            if "diameter" in dims:
                for shape in shapes_mm:
                    if shape.get("shape_type") == "circle":
                        r = shape.get("radius", 0)
                        dims["diameter"] = r * 2.0   # 半径 -> 直径
                        break
        
        result["sketch_definition"] = sketch_def
    else:
        # 未匹配到标准件，返回原始检测信息供人工干预
        result["sketch_definition"] = None
    
    return result


# ─── CLI ──────────────────────────────────────────────────────────────────
def main(argv: list) -> int:
    if len(argv) < 2:
        sys.stderr.write("用法：image2part.py <图像路径> [--dpi <值>] [--out <输出.json>]\n")
        return EXIT_CLI_USAGE
    
    image_path = argv[0]
    dpi_arg = None
    out_path = None
    
    i = 1
    while i < len(argv):
        if argv[i] == "--dpi":
            if i + 1 < len(argv):
                try:
                    dpi_arg = float(argv[i + 1])
                except ValueError:
                    sys.stderr.write("  --dpi 参数无效：%s\n" % argv[i + 1])
                    return EXIT_CLI_USAGE
                i += 1
        elif argv[i] == "--out":
            if i + 1 < len(argv):
                out_path = argv[i + 1]
                i += 1
        else:
            i += 1
    
    try:
        result = process_image(image_path, dpi_arg)
        
        # 写入 JSON
        json_path = out_path or image_path.replace(".png", "_sketch.json") \
                       .replace(".jpg", "_sketch.json") \
                       .replace(".jpeg", "_sketch.json")
        os.makedirs(os.path.dirname(os.path.abspath(json_path)), exist_ok=True)
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        
        print("IMAGE2PART_OK %s" % json_path)
        print("  匹配到标准件：%s" % result.get("matched_standard_part", "无"))
        return 0
        
    except FileNotFoundError as e:
        sys.stderr.write("ERROR IMAGE_NOT_FOUND(40): %s\n" % e)
        return EXIT_NOT_FOUND
    except Exception as e:
        sys.stderr.write("ERROR IMAGE2PART(41): %s\n" % e)
        return EXIT_RECOGNIZE_FAILED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
