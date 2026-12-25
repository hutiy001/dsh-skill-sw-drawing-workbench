#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""recolor_case.py —— 给「电脑机箱」SW 零件上色（白 RGB 海景房风格）并重导出带色 STEP。

对照参考图：联力 O11 Vision Compact 白（用户所选 5 号备选）——白框、前面板 + 展示侧板
270° 透明玻璃、风扇白框 + ARGB 灯环（以霓虹青叶片表达）。

本脚本**只改外观/配色，不碰任何几何**：
- 给每个 SLDPRT 的 body 写 MaterialPropertyValues（颜色 + 透明度），SaveAs3 原地覆盖；
- 重开 SLDASM，开启 STEP shaded-appearance 开关，导出带颜色的 电脑机箱.STEP 与零件 STEP。

纪律（来自 sw绘图工作台）：
- 源文件已在运行前 cp 备份到 source_atx_bak（调用方负责）；
- SW 用 SaveAs3（非 Extension.SaveAs）、CloseDoc（非 doc.Close()）；
- STEP 强制 AP214（SW 默认 AP203 不带外观）。

退出码：
  0  全部成功
  10 连不上 SW
  11 有零件上色失败
  12 装配体 STEP 导出失败
"""
import argparse
import glob
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

EXIT_OK = 0
EXIT_COM = 10
EXIT_RECOLOR_FAIL = 11
EXIT_STEP_FAIL = 12

# ---- 配色（RGB 0-1，透明度 0=不透明 1=全透）----
WHITE_SHELL = (0.93, 0.93, 0.95)   # 哑光白外壳/结构件
WHITE_PURE = (0.95, 0.95, 0.97)    # 风扇框纯白
WHITE_INNER = (0.90, 0.90, 0.92)   # 内部件白（主板/显卡/电源/散热）
GLASS = (0.55, 0.72, 0.78)         # 海景房玻璃（淡蓝绿）
GLASS_T = 0.78
BLACK = (0.07, 0.07, 0.08)         # 脚垫黑橡胶
NEON = (0.0, 0.85, 1.0)            # 霓虹青（ARGB 灯环代表色）
NEON_T = 0.15


def log(msg):
    line = "[recolor] %s" % msg
    sys.stderr.write(line + "\n")
    sys.stdout.write(line + "\n")


def color_rule(name):
    """返回 (kind, rgb, transp)。"""
    if name in ("左侧板", "前面板"):
        return ("glass", GLASS, GLASS_T)
    if name.startswith("脚垫"):
        return ("solid", BLACK, 0.0)
    if name.startswith("风扇"):
        return ("fan", None, 0.0)
    if name in ("主板", "显卡", "电源", "CPU散热器"):
        return ("solid", WHITE_INNER, 0.0)
    return ("solid", WHITE_SHELL, 0.0)


def apply_color(body, rgb, transp):
    try:
        vals = list(body.MaterialPropertyValues)
    except Exception:
        vals = [0.8, 0.8, 0.8, 0.6, 0.6, 0.4, 0.2, 0.0, 0.0]
    if len(vals) < 8:
        vals = vals + [0.0] * (8 - len(vals))
    vals[0], vals[1], vals[2] = rgb[0], rgb[1], rgb[2]
    if len(vals) >= 8:
        vals[7] = transp  # transparency
    try:
        body.MaterialPropertyValues = vals
        return True
    except Exception as exc:
        log("  apply_color EXC %s" % str(exc)[:80])
        return False


def pick_doc(res):
    if res is None:
        return None
    if hasattr(res, "GetType"):
        return res
    if isinstance(res, (list, tuple)):
        for x in res:
            if hasattr(x, "GetType"):
                return x
    return None


def recolor_part(sw, SW, path):
    name = os.path.splitext(os.path.basename(path))[0]
    kind, rgb, transp = color_rule(name)
    try:
        res = sw.OpenDoc6(os.path.normpath(path), 1, 0, "", 0, 0)  # 1=swDocPART
    except Exception as exc:
        return (name, False, "OpenDoc6: %s" % str(exc)[:60])
    doc = pick_doc(res)
    if doc is None:
        return (name, False, "拿不到 doc")
    try:
        part = doc.QueryInterface(SW.IPartDoc)
        import sw_native as N
        bodies = N._bodies(part)  # 绕过 comtypes 对 GetBodies2 的 KeyError:9
        bodies = list(bodies) if bodies else []
        nb = len(bodies)
        ok_all = True
        if kind == "fan":
            if nb >= 1:
                ok_all &= apply_color(bodies[0], WHITE_PURE, 0.0)   # 框：纯白
            if nb >= 2:
                ok_all &= apply_color(bodies[1], NEON, NEON_T)      # 叶片：霓虹青
            log("  %s 风扇: bodies=%d 框白 + 叶片霓虹青" % (name, nb))
        else:
            for b in bodies:
                ok_all &= apply_color(b, rgb, transp)
            log("  %s: bodies=%d kind=%s rgb=%s t=%s" %
                (name, nb, kind, tuple(round(x, 2) for x in rgb), transp))
        doc.GraphicsRedraw2()
        try:
            doc.SaveAs3(os.path.normpath(path), 0, 1)  # 0=current ver, 1=silent
            saved = True
        except Exception as exc:
            saved = False
            log("  SaveAs3 EXC %s" % str(exc)[:80])
        try:
            sw.CloseDoc(os.path.basename(path))
        except Exception:
            pass
        return (name, ok_all and saved, "bodies=%d" % nb)
    except Exception as exc:
        try:
            sw.CloseDoc(os.path.basename(path))
        except Exception:
            pass
        return (name, False, "处理异常: %s" % str(exc)[:80])


def export_step(sw, SW, asm_path, step_path, parts_dir):
    import export_step as EX
    # 开启 STEP 带外观颜色开关（swSTEPExportShadedAppearance 枚举 id=158）
    for tid in (158,):
        try:
            sw.SetUserPreferenceToggle(tid, True)
            log("STEP shaded-appearance toggle %d -> %s" %
                (tid, sw.GetUserPreferenceToggle(tid)))
        except Exception as exc:
            log("WARN shaded toggle %d 失败: %s" % (tid, str(exc)[:60]))
    # 强制 AP214（SW 默认 AP203 不带外观）
    try:
        sw.SetUserPreferenceIntegerValue(75, 214)
    except Exception as exc:
        log("WARN swStepAP 设置失败: %s" % str(exc)[:60])

    try:
        res = sw.OpenDoc6(os.path.normpath(asm_path), 2, 1, "", 0, 0)  # 2=asm
    except Exception as exc:
        return (False, "OpenDoc6 asm: %s" % str(exc)[:60])
    doc = pick_doc(res)
    if doc is None:
        return (False, "拿不到 asm doc")

    # 装配体 STEP（覆盖）
    ok, detail = EX.save_routes(doc, step_path)
    log("ASM STEP save %s : %s" % ("OK" if ok else "FAIL", detail))

    # 零件 STEP（覆盖 parts_dir），保留颜色
    done, failed = [], []
    asm = doc.QueryInterface(SW.IAssemblyDoc)
    import sw_native as N
    for comp in N.components(asm, doc=doc):
        try:
            nm = str(comp.Name2)
        except Exception:
            continue
        nm = re.sub(r"-\d+$", "", nm) or nm
        sub = comp.GetModelDoc2
        if callable(sub):
            sub = sub()
        opened_here = False
        if sub is None:
            p = None
            try:
                p = str(comp.GetPathName())
            except Exception:
                p = None
            if p and os.path.isfile(p):
                r2 = sw.OpenDoc6(os.path.normpath(p), 1, 0, "", 0, 0)
                sub = pick_doc(r2)
                opened_here = sub is not None
        if sub is None:
            failed.append((nm, "无 doc"))
            continue
        dst = os.path.join(parts_dir, "%s.STEP" % nm)
        ook, _ = EX.save_routes(sub, dst)
        (done if ook else failed).append((nm, dst if ook else "no-file"))
        if opened_here:
            try:
                sw.CloseDoc(os.path.basename(p))
            except Exception:
                pass
    log("PARTS STEP ok=%d failed=%d" % (len(done), len(failed)))
    return (ok, detail)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src-dir", default="C:/cad/source_atx")
    ap.add_argument("--asm", default="C:/cad/deliver/电脑机箱.SLDASM")
    ap.add_argument("--out-dir", default="C:/cad/deliver")
    ap.add_argument("--parts-dir", default="C:/cad/deliver/零件")
    a = ap.parse_args()

    import sw_native as N
    try:
        sw, how = N.connect()
    except Exception as exc:
        log("FATAL 连不上 SW: %s" % exc)
        return EXIT_COM
    SW = N.load_typelib()
    log("SW 连接: %s" % how)

    parts = sorted(glob.glob(os.path.join(a.src_dir, "*.SLDPRT")))
    parts = [p for p in parts if not os.path.basename(p).startswith("~$")]
    log("待上色零件数=%d" % len(parts))
    recolor_fail = []
    for p in parts:
        name, ok, note = recolor_part(sw, SW, p)
        if not ok:
            recolor_fail.append((name, note))
        log("RECOLOR %s %s %s" % (name, "OK" if ok else "FAIL", note))

    step_path = os.path.join(a.out_dir, "电脑机箱.STEP")
    ok_step, detail = export_step(sw, SW, a.asm, step_path, a.parts_dir)

    log("==== 汇总 ====")
    log("上色失败: %s" % (recolor_fail if recolor_fail else "无"))
    log("装配 STEP: %s" % ("OK" if ok_step else "FAIL " + str(detail)))

    if recolor_fail:
        return EXIT_RECOLOR_FAIL
    if not ok_step:
        return EXIT_STEP_FAIL
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
