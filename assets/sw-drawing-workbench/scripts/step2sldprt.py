#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""step2sldprt.py —— 把 STEP 批量转成真实 SLDPRT（SW2024 COM）

## 为什么需要它

原链路缺了这一环：`assets/sample_job/three_parts/step_to_sldprt.py` 只是**夹具**，
JOBS 列表是写死的。真实作业时 Agent 只能临场抄改一份，容易踩坑。
本脚本把它做成通用 CLI，闭环 partforge(STEP) → SLDPRT → AddComponent5。

## 用法

    python scripts/step2sldprt.py --probe
    python scripts/step2sldprt.py --in-dir C:/cad/run/j1/parts --out-dir C:/cad/source
    python scripts/step2sldprt.py --map mapping.json --out-dir C:/cad/source
        mapping.json = [{"step": "hex_bolt.step", "sldprt": "外六角螺栓M8x40.SLDPRT"}]
    python scripts/step2sldprt.py --in-dir parts --out-dir src --material "普通碳钢"

## 退出码（专用号段 50-52）

    50 SW_COM_MISSING      pywin32 未安装
    51 SW_HOST_NOT_FOUND   连不上 SolidWorks
    52 STEP_CONVERT_FAILED 有零件转换失败
"""
import argparse
import glob
import json
import os
import sys
import time

from logio import parse_cli

EXIT_OK = 0
EXIT_COM_MISSING = 50
EXIT_HOST_NOT_FOUND = 51
EXIT_CONVERT_FAILED = 52

try:
    import win32com.client
except ImportError:
    sys.stderr.write(
        "ERROR SW_COM_MISSING: pywin32 未安装。\n"
        "  请先执行：python -m pip install pywin32\n"
        "  注意用 `python -m pip`，不要用裸 `pip`（本机会装到另一个解释器）。\n")
    sys.exit(EXIT_COM_MISSING)


def connect(visible=True):
    """连 SolidWorks。连不上要给出可执行指引，而不是抛 COM 异常。"""
    try:
        import sw_native as N
        sw = N.dispatch_2024()
    except Exception as exc:
        sys.stderr.write(
            "ERROR SW_HOST_NOT_FOUND: 无法创建 SldWorks.Application（%s）\n"
            "  检查：① 本机是否安装 SolidWorks 2024 ② 是否以桌面会话运行（服务会话下 COM 不可用）\n"
            "  也可用 `python scripts/sw_native.py --probe` 复核宿主探测结果。\n" % exc)
        sys.exit(EXIT_HOST_NOT_FOUND)
    try:
        if visible:
            sw.Visible = True
    except Exception:
        pass
    return sw


def probe():
    sw = connect(visible=False)
    try:
        rev = sw.RevisionNumber
    except Exception:
        rev = "?"
    print("SW_HOST_OK rev=%s" % rev)
    return 0 if str(rev).startswith("32") else 0


def convert_one(sw, src, dst, material=None):
    """单个 STEP → SLDPRT。

    坑（见 references/sw2024_api_quirks.md）：
      · ISldWorks::LoadFile2 返回 **Boolean**，文档必须从 ActiveDoc 取，
        直接把返回值当 ModelDoc2 用会报 'bool' object has no attribute 'SaveAs3'。
    """
    rec = {"step": src, "sldprt": dst}
    if not os.path.isfile(src):
        rec.update(ok=False, error="STEP 不存在")
        return rec
    import sw_native as N
    before = N.dispatch_snapshot(sw)
    if any(N.path_key(d.GetPathName) == N.path_key(dst) for d in before):
        rec.update(ok=False, error="Output already open")
        return rec
    t = time.time()
    loaded = sw.LoadFile2(src, "r")
    doc = sw.ActiveDoc
    if not loaded or not N.dispatch_owned(sw, doc, before):
        rec.update(ok=False, error="LoadFile2 失败 loaded=%s doc=%s" % (loaded, doc))
        return rec

    if material:
        try:
            # 第三个参数是材料数据库名，中文版/英文版库名不同，失败不影响几何
            doc.SetMaterialPropertyName2("", "SolidWorks Materials", material)
            rec["material"] = material
        except Exception as exc:
            rec["material_error"] = "%s: %s" % (type(exc).__name__, exc)

    def save():
        rec["save_ret"] = doc.SaveAs3(dst, 0, 1)
        return rec["save_ret"]

    ok = N.checked_save(dst, [("SaveAs3", save)])
    size = os.path.getsize(dst) if ok else 0
    rec.update(ok=bool(ok and size > 1024), bytes=size,
               seconds=round(time.time() - t, 1))
    N.dispatch_close(sw, doc, before)
    return rec


def main(argv=None):
    ap = argparse.ArgumentParser(description="STEP → SLDPRT 批量转换（SW2024 COM）")
    ap.add_argument("--probe", action="store_true", help="只探测宿主")
    ap.add_argument("--in-dir", default=None, help="STEP 所在目录")
    ap.add_argument("--out-dir", default=None)
    ap.add_argument("--map", default=None, help="显式映射 JSON")
    ap.add_argument("--material", default=None, help="可选：写入材料名（失败不影响几何）")
    ap.add_argument("--json", dest="json_out", default=None)
    args = parse_cli(ap, argv)

    if args.probe:
        return probe()

    if not args.out_dir:
        ap.error("需要 --out-dir")
    os.makedirs(args.out_dir, exist_ok=True)

    jobs = []
    if args.map:
        for it in json.load(open(args.map, "r", encoding="utf-8")):
            jobs.append((it["step"], os.path.join(args.out_dir, it["sldprt"])))
    elif args.in_dir:
        for p in sorted(glob.glob(os.path.join(args.in_dir, "*.step")) +
                        glob.glob(os.path.join(args.in_dir, "*.stp"))):
            jobs.append((p, os.path.join(args.out_dir,
                                         os.path.splitext(os.path.basename(p))[0] + ".SLDPRT")))
    else:
        ap.error("需要 --in-dir 或 --map")

    sw = connect()
    try:
        sw.CloseAllDocuments(True)
    except Exception:
        pass

    results = [convert_one(sw, s, d, args.material) for s, d in jobs]
    ok = sum(1 for r in results if r.get("ok"))
    out = {"total": len(results), "ok": ok, "results": results}
    txt = json.dumps(out, ensure_ascii=False, indent=2)
    if args.json_out:
        os.makedirs(os.path.dirname(os.path.abspath(args.json_out)), exist_ok=True)
        with open(args.json_out, "w", encoding="utf-8") as fh:
            fh.write(txt)
    print(txt)
    return EXIT_OK if ok == len(results) else EXIT_CONVERT_FAILED


if __name__ == "__main__":
    sys.exit(main())
