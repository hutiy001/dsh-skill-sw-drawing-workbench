#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""partlib.py — 本地零件模型库：搜索 / 取用 / 比例缩放。

数据源：用户目录配置。先 init --root <目录>，再 scan。

子命令扫描生成（默认根目录
                         E:\\专利\\配件\\SOLIDWORKS三维配件，可用 --root 覆盖）。

子命令
    search  --q <关键词> [--cat <分类>] [--ext sldprt,step] [--limit N]
    fetch   --q <关键词> [--out <目录>] [--n 1]        按搜索排序取前 N 个复制到运行目录
    scale   --file <模型文件> --target-dim <mm> [--dim x|y|z] [--out <文件>]
    info    --file <模型文件>                           打印包围盒 / 面数等
    rebuild --root <目录>                               重建索引

缩放实现
    STEP / STL / IGES / OBJ / 3MF : build123d 导入 → 等比缩放 → 重导出（同格式）。
    SLDPRT / SLDASM               : SolidWorks COM 打开 → FeatureScale3 缩放
                                    → SaveAs 另存副本（不改原文件）。
    其余格式（x_b/catpart/ipt…）  : 不支持几何缩放，报错 PARTLIB_SCALE_UNSUPPORTED(53)。

退出码
    0 成功 | 53 PARTLIB_SCALE_UNSUPPORTED | 54 PARTLIB_SCALE_FAILED
    55 PARTLIB_FILE_NOT_FOUND | 56 PARTLIB_INDEX_MISSING
    57 PARTLIB_DEP_MISSING | 58 CLI_USAGE（argparse 用法错误重映射，见 logio.parse_cli）
    59 PARTLIB_ROOT_STALE（索引 root 目录漂移，库被移动后失效）
"""

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from difflib import SequenceMatcher

from logio import parse_cli

import hashlib
from pathlib import Path

GEOM_OK = {".step", ".stp", ".stl", ".igs", ".iges", ".obj", ".3mf"}   # build123d 可读
SW_OK = {".sldprt", ".sldasm"}                                        # SolidWorks COM 可缩放

# 退出码常量（号段 50-57，用法错误 58 由 logio.parse_cli 统一重映射）
EXIT_OK = 0
EXIT_SCALE_UNSUPPORTED = 53
EXIT_SCALE_FAILED = 54
EXIT_FILE_NOT_FOUND = 55
EXIT_INDEX_MISSING = 56
EXIT_DEP_MISSING = 57
EXIT_ROOT_STALE = 59   # 索引 root 目录不存在/不可访问（路径漂移）

# ---------------------------------------------------------------- 索引 ----

def index_path():
    override = os.environ.get("PARTLIB_INDEX_OVERRIDE")
    if override is not None:
        if not override.strip():
            raise ValueError("Empty PARTLIB_INDEX_OVERRIDE")
        return Path(override).absolute()
    return Path.home() / ".dsh" / "sw-workbench" / "partlib" / "index.json"


def config_path():
    path = index_path()
    if "PARTLIB_INDEX_OVERRIDE" in os.environ:
        return path.with_name(path.name + ".roots.json")
    return path.with_name("roots.json")


def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf8",
                                     delete=False) as f:
        tmp = Path(f.name)
        try:
            json.dump(obj, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        except Exception:
            f.close()
            tmp.unlink()
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def read_json(path):
    with path.open(encoding="utf-8-sig") as f:
        obj = json.load(f)
    if not isinstance(obj, dict):
        raise ValueError("Expected JSON object")
    return obj


def roots():
    obj = read_json(config_path())
    rows = obj.get("roots")
    if obj.get("schema_version") != 2 or not isinstance(rows, list):
        raise ValueError("Invalid roots.json")
    seen = set()
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get("path"), str)
                or not os.path.isabs(row["path"]) or not isinstance(row.get("root_id"), str)
                or not row["root_id"] or row["root_id"] in seen):
            raise ValueError("Invalid root")
        seen.add(row["root_id"])
    return rows


def root_record(path, label=None):
    if not path.strip():
        raise ValueError("Empty root")
    p = Path(path).expanduser().resolve()
    if not p.is_dir():
        sys.exit(EXIT_FILE_NOT_FOUND)
    key = hashlib.sha256(os.path.normcase(str(p)).encode()).hexdigest()[:16]
    return dict(root_id=key, label=label or p.name, path=str(p))


def save_roots(rows):
    if len({r["root_id"] for r in rows}) != len(rows):
        raise ValueError("Duplicate model root")
    write_json(config_path(), dict(schema_version=2, roots=rows))


def cmd_roots(args):
    if args.cmd == "init":
        if config_path().exists() or index_path().exists():
            raise ValueError("Already initialized; use roots add or rebuild --migrate")
        paths = args.root or [input("模型库目录: ")]
        rows = [root_record(p) for p in paths]
    else:
        rows = roots()
        if args.action == "list":
            print(json.dumps(rows, ensure_ascii=False))
            return 0
        if args.action == "add":
            rows.append(root_record(args.path, args.label))
        else:
            if not any(r["root_id"] == args.root_id for r in rows):
                raise ValueError("Unknown root_id")
            if not args.yes and input("仅移除配置，确认请输入 yes: ") != "yes":
                return 1
            rows = [r for r in rows if r["root_id"] != args.root_id]
    save_roots(rows)
    print("Configuration saved. Run partlib.py scan")
    return 0


def load_index():
    idx = read_json(index_path())
    if idx.get("schema_version", 1) == 1 and isinstance(idx.get("items"), list):
        return idx
    if idx.get("schema_version") != 2 or not isinstance(idx.get("entries"), list):
        raise ValueError("Invalid index")
    mapping = {r["root_id"]: r for r in roots()}
    if list(mapping) != idx.get("roots"):
        raise ValueError("Configuration changed; run scan")
    for entry in idx["entries"]:
        row = mapping[entry["root_id"]]
        entry["label"] = row.get("label", "")
    # Earlier v2 scans used path order. Keep the original single-library tie order.
    order = {key: i for i, key in enumerate(mapping)}
    idx["entries"].sort(key=lambda r: (order[r["root_id"]], r["category"], r["ext"], r["name"]))
    return dict(root=next((r["path"] for r in mapping.values()), None),
                paths={k: v["path"] for k, v in mapping.items()}, items=idx["entries"])


def ensure_root(idx):
    root = idx.get("root")
    if not root or not all(os.path.isdir(p) for p in idx.get("paths", {"": root}).values()):
        sys.stderr.write("ERROR PARTLIB_ROOT_STALE(59): check roots and rescan\n")
        return None
    return root


def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for data in iter(lambda: f.read(1024 * 1024), b""):
            h.update(data)
    return h.hexdigest()


def inside(path, root):
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except ValueError:
        return False


def iter_files(root):
    exts = {".sldprt", ".sldasm", ".step", ".stp", ".stl", ".igs", ".iges",
            ".x_b", ".x_t", ".ipt", ".catpart", ".catproduct", ".sat", ".3mf", ".obj", ".3dm"}
    def scan_error(exc):
        raise exc

    for dirpath, _dirnames, filenames in os.walk(root, onerror=scan_error):
        for fn in filenames:
            ext = os.path.splitext(fn)[1].lower()
            if ext in exts:
                full = os.path.join(dirpath, fn)
                rel = os.path.relpath(full, root)
                try:
                    size = os.path.getsize(full)
                except OSError:
                    size = -1
                yield {
                    "category": rel.split(os.sep)[0],
                    "name": os.path.splitext(fn)[0],
                    "ext": ext.lstrip("."),
                    "rel_path": rel.replace("\\", "/"),
                    "size_kb": round(size / 1024, 1),
                }


def cmd_rebuild(args):
    out = index_path()
    if args.migrate:
        old = read_json(out)
        if args.root or old.get("schema_version", 1) != 1 or config_path().exists():
            raise ValueError("Migration requires an unconfigured v1 index")
        sources = [root_record(old["root"])]
        with out.with_name(out.name + ".v1.bak").open("xb") as backup:
            backup.write(out.read_bytes())
    elif args.root:
        sources = [root_record(p) for p in args.root]
    else:
        sources = roots()
    if not sources:
        raise ValueError("No configured roots")
    entries = []
    seen = set()
    for row in sources:
        root = row["path"]
        if not os.path.isdir(root):
            return EXIT_ROOT_STALE
        for item in iter_files(root):
            path = Path(root) / item["rel_path"]
            real = path.resolve()
            if real in seen or not inside(real, root):
                continue
            seen.add(real)
            st = path.stat()
            item.update(root_id=row["root_id"], size=st.st_size, mtime_ns=st.st_mtime_ns)
            if args.check_hash:
                item["sha256"] = digest(path)
            entries.append(item)
    order = {r["root_id"]: i for i, r in enumerate(sources)}
    entries.sort(key=lambda r: (order[r["root_id"]], r["category"], r["ext"], r["name"]))
    if args.root or args.migrate:
        save_roots(sources)
    write_json(out, dict(schema_version=2, roots=[r["root_id"] for r in sources],
                         count=len(entries), entries=entries))
    print("Indexed %d models" % len(entries))
    return 0


def _sim(a, b):
    """归一化相似度：子串命中 > SequenceMatcher。"""
    if a and a in b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def do_search(items, q, cat=None, exts=None, limit=20):
    qn = (q or "").strip().lower()
    pool = items
    if cat:
        pool = [r for r in pool if qn_free(cat, r["category"])]
    if exts:
        allowed = {e.lstrip(".").lower() for e in exts}
        pool = [r for r in pool if r["ext"].lower() in allowed]
    if not qn:
        return pool[:limit]
    scored = []
    for r in pool:
        hay_name = r["name"].lower()
        hay_cat = r["category"].lower()
        s = max(_sim(qn, hay_name), 0.9 * _sim(qn, hay_cat),
                0.95 if (qn in hay_name or qn in hay_cat) else 0)
        if s < 0.35:
            continue
        scored.append((s, r))
    scored.sort(key=lambda t: (-t[0], t[1]["size_kb"]))
    return [r for _s, r in scored[:limit]]


def qn_free(needle, hay):
    return needle.lower() in hay.lower()

# ---------------------------------------------------------------- 取用 ----

def selected_index(args):
    idx = load_index()
    if args.root_id:
        if args.root_id not in idx.get("paths", {}):
            raise ValueError("Unknown root_id")
        idx["root"] = idx["paths"][args.root_id]
        idx["items"] = [r for r in idx["items"] if r["root_id"] == args.root_id]
    if args.rel_path:
        idx["items"] = [r for r in idx["items"] if r["rel_path"] == args.rel_path]
    return idx


def cmd_fetch(args):
    idx = selected_index(args)
    root = ensure_root({"root": idx["root"]} if args.root_id else idx)
    if root is None:
        return EXIT_ROOT_STALE
    hits = do_search(idx["items"], args.q, cat=args.cat,
                     exts=(args.ext.split(",") if args.ext else None),
                     limit=max(args.n * 3, 10))
    if not hits:
        print(json.dumps({"ok": False, "reason": "no_match", "query": args.q},
                         ensure_ascii=False))
        return 1
    outdir = os.path.abspath(args.out)
    if any(inside(outdir, x) for x in idx.get("paths", {"": root}).values()):
        return EXIT_FILE_NOT_FOUND
    os.makedirs(outdir, exist_ok=True)
    copied = []
    for r in hits[:args.n]:
        base = idx["paths"][r["root_id"]] if "paths" in idx else root
        src = os.path.join(base, r["rel_path"])
        if not inside(src, base):
            return EXIT_FILE_NOT_FOUND
        if not os.path.isfile(src):
            sys.stderr.write(
                "ERROR PARTLIB_FILE_NOT_FOUND(55): 索引条目指向的文件不存在: %s\n"
                % src)
            return EXIT_FILE_NOT_FOUND
        dst = os.path.join(outdir, os.path.basename(src))
        stat = os.stat(src)
        if "size" in r and (stat.st_size, stat.st_mtime_ns) != (r["size"], r["mtime_ns"]):
            return EXIT_FILE_NOT_FOUND
        expected = digest(src) if args.check_hash else None
        if expected and r.get("sha256", expected) != expected:
            return EXIT_FILE_NOT_FOUND
        if os.path.lexists(dst):
            stem, ext = os.path.splitext(dst)
            number = 2
            while os.path.lexists(dst):
                dst = "%s_%d%s" % (stem, number, ext)
                number += 1
        try:
            with open(src, "rb") as source, open(dst, "xb") as target:
                shutil.copyfileobj(source, target)
        except FileExistsError:
            return EXIT_FILE_NOT_FOUND
        if expected and digest(dst) != expected:
            os.remove(dst)
            return EXIT_FILE_NOT_FOUND
        copied.append({**r, "src": src, "dst": dst})
        print(json.dumps({"ok": True, "copied": copied[-1]}, ensure_ascii=False))
    return 0

# ---------------------------------------------------------------- 几何 ----

def _geom_import(path):
    """导入几何，返回 (shape, kind)。build123d 仅内置 step/stl 导入器，
    其余格式分别走 OCP IGES 读取器与 trimesh。"""
    ext = os.path.splitext(path)[1].lower()
    if ext in (".step", ".stp"):
        from build123d import import_step
        return import_step(path), "step"
    if ext == ".stl":
        from build123d import import_stl
        return import_stl(path), "stl"
    if ext in (".igs", ".iges"):
        # build123d 0.13 无 import_iges，直接用 OCP 读取器
        from OCP.IGESControl import IGESControl_Reader
        from OCP.IFSelect import IFSelect_RetDone
        from build123d import Shape
        reader = IGESControl_Reader()
        if reader.ReadFile(path) != IFSelect_RetDone:
            raise RuntimeError("IGES 读取失败: %s" % path)
        reader.TransferRoots()
        return Shape.cast(reader.OneShape()), "iges"
    # 3mf / obj 走 trimesh（网格路线，不做 build123d 转换）
    import trimesh
    m = trimesh.load(path, force="mesh")
    return m, "mesh"


def _export(shape, kind, path):
    if kind == "step":
        from build123d import export_step
        export_step(shape, path)
    elif kind == "stl":
        from build123d import export_stl
        export_stl(shape, path)
    else:
        # iges/3mf/obj 统一落 STEP，保证可回读
        from build123d import export_step
        export_step(shape, path)


def geom_info(path):
    shape, kind = _geom_import(path)
    if kind == "mesh":
        import trimesh
        bb = shape.bounds                      # (min[3], max[3])
        sizes = [float(bb[1][i] - bb[0][i]) for i in range(3)]
        return {"kind": kind, "size_mm": [round(s, 3) for s in sizes],
                "faces": int(len(shape.faces)),
                "volume_mm3": round(float(abs(shape.volume)), 1)}
    bb = shape.bounding_box()
    return {
        "kind": kind,
        "size_mm": [round(bb.size.X, 3), round(bb.size.Y, 3), round(bb.size.Z, 3)],
        "faces": len(shape.faces()),
        "volume_mm3": round(float(shape.volume), 1),
    }


def geom_scale(path, factor, out_path, out_kind=None):
    shape, kind = _geom_import(path)
    if kind == "mesh":
        shape.apply_scale(factor)
        shape.export(out_path)
        return "mesh"
    shape = shape.scale(factor)
    okind = out_kind or (kind if kind in ("step", "stl") else "step")
    _export(shape, okind, out_path)
    return okind


def cmd_info(args):
    try:
        info = geom_info(os.path.abspath(args.file))
    except ImportError:
        sys.stderr.write("ERROR PARTLIB_DEP_MISSING(57): 需要 build123d，"
                         "请执行 python -m pip install build123d\n")
        return EXIT_DEP_MISSING
    except Exception as e:
        sys.stderr.write("ERROR PARTLIB_SCALE_FAILED(54): %s\n" % e)
        return EXIT_SCALE_FAILED
    print(json.dumps({"ok": True, "file": os.path.abspath(args.file), **info},
                     ensure_ascii=False))
    return 0

# ------------------------------------------------------- SolidWorks 缩放 ----
# 真机踩坑记录（SW2024 中文版 + win32com 后期绑定）：
#   1. Extension.SaveAs 第 4 参 ExportData 传 None 直接"类型不匹配" -> 用 SaveAs3。
#   2. doc.Close() 在 SaveAs3 之后会触发 RPC 崩溃 -> 用 sw.CloseDoc(标题)。
#   3. doc.GetBox / FeatureManager.FeatureScale3 后期绑定均 AttributeError；
#      FeatureScale2/3 在 SW2024 已被 InsertScale 取代，但 RunMacro 路线
#      真机反复挂死（COM 调用可能永不返回，见 api_quirks §15）。
#      => 最终方案：SLDPRT --SaveAs3--> STEP --build123d 缩放--> STEP --SaveAs3--> SLDPRT。
#         每一步都经真机验证；代价是产物特征树退化为导入实体（对外形/装配无影响）。
#   4. 工作线程必须自己 CoInitialize + Dispatch（sw_native.py 纪律）。

def _p(msg):
    sys.stderr.write("[partlib] %s\n" % msg)


def _sw_load(sw, path):
    """按扩展名分派打开方式（真机验证的纪律）：
    · SLDPRT/SLDASM -> OpenDoc6（稳定）
    · STEP/STP      -> LoadFile2（OpenDoc6 开 STEP 会 RPC 崩溃）
    LoadFile2 返回 Boolean、文档从 ActiveDoc 取。返回 (doc|None, note)。"""
    ext = os.path.splitext(path)[1].lower()
    if ext in (".step", ".stp", ".stl", ".igs", ".iges"):
        loaded = sw.LoadFile2(path, "r")
        doc = sw.ActiveDoc
        if not loaded or doc is None:
            return None, "LoadFile2 失败 loaded=%s doc=%s" % (loaded, doc)
        return doc, ""
    import pythoncom
    import win32com.client
    errs = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    warns = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    doc_type = 2 if ext == ".sldasm" else 1
    doc = sw.OpenDoc6(path, doc_type, 1, "", errs, warns)
    import sw_native as N
    if doc is None or errs.value or N.path_key(doc.GetPathName) != N.path_key(path):
        return None, "OpenDoc6 失败 err=%s" % errs.value
    return doc, ""


def _sw_probe_step(sw, src, tmp_probe):
    """模型 -> STEP 探针（量包围盒用）。返回 (ok, note)。"""
    import sw_native as N
    before = N.dispatch_snapshot(sw)
    doc, note = _sw_load(sw, src)
    if not N.dispatch_owned(sw, doc, before):
        return False, note or "Source is already open"
    title = doc.GetTitle
    try:
        if doc.SaveAs3(tmp_probe, 0, 1) != 0:
            return False, "STEP probe save failed"
    finally:
        N.dispatch_close(sw, doc, before)
    return True, title


def sw_scale_vba(src, target_dim, dim, out_path):
    """SLDPRT/SLDASM 缩放：SW 转出 STEP -> 离线等比缩放 -> SW 转回 SLDPRT。"""
    try:
        import pythoncom
        import win32com.client
    except ImportError:
        sys.stderr.write("ERROR PARTLIB_DEP_MISSING(57): 需要 pywin32，"
                         "请执行 python -m pip install pywin32\n")
        return EXIT_DEP_MISSING
    import tempfile
    src = os.path.abspath(src)
    out_path = os.path.abspath(out_path)
    if not os.path.exists(src):
        sys.stderr.write("ERROR PARTLIB_FILE_NOT_FOUND(55): %s\n" % src)
        return EXIT_FILE_NOT_FOUND

    pythoncom.CoInitialize()
    tmp_probe = None
    tmp_scaled = None
    try:
        _p("启动 SolidWorks COM ...")
        import sw_native as N
        sw = N.dispatch_2024()
        sw.Visible = True
        _p("SW 就绪 %s" % getattr(sw, "RevisionNumber", "?"))

        # --- 第一步：探针 STEP ---
        _p("打开 %s 转探针 STEP ..." % os.path.basename(src))
        tmp_probe = os.path.join(tempfile.gettempdir(),
                                 "partlib_probe_%d.step" % os.getpid())
        ok, msg = _sw_probe_step(sw, src, tmp_probe)
        if not ok:
            sys.stderr.write("ERROR PARTLIB_SCALE_FAILED(54): %s\n" % msg)
            return EXIT_SCALE_FAILED

        # --- 第二步：离线量包围盒并缩放 ---
        _p("离线解析包围盒 ...")
        try:
            info = geom_info(tmp_probe)
        except Exception as e:
            sys.stderr.write("ERROR PARTLIB_SCALE_FAILED(54): 探针解析失败 %s\n" % e)
            return EXIT_SCALE_FAILED
        sizes = info["size_mm"]
        if dim is None:
            axis = sizes.index(max(sizes))     # 默认以最长轴为准
        else:
            axis = {"x": 0, "y": 1, "z": 2}[dim]
        base = sizes[axis]
        if base <= 0:
            sys.stderr.write("ERROR PARTLIB_SCALE_FAILED(54): 包围盒该维度为 0\n")
            return EXIT_SCALE_FAILED
        factor = target_dim / base
        _p("factor=%.4f 离线缩放 ..." % factor)

        tmp_scaled = os.path.join(tempfile.gettempdir(),
                                  "partlib_scaled_%d.step" % os.getpid())
        try:
            geom_scale(tmp_probe, factor, tmp_scaled)
        except Exception as e:
            sys.stderr.write("ERROR PARTLIB_SCALE_FAILED(54): 缩放失败 %s\n" % e)
            return EXIT_SCALE_FAILED

        # --- 第三步：缩放后 STEP 转回 SLDPRT ---
        _p("STEP 转回 SLDPRT ...")
        before = N.dispatch_snapshot(sw)
        if any(N.path_key(d.GetPathName) == N.path_key(out_path) for d in before):
            return EXIT_SCALE_FAILED
        doc, note = _sw_load(sw, tmp_scaled)
        if not N.dispatch_owned(sw, doc, before):
            return EXIT_SCALE_FAILED
        try:
            rc = doc.SaveAs3(out_path, 0, 1)
        finally:
            N.dispatch_close(sw, doc, before)
        if rc != 0:
            sys.stderr.write("ERROR PARTLIB_SCALE_FAILED(54): SaveAs3 SLDPRT rc=%s\n" % rc)
            return EXIT_SCALE_FAILED
        if not os.path.exists(out_path):
            sys.stderr.write("ERROR PARTLIB_SCALE_FAILED(54): 输出缺失 %s\n" % out_path)
            return EXIT_SCALE_FAILED

        print(json.dumps({
            "ok": True, "src": src, "out": out_path,
            "method": "step_roundtrip",
            "note": "特征树已退化为导入实体（外形/装配不受影响）",
            "factor": round(factor, 6),
            "size_before_mm": sizes,
            "size_after_mm": [round(s * factor, 3) for s in sizes],
            "axis": ["x", "y", "z"][axis],
        }, ensure_ascii=False))
        return 0
    finally:
        for t in (tmp_probe, tmp_scaled):
            if t and os.path.exists(t):
                try:
                    os.remove(t)
                except OSError:
                    pass
        pythoncom.CoUninitialize()

def cmd_scale(args):
    src = os.path.abspath(args.file)
    if not os.path.exists(src):
        sys.stderr.write("ERROR PARTLIB_FILE_NOT_FOUND(55): %s\n" % src)
        return EXIT_FILE_NOT_FOUND
    ext = os.path.splitext(src)[1].lower()

    suffix = ext if ext in (".obj", ".3mf") else ".step"
    if ext in SW_OK:
        suffix = ".SLDPRT"
    protected = [r["path"] for r in roots()] if config_path().exists() else []
    if not protected and index_path().is_file():
        legacy = read_json(index_path()).get("root")
        if legacy:
            protected.append(legacy)
    # Preserve adjacent output for working copies. Never default to a library.
    folder = os.getcwd() if any(inside(src, r) for r in protected) else os.path.dirname(src)
    out = os.path.abspath(args.out or os.path.join(folder, Path(src).stem + "_scaled" + suffix))
    if (os.path.lexists(out) or not math.isfinite(args.target_dim) or args.target_dim <= 0
            or any(inside(out, r) for r in protected)):
        sys.stderr.write("ERROR PARTLIB_SCALE_FAILED(54): use a fresh output outside the library and a positive dimension\n")
        return EXIT_SCALE_FAILED

    if ext in GEOM_OK:
        try:
            info0 = geom_info(src)
        except ImportError:
            sys.stderr.write("ERROR PARTLIB_DEP_MISSING(57): 需要 build123d，"
                             "请执行 python -m pip install build123d\n")
            return EXIT_DEP_MISSING
        except Exception as e:
            sys.stderr.write("ERROR PARTLIB_SCALE_FAILED(54): 读取失败 %s\n" % e)
            return EXIT_SCALE_FAILED
        cur = info0["size_mm"]
        if args.dim == "auto":
            axis = cur.index(max(cur))
        else:
            axis = {"x": 0, "y": 1, "z": 2}[args.dim]
        base = cur[axis]
        if base <= 0:
            sys.stderr.write("ERROR PARTLIB_SCALE_FAILED(54): 包围盒该维度为 0\n")
            return EXIT_SCALE_FAILED
        factor = args.target_dim / base
        try:
            okind = geom_scale(src, factor, out)
        except Exception as e:
            sys.stderr.write("ERROR PARTLIB_SCALE_FAILED(54): %s\n" % e)
            return EXIT_SCALE_FAILED
        info1 = geom_info(out)
        print(json.dumps({
            "ok": True, "src": src, "out": out, "format": okind,
            "factor": round(factor, 6),
            "size_before_mm": cur, "size_after_mm": info1["size_mm"],
            "note": "STEP 离线缩放按几何体重写，参数化特征不保留",
        }, ensure_ascii=False))
        return 0

    if ext in SW_OK:
        rc = sw_scale_vba(src, args.target_dim,
                          None if args.dim == "auto" else args.dim, out)
        return rc

    sys.stderr.write("ERROR PARTLIB_SCALE_UNSUPPORTED(53): 格式 %s 不支持缩放"
                     "（支持 %s / %s）\n" % (ext, sorted(GEOM_OK), sorted(SW_OK)))
    return EXIT_SCALE_UNSUPPORTED


# ---------------------------------------------------------------- 自检 ----

def cmd_selftest(args):
    fails = []

    def case(name, ok, extra=""):
        print(("  PASS " if ok else "  FAIL ") + name
              + (("  [%s]" % extra) if extra else ""))
        if not ok:
            fails.append(name)

    with tempfile.TemporaryDirectory() as tmp:
        case("temporary root", ensure_root({"root": tmp}) == tmp)
    # 2) ensure_root 负向：目录不存在
    bad = os.path.join(tempfile.gettempdir(), "partlib_no_such_root_%d" % os.getpid())
    case("ensure_root 失效 root 判死", ensure_root({"root": bad}) is None)
    # 3) ensure_root 负向：空 root
    case("ensure_root 空 root 判死", ensure_root({"root": ""}) is None)
    # 4) 集成：失效 root 的索引让 search/fetch 报 root_stale（不再静默、不再 traceback）
    tmpd = tempfile.mkdtemp(prefix="pl-st-")
    try:
        bad_idx = os.path.join(tmpd, "index.json")
        with open(bad_idx, "w", encoding="utf-8") as fh:
            json.dump({"root": bad, "items": [
                {"category": "x", "name": "y", "ext": "step",
                 "rel_path": "x/y.step", "size_kb": 1}]}, fh)
        env = dict(os.environ)
        env["PARTLIB_INDEX_OVERRIDE"] = bad_idx
        here = os.path.abspath(__file__)
        ps = subprocess.run([sys.executable, here, "search", "--q", "y"],
                            capture_output=True, text=True, env=env)
        case("集成：失效 root → search 报 root_stale(59)",
             ps.returncode == EXIT_ROOT_STALE and "root_stale" in ps.stdout,
             "rc=%s" % ps.returncode)
        pf = subprocess.run([sys.executable, here, "fetch", "--q", "y", "--out", tmpd],
                            capture_output=True, text=True, env=env)
        case("集成：失效 root → fetch 判 EXIT_ROOT_STALE(59)",
             pf.returncode == EXIT_ROOT_STALE, "rc=%s" % pf.returncode)
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)
    with tempfile.TemporaryDirectory() as tmp:
        lib = Path(tmp) / "lib"
        lib.mkdir()
        (lib / "sample.step").write_bytes(b"sample")
        env = dict(os.environ, PARTLIB_INDEX_OVERRIDE=str(Path(tmp) / "index.json"))
        for cmd in (["rebuild", "--root", str(lib)], ["fetch", "--q", "sample",
                     "--out", tmp, "--check-hash"]):
            result = subprocess.run([sys.executable, __file__] + cmd, env=env, capture_output=True)
            case(cmd[0], result.returncode == 0)
        case("copy verified", (Path(tmp) / "sample.step").is_file())

    print()
    if fails:
        print("PARTLIB_SELFTEST_FAILED %d 项" % len(fails))
        return 1
    print("PARTLIB_SELFTEST_OK")
    return 0

# ---------------------------------------------------------------- main ----

def cmd_search(args):
    idx = selected_index(args)
    root = ensure_root({"root": idx["root"]} if args.root_id else idx)
    if root is None:
        print(json.dumps({"ok": False, "reason": "root_stale",
                          "root": idx.get("root")}, ensure_ascii=False))
        return EXIT_ROOT_STALE
    hits = do_search(idx["items"], args.q, cat=args.cat,
                     exts=(args.ext.split(",") if args.ext else None),
                     limit=args.limit)
    out = {"ok": True, "count": len(hits), "root": root, "hits": hits}
    if "paths" in idx:
        out["roots"] = idx["paths"]
    # 品类错配提醒（v1.8.3.4）：关键词命中 ≠ 同一种东西。
    #
    # 真机踩过：搜「散热器」命中 3 条，全标着 category=散热器，看着像是 T0 命中；
    # 实际是 Radiator / 3x140mm 30-FPI Copper —— **水冷冷排**，不是 CPU 塔式风冷，
    # 两者形状与用途完全不同。当时我把这个当成「本地库有散热器」的证据，
    # 给「无原型可锻造」这句话提供了假支撑。
    #
    # 为什么按 category 分组抓不到：品类标签本身就粗，三条全是「散热器」。
    # 只能看**名字里的品类标志词**。命中跨品类也一起报（那是另一种混）。
    q = str(getattr(args, "q", "") or "").lower()
    _liquid = ("radiator", "冷排", "水冷", "液冷", "liquid")
    odd = [str(h.get("name") or "") for h in hits
           if any(w in str(h.get("name") or "").lower() for w in _liquid)
           and not any(w in q for w in _liquid)]
    cats = sorted({str(h.get("category") or "") for h in hits} - {""})
    tips = []
    if odd:
        tips.append("其中 %s 是**水冷冷排/液冷件**（radiator），跟塔式风冷、散热片"
                    "不是一回事。取用前核对品类；对不上按 no_match 记，"
                    "并写进 shape_source.probes[].note —— 别拿它当「查过了」的证据。"
                    % "/".join(odd[:3]))
    if len(cats) > 1:
        tips.append("命中跨 %d 个品类（%s），同理先看品类再取用。"
                    % (len(cats), " / ".join(cats)))
    if tips:
        out["category_warning"] = "关键词命中不等于同一种东西。" + "；".join(tips)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0


def main():
    ap = argparse.ArgumentParser(description="本地零件模型库：搜索/取用/缩放")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("search", help="模糊搜索索引")
    p.add_argument("--q", default="", help="关键词（零件名/分类名，中英文皆可）")
    p.add_argument("--cat", default=None, help="限定分类")
    p.add_argument("--ext", default=None, help="限定格式，如 sldprt,step")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--root-id")
    p.add_argument("--rel-path")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("fetch", help="搜索并复制到运行目录")
    p.add_argument("--q", required=True)
    p.add_argument("--root-id")
    p.add_argument("--rel-path")
    p.add_argument("--cat", default=None)
    p.add_argument("--ext", default=None)
    p.add_argument("--check-hash", action="store_true")
    p.add_argument("--n", type=int, default=1)
    p.add_argument("--out", default=".", help="输出目录")
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("scale", help="等比缩放到目标尺寸")
    p.add_argument("--file", required=True)
    p.add_argument("--target-dim", type=float, required=True, help="目标尺寸 mm")
    p.add_argument("--dim", default="auto", choices=["auto", "x", "y", "z"],
                   help="以哪个维度为准（默认 auto，自动取最长轴）")
    p.add_argument("--out", default=None, help="输出文件（缺省 *_scaled）")
    p.set_defaults(func=cmd_scale)

    p = sub.add_parser("info", help="打印包围盒等信息")
    p.add_argument("--file", required=True)
    p.set_defaults(func=cmd_info)

    p = sub.add_parser("init")
    p.add_argument("--root", action="append")
    p.set_defaults(func=cmd_roots)
    p = sub.add_parser("roots")
    p.set_defaults(func=cmd_roots)
    actions = p.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    add = actions.add_parser("add")
    add.add_argument("path")
    add.add_argument("--label")
    remove = actions.add_parser("remove")
    remove.add_argument("root_id")
    remove.add_argument("--yes", action="store_true")

    p = sub.add_parser("rebuild", aliases=["scan"])
    p.add_argument("--root", action="append")
    p.add_argument("--check-hash", action="store_true")
    p.add_argument("--migrate", action="store_true")
    p.set_defaults(func=cmd_rebuild)

    p = sub.add_parser("selftest", help="内置自检（无需 SolidWorks）")
    p.set_defaults(func=cmd_selftest)

    args = parse_cli(ap)
    try:
        sys.exit(args.func(args))
    except (OSError, ValueError, TypeError, KeyError, EOFError) as exc:
        sys.stderr.write("ERROR PARTLIB_INDEX_MISSING(56): %s; run init and scan\n" % exc)
        sys.exit(EXIT_INDEX_MISSING)


if __name__ == "__main__":
    main()
