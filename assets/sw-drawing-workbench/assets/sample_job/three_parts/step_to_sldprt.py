# -*- coding: utf-8 -*-
"""把 STEP 转成真实 SLDPRT（用 SW2024 COM），并保留中文文件名。

只做一件事：LoadFile2 -> SaveAs3。中文路径是刻意保留的——上一轮 STEP 导出
就因为编码问题导致零件名全是 COMPOUND，这里要验证 SLDPRT 这条链路没问题。
"""
import os
import sys
import time

import win32com.client

HERE = os.path.dirname(os.path.abspath(__file__))
STEP_DIR = os.path.join(HERE, "step")
SRC_DIR = "C:/cad/source"

JOBS = [
    ("base_plate.step", "底座板.SLDPRT"),
    ("column.step", "立柱.SLDPRT"),
    ("flange_cap.step", "法兰盖.SLDPRT"),
]

os.makedirs(SRC_DIR, exist_ok=True)

t0 = time.time()
sw = win32com.client.Dispatch("SldWorks.Application")
sw.Visible = True
print("SW 连接 %.1fs  rev=%s" % (time.time() - t0, sw.RevisionNumber), flush=True)

# 关掉所有已开文档，避免残留状态
try:
    sw.CloseAllDocuments(True)
except Exception as exc:
    print("CloseAllDocuments:", exc, flush=True)

ok = 0
for step_name, part_name in JOBS:
    src = os.path.join(STEP_DIR, step_name)
    dst = os.path.join(SRC_DIR, part_name)
    if os.path.isfile(dst):
        os.remove(dst)

    t = time.time()
    # 注意：ISldWorks::LoadFile2 返回 Boolean，文档要从 ActiveDoc 取。
    # 直接把返回值当 ModelDoc2 用会报 'bool' object has no attribute 'SaveAs3'。
    loaded = sw.LoadFile2(src, "r")
    doc = sw.ActiveDoc
    if not loaded or doc is None:
        print("FAIL LoadFile2 %s loaded=%s doc=%s" % (step_name, loaded, doc),
              flush=True)
        continue

    ret = doc.SaveAs3(dst, 0, 1)  # 1 = swSaveAsOptions_Silent
    exists = os.path.isfile(dst)
    size = os.path.getsize(dst) if exists else 0
    print("%-16s -> %-14s ret=%s exists=%s %.1f KB  %.1fs"
          % (step_name, part_name, ret, exists, size / 1024.0, time.time() - t),
          flush=True)
    if exists and size > 1024:
        ok += 1
    sw.CloseDoc(doc.GetTitle)

print("\n成功 %d/%d" % (ok, len(JOBS)), flush=True)
print("输出目录:", SRC_DIR, flush=True)
for f in sorted(os.listdir(SRC_DIR)):
    print("  ", f, os.path.getsize(os.path.join(SRC_DIR, f)), "bytes")
sys.exit(0 if ok == len(JOBS) else 2)
