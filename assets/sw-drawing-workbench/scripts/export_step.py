#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""export_step.py —— 把装配体导出成**可编辑的 STEP 装配体**并落产品中文名。

## 为什么需要它

交付链路此前缺了最后一环，只剩两个中间产物：

- `assembly_v5.SLDASM` —— SW 原生格式，**只有 SW 能开**，且名字是过程版本号；
- `assembly.stl` —— 三角网格，**不是可编辑几何**（导入任何 CAD 都是一坨面片，
  没有零件树、没有特征、改不动尺寸）。

用户要的是「包含很多零件组装而成的真实的可编辑的装配体 STEP 文件」，
并且文件名应当是产品名（让他做个电脑机箱 → 交付 `电脑机箱.STEP`），
而不是 `assembly_v5` 这种每轮迭代换出来的版本号。

本脚本补的就是这一环：`SLDASM → STEP(装配体结构) + 中文名落盘 + 回读验证`。

## 用法

    # 直接指定名字（产品名，中文）
    python scripts/export_step.py C:/cad/run/pc-case-001/assembly_v5.SLDASM \
        --name 电脑机箱 --out-dir C:/cad/run/pc-case-001/deliver

    # 名字从合同 job.name 取（推荐：合同里声明什么，交付就叫什么）
    python scripts/export_step.py <asm> --from-contract cad_job.yaml \
        --out-dir C:/cad/run/pc-case-001/deliver

    # 同时把原生 SLDASM 也存成产品名
    python scripts/export_step.py <asm> --name 电脑机箱 --out-dir D --also-native

## 退出码（专用号段 80-83）

    80 STEP_COM_MISSING      comtypes / SW 起不来
    81 STEP_OPEN_FAILED      装配体打不开或不是装配体
    82 STEP_SAVE_FAILED      SaveAs 没落盘（含"已存在路径静默空操作"）
    83 STEP_INVALID          文件出了但不是合法装配体 STEP
                             （无 ISO-10303-21 头 / 无 NEXT_ASSEMBLY_USAGE_OCCURRENCE
                             = 零件被拍平成一个整体，下游打开改不动零件）
"""
import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

EXIT_OK = 0
EXIT_COM_MISSING = 80
EXIT_OPEN_FAILED = 81
EXIT_SAVE_FAILED = 82
EXIT_INVALID = 83

SW_DOC_ASSEMBLY = 2
SAVE_AS_CURRENT_VERSION = 0
SAVE_AS_OPTIONS_SILENT = 1
# swUserPreferenceIntegerValue_e.swStepAP（203=AP203 / 214=AP214）。
# 本机实测：枚举 id=75 的当前值是 203，写入 214 生效。
SW_STEP_AP = 75
STEP_AP_TARGET = 214

# 过程版本号 / 占位名：出现这些说明交付名是迭代编号而不是产品名
PROCESS_NAME_RE = re.compile(
    r"(?i)(^|_)(assembly|asm|model|part|output|result|test|untitled|final)(_|$)"
    r"|(_v\d+$)|(^v\d+$)")


def log(msg):
    sys.stderr.write("[export_step] %s\n" % msg)


def bad_name(name: str):
    """交付名是不是过程编号/占位名。返回理由，合法返回 None。"""
    if not name or not name.strip():
        return "为空"
    if PROCESS_NAME_RE.search(name):
        return "是过程版本号/占位名（应为产品名，如 电脑机箱）"
    return None


def read_step_stats(path: str) -> dict:
    """回读 STEP 文本，统计装配结构实体。不解析几何，只数关键字。

    判定「可编辑装配体」的三条证据：
      1. ISO-10303-21 头（是 STEP 不是别的）；
      2. NEXT_ASSEMBLY_USAGE_OCCURRENCE —— 有它才有零件树，
         否则就是被拍平成一个整体，导入后改不动零件；
      3. CLOSED_SHELL / ADVANCED_BREP... —— 实体数，用来核对零件没丢。
    """
    out = {"path": path, "size_bytes": os.path.getsize(path)}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            txt = fh.read()
    except OSError as exc:
        return {"ok": False, "reason": "读不回来：%s" % exc}
    out["ok"] = True
    out["iso_header"] = txt.lstrip().startswith("ISO-10303-21")
    out["n_occurrence"] = txt.count("NEXT_ASSEMBLY_USAGE_OCCURRENCE")
    out["n_product"] = txt.count("PRODUCT ")
    out["n_shell"] = txt.count("CLOSED_SHELL")
    out["n_brep"] = txt.count("ADVANCED_BREP_SHAPE_REPRESENTATION")
    m = re.search(r"FILE_NAME\s*\(\s*'([^']*)'", txt)
    out["file_name_field"] = m.group(1) if m else None
    m = re.search(r"FILE_DESCRIPTION\s*\(\s*\(([^)]*)\)", txt)
    out["file_description"] = m.group(1).strip("' ") if m else None
    # AP 从 FILE_DESCRIPTION 读（SW 写的是 'STEP AP203' / 'STEP AP214' 这种），
    # 不靠 FILE_SCHEMA：AP203/AP214 的 schema 名都是 CONFIG_CONTROL_DESIGN，
    # 按 schema 名分辨不出版本。
    m = re.search(r"FILE_DESCRIPTION\s*\(\s*\(\s*'([^']*)'", txt)
    desc = (m.group(1) if m else "") or ""
    ap = None
    for key in ("AP203", "AP214", "AP242"):
        if key in desc.upper():
            ap = key
            break
    out["step_ap"] = ap
    out["file_description_1"] = desc
    return out


def save_routes(doc, path: str):
    """多条导出路线依次尝试，只看文件是否真的出现且指纹变了。"""
    import sw_native as N

    if not os.path.isfile(path):
        sig_before = None
    else:
        sig_before = N._file_sig(path)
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
        routes.append(("Extension.SaveAs",
                       lambda: ext.SaveAs(path, SAVE_AS_CURRENT_VERSION,
                                          SAVE_AS_OPTIONS_SILENT, None, 0, 0)))
    routes.append(("doc.SaveAs3",
                   lambda: doc.SaveAs3(path, SAVE_AS_CURRENT_VERSION,
                                       SAVE_AS_OPTIONS_SILENT)))
    routes.append(("N.save_as", lambda: N.save_as(doc, path)))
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


def export_parts(sw, doc, out_dir, log_lines=None) -> list:
    """把装配体里每个组件逐个导出成 STEP 零件。

    「可编辑装配体」的完整含义 = 一个 STEP 装配体（有零件树）+ 每个零件的
    STEP（能单独打开改尺寸）。只给装配体不给零件，下游想改某个件还得先拆。
    """
    import sw_native as N
    SW = N.load_typelib()
    sw = None
    os.makedirs(out_dir, exist_ok=True)
    asm = doc.QueryInterface(SW.IAssemblyDoc)
    done, failed = [], []
    for comp in N.components(asm, doc=doc):
        try:
            nm = str(comp.Name2)
        except Exception:
            continue
        # 组件名带实例后缀（支撑柱_1-1 / 风扇-1），零件文件名去掉它 ——
        # 交付给用户的是零件，不是装配树里的实例。
        nm = re.sub(r"-\d+$", "", nm) or nm
        # comtypes 下 GetModelDoc2 是**属性不是方法**（写成 () 会拿 dispatch
        # 再去调用它 → TypeError: '_Dispatch' object is not callable）。
        sub = None
        try:
            sub = comp.GetModelDoc2
            if callable(sub):
                sub = sub()
        except Exception:
            sub = None
        if sub is None:
            # 轻量/未加载：按路径打开
            p = None
            try:
                p = str(comp.GetPathName())
            except Exception:
                p = None
            if not p or not os.path.isfile(p):
                failed.append((nm, "拿不到零件文档"))
                continue
            try:
                res = sw.OpenDoc6(os.path.normpath(p), 1, 0, "", 0, 0)
                sub = res[-1] if isinstance(res, (tuple, list)) else res
            except Exception as exc:
                sub = None
                failed.append((nm, "OpenDoc6: %s" % str(exc)[:60]))
        if sub is None:
            failed.append((nm, "打不开零件"))
            continue
        dst = os.path.join(out_dir, "%s.STEP" % nm)
        ok, _ = save_routes(sub, dst)
        (done if ok else failed).append((nm, dst if ok else "SaveAs 未落盘"))
        if log_lines is not None:
            log_lines.append("PART_STEP %s %s" % ("OK" if ok else "FAILED", nm))
    return done, failed


def run(asm_path, name, out_dir, also_native=False, report=None,
        from_contract=None, parts_dir=None):
    if from_contract:
        try:
            import yaml
            with open(from_contract, "r", encoding="utf-8") as fh:
                c = yaml.safe_load(fh) or {}
            name = ((c.get("job") or {}).get("name") or "").strip() or name
        except Exception as exc:
            log("WARN 读合同取产品名失败（%s），沿用 --name" % str(exc)[:80])

    why = bad_name(name)
    if why:
        log("FATAL STEP_BAD_NAME 交付名 %r %s" % (name, why))
        return EXIT_INVALID, {"ok": False, "error": "STEP_BAD_NAME", "detail": why}

    if not os.path.isfile(asm_path):
        log("FATAL STEP_OPEN_FAILED 装配体不存在：%s" % asm_path)
        return EXIT_OPEN_FAILED, {"ok": False, "error": "STEP_OPEN_FAILED"}

    try:
        import sw_native as N
        sw, how = N.connect()
    except Exception as exc:
        log("FATAL STEP_COM_MISSING 连不上 SW：%s" % exc)
        return EXIT_COM_MISSING, {"ok": False, "error": "STEP_COM_MISSING"}

    try:
        res = sw.OpenDoc6(asm_path, SW_DOC_ASSEMBLY, 1, "", 0, 0)
    except Exception as exc:
        log("FATAL STEP_OPEN_FAILED OpenDoc6: %s" % exc)
        return EXIT_OPEN_FAILED, {"ok": False, "error": "STEP_OPEN_FAILED"}
    # ★ 不能只信 sw.IActiveDoc2：会话里若还残留上一轮打开的零件，
    #   打开装配体后活动文档仍是那个零件（真机实测：返回 脚垫.SLDPRT）。
    #   OpenDoc6 在 comtypes 下返回 [errors, warnings, IModelDoc2]。
    doc = None
    if isinstance(res, (list, tuple)):
        for x in res:
            if hasattr(x, "GetType"):
                doc = x
                break
    if doc is None:
        doc = sw.IActiveDoc2
    try:
        N.activate_doc(sw, N.doc_title(doc))
    except Exception:
        pass
    if doc is None or doc.GetType() != SW_DOC_ASSEMBLY:
        log("FATAL STEP_OPEN_FAILED 打开后不是装配体")
        return EXIT_OPEN_FAILED, {"ok": False, "error": "STEP_OPEN_FAILED"}
    N.activate_doc(sw, N.doc_title(doc))
    SW = N.load_typelib()
    ncomp = len(N.components(doc.QueryInterface(SW.IAssemblyDoc), doc=doc))
    log("ASM_OPEN comps=%d title=%s" % (ncomp, N.doc_title(doc)))
    if ncomp == 0:
        log("FATAL STEP_INVALID 装配体里没有组件")
        return EXIT_INVALID, {"ok": False, "error": "STEP_NO_COMPONENT"}

    # STEP 版本：AP203 是 SW 默认，但它是「配置控制设计」，不带外观/图层，
    # 且是各 CAD 里最保守的一档。AP214 是工业交换的默认档（保留零件名与外观）。
    # swUserPreferenceIntegerValue_e.swStepAP = 75（本机实测：枚举表里只有
    # id=75 的当前值是 203/214，写入 214 后回读确认）。
    ap_note = ""
    try:
        before = sw.GetUserPreferenceIntegerValue(SW_STEP_AP)
        if before != STEP_AP_TARGET:
            sw.SetUserPreferenceIntegerValue(SW_STEP_AP, STEP_AP_TARGET)
        after = sw.GetUserPreferenceIntegerValue(SW_STEP_AP)
        ap_note = "swStepAP %s->%s" % (before, after)
    except Exception as exc:
        ap_note = "swStepAP 设置失败（沿用 SW 默认）：%s" % str(exc)[:60]
    log("STEP_AP %s" % ap_note)

    os.makedirs(out_dir, exist_ok=True)
    step_path = os.path.join(out_dir, "%s.STEP" % name)
    ok, detail = save_routes(doc, step_path)
    log("STEP_SAVE %s path=%s routes=%s" % ("OK" if ok else "FAILED",
                                            step_path, detail))
    res = {"ok": False, "product_name": name, "source_asm": asm_path,
           "components_in_asm": ncomp, "step_path": step_path, "routes": detail}
    if not ok:
        res["error"] = "STEP_SAVE_FAILED"
        _dump(report, res)
        return EXIT_SAVE_FAILED, res

    st = read_step_stats(step_path)
    res["step"] = st
    log("STEP_STATS size=%s iso=%s occ=%d product=%d shell=%d ap=%s"
        % (st.get("size_bytes"), st.get("iso_header"), st.get("n_occurrence"),
           st.get("n_product"), st.get("n_shell"), st.get("step_ap")))

    if also_native:
        native = os.path.join(out_dir, "%s.SLDASM" % name)
        ok2 = N.save_as(doc, native)
        res["native_path"] = native if ok2 else None
        log("NATIVE_SAVE %s path=%s" % ("OK" if ok2 else "FAILED", native))

    if parts_dir:
        done, failed = export_parts(sw, doc, parts_dir)
        res["parts_step"] = {"dir": parts_dir, "exported": [d[0] for d in done],
                             "failed": failed}
        log("PARTS_STEP ok=%d failed=%d dir=%s" % (len(done), len(failed),
                                                   parts_dir))

    if not st.get("iso_header"):
        res["error"] = "STEP_NOT_ISO"
    elif st.get("n_occurrence", 0) <= 0:
        res["error"] = "STEP_FLATTENED"
    else:
        res["ok"] = True
    _dump(report, res)
    if not res["ok"]:
        log("FATAL STEP_INVALID %s —— 导出的不是可编辑装配体 STEP"
            % res["error"])
        return EXIT_INVALID, res
    log("STEP_DELIVERED %s" % step_path)
    return EXIT_OK, res


def _dump(report, res):
    if not report:
        return
    try:
        d = os.path.dirname(report)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(report, "w", encoding="utf-8") as fh:
            json.dump(res, fh, ensure_ascii=False, indent=1)
    except OSError as exc:
        log("WARN 报告写不进去：%s" % exc)


def selftest() -> int:
    """离线自检：不连 SW，只验命名闸与 STEP 结构判定。"""
    bad = []
    for n in ("assembly_v5", "assembly", "asm_final", "model_3", "v2", "  ", ""):
        if bad_name(n) is None:
            bad.append("过程名 %r 没被拦住" % n)
    for n in ("电脑机箱", "ATX中塔机箱", "轴承座 6204"):
        if bad_name(n) is not None:
            bad.append("产品名 %r 被误拦：%s" % (n, bad_name(n)))

    tmp = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "..", "_tmp_step_probe.step")
    tmp = os.path.abspath(tmp)
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("ISO-10303-21;\nHEADER;\nFILE_NAME('电脑机箱');\n"
                 "FILE_DESCRIPTION (( 'STEP AP214' ), '1' );\n"
                 "FILE_SCHEMA (( 'CONFIG_CONTROL_DESIGN' ));\n"
                 "ENDSEC;\nDATA;\n"
                 "#1 = PRODUCT('底板','底板','',#2);\n"
                 "#2 = NEXT_ASSEMBLY_USAGE_OCCURRENCE('1','','',#3,#4,'');\n"
                 "#3 = NEXT_ASSEMBLY_USAGE_OCCURRENCE('2','','',#3,#4,'');\n"
                 "#4 = CLOSED_SHELL('',(#5));\n"
                 "ENDSEC;\nEND-ISO-10303-21;\n")
    st = read_step_stats(tmp)
    if not st.get("iso_header"):
        bad.append("ISO 头没识别")
    if st.get("n_occurrence") != 2:
        bad.append("装配层级数错：%s" % st.get("n_occurrence"))
    if st.get("step_ap") != "AP214":
        bad.append("AP 识别错：%s（FILE_DESCRIPTION 里写的 STEP AP214）"
                   % st.get("step_ap"))
    # 被拍平的 STEP（无 NEXT_ASSEMBLY_USAGE_OCCURRENCE）必须能被认出来：
    # 那种文件导入后只有一个整体，改不动零件。
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("ISO-10303-21;\nHEADER;\n"
                 "FILE_DESCRIPTION (( 'STEP AP203' ), '1' );\nENDSEC;\n"
                 "DATA;\n#1 = PRODUCT('整体','整体','',#2);\n"
                 "#2 = CLOSED_SHELL('',(#3));\nENDSEC;\nEND-ISO-10303-21;\n")
    flat = read_step_stats(tmp)
    if flat.get("n_occurrence") != 0:
        bad.append("拍平 STEP 没被识别（occ=%s）" % flat.get("n_occurrence"))
    os.replace(tmp, tmp + ".prev") if os.path.isfile(tmp) else None

    if bad:
        for b in bad:
            sys.stderr.write("  FAIL %s\n" % b)
        return 1
    sys.stderr.write("export_step selftest OK\n")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="装配体 → 可编辑 STEP（产品中文名）")
    ap.add_argument("assembly", nargs="?", help="源 .SLDASM")
    ap.add_argument("--name", help="交付产品名（中文），如 电脑机箱")
    ap.add_argument("--from-contract", help="从合同的 job.name 取产品名")
    ap.add_argument("--out-dir", default=".", help="交付目录")
    ap.add_argument("--also-native", action="store_true",
                    help="同时把原生 SLDASM 存成产品名")
    ap.add_argument("--report", help="落盘 json 报告")
    ap.add_argument("--parts-dir",
                    help="同时把每个零件逐个导出成 STEP（可单独打开改尺寸）")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    if not a.assembly or (not a.name and not a.from_contract):
        sys.stderr.write("ERROR 需要 <assembly> 且 --name 或 --from-contract\n")
        return EXIT_SAVE_FAILED
    rc, _ = run(a.assembly, a.name or "", a.out_dir, a.also_native,
                a.report, a.from_contract, a.parts_dir)
    return rc


if __name__ == "__main__":
    sys.exit(main())
