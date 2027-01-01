# -*- coding: utf-8 -*-
"""不用宏，把装配体导出成 STL（原生 comtypes 路径）。

## 为什么需要它

`validate_mesh.py`（水密性 / 体积 / 包围盒 / 通体数）只吃 STL。而这条导出
一直写在宏里（`assembly_create.bas` 的 `STL_PATH` 段）——宏引擎整段失效后，
**几何门禁就断在"没有 STL"这一步**，不是断在断言本身。本脚本把这一环补回。

## 三条纪律（都是本技能里反复踩过的）

1. **`SaveAs` 到已存在路径会静默失败**（api_quirks §23）。所以先 `os.replace`
   把旧文件挪成 `.prev`，再看文件指纹——用 `sw_native.save_as` 同一套逻辑。
2. **不信返回值，只信文件**。`boolstatus=True` 且文件不存在的情况真实发生过；
   反之 `False` 但文件已经生成也有。判定只有一条：文件在、大小 > 84 字节、
   三角面数 > 0。
3. **导出后不改动源装配体**。`.stl` 是非原生格式，`SaveAs3` 一般不改文档路径，
   但即使改了也无所谓——此时 SLDASM 已经落盘且校验过了，本脚本在链路的最后。

## 用法

    python scripts/export_stl.py <装配体.SLDASM> <输出.stl> \
           [--report r.json] [--mass-props mp.json]

`--mass-props` 顺手称一次质量属性（`Extension.CreateMassProperty()` → `IMassProperty`），
写进 `{"volume_mm3": ...}` 形式的 JSON —— 这就是 `validate_mesh.py` 要的**体积基线**。
宏路径原先由宏自己打 `MASS_VOLUME_MM3 = ...` 到日志，原生路径同样缺这一环；
放在这里做是为了复用同一个 SW 会话（连接一次约 20-30 秒，不值得为称重再连一次）。

退出码（90-99 号段归本脚本）：

    0   OK
    90  EXPORT_OPEN_FAILED    装配体打不开
    91  EXPORT_SAVE_FAILED    所有导出路线都没能生成文件
    92  EXPORT_STL_INVALID    文件生成了但不是有效 STL（太小/零三角面）
"""

from __future__ import annotations

import json
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import sw_native as N

EXIT_OK = 0
EXIT_OPEN_FAILED = 90
EXIT_SAVE_FAILED = 91
EXIT_STL_INVALID = 92

SW_DOC_ASSEMBLY = 2
SW_DOC_PART = 1
SAVE_AS_CURRENT_VERSION = 0
SAVE_AS_OPTIONS_SILENT = 1


def log(msg: str):
    print(str(msg), flush=True)


def stl_stats(path: str):
    """返回 (tri_count, is_ascii, size)。数不出来返回 (None, None, size)。"""
    try:
        size = os.path.getsize(path)
    except OSError:
        return None, None, 0
    if size < 15:
        return None, None, size
    with open(path, "rb") as fh:
        head = fh.read(84)
    # ASCII STL 以 "solid" 开头，但二进制 STL 的 header 也常以 "solid" 开头
    # （SolidWorks 就爱这么干），所以必须用"文件长度是否等于头部的三角形数"判定。
    text_head = head[:5].lower() == b"solid"
    if len(head) >= 84:
        n = struct.unpack("<I", head[80:84])[0]
        if size == 84 + n * 50:
            return n, False, size
    if text_head:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                n = sum(1 for line in fh if line.lstrip().lower().startswith("facet normal"))
            return n, True, size
        except OSError:
            return None, None, size
    # 二进制但长度对不上：按 50 字节一帧估个最小值，交给调用方判
    if len(head) >= 84:
        n = struct.unpack("<I", head[80:84])[0]
        return n, False, size
    return None, None, size


def export(sw, doc, path: str) -> tuple[bool, str]:
    """依次尝试多条导出路线，只看文件是否真出现。

    装配体注意（B-SW14，2027-01-01 真机）：SW2024 默认把装配体 STL 按
    组件拆成 `<stem> - <component>.STL` 多个文件，目标路径永远不出现，
    三条 SaveAs 路由全部「返回成功但无文件」。导出前必须把
    swSTLComponentsIntoOneFile(=72) 打开；顺手锁二进制/毫米/精细质量。
    全部先备份旧值，导出结束（无论成败）还原。
    """
    # 数值取自 swconst（comtypes gen 里没有这些成员，按 SW API 文档硬编码）
    STL_COMPONENTS_INTO_ONE_FILE = 72   # swUserPreferenceToggle_e
    STL_BINARY_FORMAT = 69              # swUserPreferenceToggle_e
    EXPORT_STL_QUALITY = 78             # swUserPreferenceIntegerValue_e
    EXPORT_STL_UNITS = 211              # swUserPreferenceIntegerValue_e
    STL_QUALITY_FINE = 2                # swSTLQuality_e
    LENGTH_UNIT_MM = 0                  # swLengthUnit_e.swMM

    is_assembly = False
    try:
        is_assembly = int(doc.GetType()) == 2
    except Exception:
        is_assembly = False

    backups = []
    if is_assembly:
        try:
            backups.append((72, sw.GetUserPreferenceToggle(STL_COMPONENTS_INTO_ONE_FILE)))
            sw.SetUserPreferenceToggle(STL_COMPONENTS_INTO_ONE_FILE, True)
            backups.append((69, sw.GetUserPreferenceToggle(STL_BINARY_FORMAT)))
            sw.SetUserPreferenceToggle(STL_BINARY_FORMAT, True)
            backups.append((78, sw.GetUserPreferenceIntegerValue(EXPORT_STL_QUALITY)))
            sw.SetUserPreferenceIntegerValue(EXPORT_STL_QUALITY, STL_QUALITY_FINE)
            backups.append((211, sw.GetUserPreferenceIntegerValue(EXPORT_STL_UNITS)))
            sw.SetUserPreferenceIntegerValue(EXPORT_STL_UNITS, LENGTH_UNIT_MM)
        except Exception as exc:
            log("STL_PREF_SET_EXC %s" % str(exc)[:80])

    try:
        return _export_routes(doc, path)
    finally:
        for key, val in reversed(backups):
            try:
                if key == 78 or key == 211:
                    sw.SetUserPreferenceIntegerValue(key, val)
                else:
                    sw.SetUserPreferenceToggle(key, val)
            except Exception:
                pass


def _export_routes(doc, path: str) -> tuple[bool, str]:
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    sig_before = N._file_sig(path) if os.path.isfile(path) else None
    ok, note = N._park_existing(path)
    if not ok:
        return False, "无法挪开旧文件：%s" % note

    ext = None
    try:
        ext = doc.Extension
    except Exception:
        ext = None

    routes = []
    if ext is not None:
        # 与宏同参：SaveAs(Name, Version, Options, ExportData, Errors, Warnings)
        routes.append(("Extension.SaveAs",
                       lambda: ext.SaveAs(path, SAVE_AS_CURRENT_VERSION,
                                          SAVE_AS_OPTIONS_SILENT, None, 0, 0)))
    routes.append(("doc.SaveAs3",
                   lambda: doc.SaveAs3(path, SAVE_AS_CURRENT_VERSION,
                                       SAVE_AS_OPTIONS_SILENT)))
    routes.append(("doc.SaveAs2",
                   lambda: doc.SaveAs2(path, SAVE_AS_CURRENT_VERSION,
                                       SAVE_AS_OPTIONS_SILENT, 0)))

    tried = []
    for name, fn in routes:
        try:
            fn()
        except Exception as exc:
            tried.append("%s:EXC %s" % (name, str(exc)[:60]))
            continue
        sig = N._file_sig(path)
        if sig is not None and sig != sig_before:
            tried.append("%s:HIT" % name)
            return True, "|".join(tried)
        tried.append("%s:no-file" % name)
    return False, "|".join(tried)


def mass_props(doc):
    """称一次质量属性，返回 dict；失败返回 None（不影响 STL 是否算成功）。"""
    try:
        mp = doc.Extension.CreateMassProperty()
    except Exception as exc:
        log("MASS_PROPS_FAILED CreateMassProperty: %s" % str(exc)[:80])
        return None
    if mp is None:
        log("MASS_PROPS_FAILED CreateMassProperty 返回 None")
        return None

    out = {"source": "IMassProperty"}

    def grab(name, key):
        try:
            v = getattr(mp, name)
            v = v() if callable(v) else v
        except Exception:
            return
        try:
            out[key] = float(v)
        except (TypeError, ValueError):
            try:
                out[key] = [float(x) for x in v]
            except Exception:
                pass

    grab("Volume", "volume_m3")
    grab("Mass", "mass_kg")
    grab("Density", "density_kg_m3")
    grab("CenterOfMass", "center_of_mass_m")
    if "volume_m3" not in out:
        log("MASS_PROPS_FAILED 拿不到 Volume")
        return None
    # 下游（validate_mesh.py）认 volume_mm3 这个键；SW 的单位是立方米。
    out["volume_mm3"] = round(out["volume_m3"] * 1e9, 3)
    if "center_of_mass_m" in out:
        out["center_of_mass_mm"] = [round(v * 1000.0, 4)
                                    for v in out["center_of_mass_m"]]
    return out


def run(asm_path, stl_path, report, mass_path=None) -> int:
    if not os.path.isfile(asm_path):
        log("FATAL EXPORT_OPEN_FAILED 装配体不存在：%s" % asm_path)
        return EXIT_OPEN_FAILED

    try:
        sw, how = N.connect()
    except Exception as exc:
        log("FATAL EXPORT_OPEN_FAILED 连不上 SW：%s" % exc)
        return EXIT_OPEN_FAILED
    log("CONNECTED how=%s" % how)

    try:
        sw.OpenDoc6(asm_path, SW_DOC_ASSEMBLY, 1, "", 0, 0)
    except Exception as exc:
        log("FATAL EXPORT_OPEN_FAILED OpenDoc6: %s" % exc)
        return EXIT_OPEN_FAILED
    doc = sw.IActiveDoc2
    if doc is None or doc.GetType() != SW_DOC_ASSEMBLY:
        log("FATAL EXPORT_OPEN_FAILED 打开后不是装配体（type=%s）"
            % (doc.GetType() if doc is not None else None))
        return EXIT_OPEN_FAILED

    N.activate_doc(sw, N.doc_title(doc))
    ncomp = len(N.components(doc.QueryInterface(N.load_typelib().IAssemblyDoc),
                            doc=doc))
    log("ASM_OPEN comps=%d title=%s" % (ncomp, N.doc_title(doc)))
    if ncomp == 0:
        log("FATAL EXPORT_STL_INVALID 装配体里没有组件，导出的 STL 必然为空")
        return EXIT_STL_INVALID

    ok, detail = export(sw, doc, stl_path)
    log("STL_EXPORT %s routes=%s" % ("OK" if ok else "FAILED", detail))
    if not ok:
        log("FATAL EXPORT_SAVE_FAILED path=%s" % stl_path)
        return EXIT_SAVE_FAILED

    tris, ascii_mode, size = stl_stats(stl_path)
    log("STL_STATS path=%s size=%d tris=%s ascii=%s"
        % (stl_path, size, tris, ascii_mode))
    # 8 个零件、每个零件至少几十个三角面；低于 8 面一定不是这个装配体
    valid = size > 84 and (tris is None or tris >= 8) and tris != 0
    if not valid:
        log("FATAL EXPORT_STL_INVALID 三角面数异常（tris=%s size=%d）"
            % (tris, size))
        return EXIT_STL_INVALID
    log("STL_EXPORTED path=%s tris=%s" % (stl_path, tris))

    mp = mass_props(doc)
    if mp:
        log("MASS_VOLUME_MM3=%.3f mass_kg=%.4f density=%.0f"
            % (mp["volume_mm3"], mp.get("mass_kg", 0.0),
               mp.get("density_kg_m3", 0.0)))
    if mass_path and mp:
        d = os.path.dirname(mass_path)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(mass_path, "w", encoding="utf-8") as fh:
            json.dump(mp, fh, ensure_ascii=False, indent=2)
        log("MASS_PROPS %s volume_mm3=%.3f" % (mass_path, mp["volume_mm3"]))
    elif mass_path:
        log("MASS_PROPS_SKIPPED 称重失败，体积基线未写（validate_mesh 会报 34）")

    if report:
        d = os.path.dirname(report)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(report, "w", encoding="utf-8") as fh:
            json.dump({"assembly": asm_path, "stl": stl_path,
                       "components": ncomp, "size": size,
                       "triangles": tris, "ascii": ascii_mode,
                       "routes": detail,
                       "mass_properties": mp}, fh, ensure_ascii=False, indent=2)
        log("REPORT %s" % report)
    return EXIT_OK


def selftest() -> int:
    """离线验 stl_stats 的四种形态——它决定"STL 是不是空的"这个判据。"""
    fails = []
    import tempfile

    def check(label, cond, extra=""):
        print(("  ✓ " if cond else "  ✗ ") + label + (("  " + extra) if extra else ""))
        if not cond:
            fails.append(label)

    tmp = tempfile.mkdtemp(prefix="stlstats_")

    # 1) 合法二进制：84 + 3*50
    p = os.path.join(tmp, "bin.stl")
    with open(p, "wb") as fh:
        fh.write(b"\0" * 80 + struct.pack("<I", 3) + b"\0" * (3 * 50))
    tris, asc, size = stl_stats(p)
    check("二进制 3 面", tris == 3 and asc is False, "tris=%s ascii=%s" % (tris, asc))

    # 2) 头以 "solid" 开头但其实是二进制（SW 就这么写）——不能被误判成 ASCII
    p2 = os.path.join(tmp, "solidbin.stl")
    with open(p2, "wb") as fh:
        fh.write(b"solid exported by SolidWorks".ljust(80, b"\0")
                 + struct.pack("<I", 5) + b"\0" * (5 * 50))
    tris2, asc2, _ = stl_stats(p2)
    check('头是 "solid" 但按长度判为二进制', tris2 == 5 and asc2 is False,
          "tris=%s ascii=%s" % (tris2, asc2))

    # 3) 真 ASCII STL
    p3 = os.path.join(tmp, "ascii.stl")
    with open(p3, "w", encoding="ascii") as fh:
        fh.write("solid s\n")
        for _ in range(2):
            fh.write("facet normal 0 0 1\nouter loop\nvertex 0 0 0\n"
                     "vertex 1 0 0\nvertex 0 1 0\nendloop\nendfacet\n")
        fh.write("endsolid s\n")
    tris3, asc3, _ = stl_stats(p3)
    check("ASCII 2 面", tris3 == 2 and asc3 is True, "tris=%s ascii=%s" % (tris3, asc3))

    # 4) 空文件 → 数不出来（必须返回 None，不能返回 0 后被当成"有效"）
    p4 = os.path.join(tmp, "empty.stl")
    open(p4, "wb").close()
    tris4, _, size4 = stl_stats(p4)
    check("空文件不误判", tris4 is None and size4 == 0, "tris=%r size=%s" % (tris4, size4))

    for f in (p, p2, p3, p4):
        try:
            os.remove(f)
        except OSError:
            pass
    try:
        os.rmdir(tmp)
    except OSError:
        pass

    if fails:
        print("STL_EXPORTER_SELFTEST_FAILED %d 项" % len(fails))
        return 1
    print("STL_EXPORTER_SELFTEST_OK")
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        return selftest()
    report = None
    mass_path = None
    pos = []
    i = 0
    while i < len(argv):
        if argv[i] == "--report" and i + 1 < len(argv):
            report = argv[i + 1]
            i += 2
        elif argv[i] == "--mass-props" and i + 1 < len(argv):
            mass_path = argv[i + 1]
            i += 2
        else:
            pos.append(argv[i])
            i += 1
    if len(pos) != 2:
        sys.stderr.write(__doc__ or "")
        return EXIT_OPEN_FAILED
    return run(pos[0], pos[1], report, mass_path)


if __name__ == "__main__":
    sys.exit(main())
