#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fixture 哈希保护闸：仓库内样例工程与测试夹具的运行态污染防线。

背景（PR #26 审查意见 3/5）：selftest 与真机门禁跑分时曾把 contract_fingerprint.json
（内含本机绝对路径）、review/*.json 等运行态输出写回 assets/sample_job 与
assets/workbench_fixtures，把机器数据带进了提交。本脚本对这两个目录（外加
partlib/index.template.json）逐文件算 SHA256，与仓库内登记的 manifest 比对：

    python scripts/check_fixtures.py            # 校验（CI 与每次自检后跑）
    python scripts/check_fixtures.py --update   # 仅在有意变更 fixture 时重新登记

哈希对**归一化换行**后的字节计算（CRLF/CR → LF）：git autocrlf 与不同工具链会让
同一内容的文件在磁盘上行尾漂移，逐字节哈希会把行尾噪声误报成污染（PR #26 实测踩到）。

退出码：0=一致；10=哈希不符；11=文件缺失；12=多出未登记文件；13=manifest 缺失。
"""
import hashlib
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
MANIFEST = os.path.join(ROOT, "assets", "fixture_hashes.json")
WATCH_ROOTS = ["assets/sample_job", "assets/workbench_fixtures"]
WATCH_FILES = ["partlib/index.template.json"]


def _iter_watch():
    for rel in WATCH_FILES:
        p = os.path.join(ROOT, rel.replace("/", os.sep))
        if os.path.isfile(p):
            yield rel, p
    for root_rel in WATCH_ROOTS:
        base = os.path.join(ROOT, root_rel.replace("/", os.sep))
        for dirpath, _dirs, files in os.walk(base):
            for fn in files:
                full = os.path.join(dirpath, fn)
                rel = os.path.relpath(full, ROOT).replace(os.sep, "/")
                yield rel, full


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        data = fh.read()
    h.update(data.replace(b"\r\n", b"\n").replace(b"\r", b"\n"))
    return h.hexdigest()


def update():
    manifest = {rel: _sha256(p) for rel, p in sorted(_iter_watch())}
    with open(MANIFEST, "w", encoding="utf-8") as fh:
        json.dump({"comment": "fixture 运行态污染防线：check_fixtures.py 校验",
                   "hashes": manifest}, fh, ensure_ascii=False, indent=1, sort_keys=True)
    print("FIXTURE_MANIFEST_UPDATED %d 个文件已登记" % len(manifest))
    return 0


def verify():
    if not os.path.isfile(MANIFEST):
        print("FIXTURE_MANIFEST_MISSING —— manifest 未登记，先跑 --update 生成")
        return 13
    with open(MANIFEST, encoding="utf-8") as fh:
        want = json.load(fh).get("hashes", {})
    bad, missing, extra = [], [], []
    seen = set()
    for rel, p in _iter_watch():
        seen.add(rel)
        if rel not in want:
            extra.append(rel)
        elif _sha256(p) != want[rel]:
            bad.append(rel)
    for rel in want:
        if rel not in seen:
            missing.append(rel)
    if bad:
        print("FIXTURE_HASH_MISMATCH:")
        for r in bad:
            print("  ~ " + r)
    if missing:
        print("FIXTURE_MISSING:")
        for r in missing:
            print("  - " + r)
    if extra:
        print("FIXTURE_UNREGISTERED（多出或应重新登记）:")
        for r in extra:
            print("  + " + r)
    if bad:
        return 10
    if missing:
        return 11
    if extra:
        return 12
    print("FIXTURES_CLEAN %d 个文件与登记一致" % len(want))
    return 0


if __name__ == "__main__":
    sys.exit(update() if "--update" in sys.argv[1:] else verify())
