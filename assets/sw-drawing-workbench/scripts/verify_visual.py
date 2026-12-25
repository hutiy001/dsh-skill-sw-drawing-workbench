#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""目视闸判官：复核「有人看过这张图」这件事现在是否仍然成立。

它为什么必须单独存在
--------------------
在 v1.7.0 之前，目视这道闸的状态由渲染器 `render_preview.py` 自己写
（`PREVIEW_OK`），也就是说生产者兼任判官。这是登记在案的缺陷：它证明的
只是「图生成了、且不是白图」，而 6204 事故（两个同心光环四绿全过）里
**没有任何人**看过那张图。

本文件只读两样东西：人写的签认 `review/visual_review.json`、机器算的图片
哈希。它不 import `visual_signoff.py`（签认的校验逻辑在这里独立重写一遍），
也不进 SolidWorks —— 这就是本技能里**唯一一道证据不是自己采的闸**。

它答的问题只有四个
------------------
1. 有人签过吗？（没有 → VISUAL_UNSIGNED）
2. 签的是不是**现在这张图**？（图重渲染过 → VISUAL_STALE，签认失效）
3. 签认本身合格吗？（空签 / 裸词签认人 / 缺 sha256 → VISUAL_MALFORMED）
4. 结论是什么？（fail → VISUAL_REJECTED）

它答不了的问题：这张图对不对。那需要人（或能看图的 Agent）真的看一眼，
录进 findings。判官只保证「看过」这件事有据可查、且没被张冠李戴。

用法
----
  python scripts/verify_visual.py RUN_DIR [--report PATH]

退出码
------
  0    VISUAL_OK
  130  VISUAL_NO_IMAGE   没有 preview.png
  131  VISUAL_UNSIGNED   没有签认记录
  132  VISUAL_MALFORMED  签认结构/签认人/findings 不合格
  133  VISUAL_STALE      图已变，签认失效
  134  VISUAL_REJECTED   签认结论为不通过
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import logio  # noqa: E402

EXIT_OK = 0
EXIT_NO_IMAGE = 130
EXIT_UNSIGNED = 131
EXIT_MALFORMED = 132
EXIT_STALE = 133
EXIT_REJECTED = 134

VISUAL_OK = "VISUAL_OK"
VISUAL_NO_IMAGE = "VISUAL_NO_IMAGE"
VISUAL_UNSIGNED = "VISUAL_UNSIGNED"
VISUAL_MALFORMED = "VISUAL_MALFORMED"
VISUAL_STALE = "VISUAL_STALE"
VISUAL_REJECTED = "VISUAL_REJECTED"

STATUS_EXIT = {
    VISUAL_OK: EXIT_OK,
    VISUAL_NO_IMAGE: EXIT_NO_IMAGE,
    VISUAL_UNSIGNED: EXIT_UNSIGNED,
    VISUAL_MALFORMED: EXIT_MALFORMED,
    VISUAL_STALE: EXIT_STALE,
    VISUAL_REJECTED: EXIT_REJECTED,
}

# 与 visual_signoff.py 保持同一口径，但这里是**独立的一份实现**：
# 判官去 import 生产者的校验函数，就等于让被检验者出考卷。
REVIEWER_RE = re.compile(r"^(human|user|agent):(\S{2,})$")
METHOD_PREFIX = {"human_eye": ("human", "user"), "agent_vision": ("agent",)}
MIN_FINDING_CHARS = 4


def sha256_of(path):
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return None


def find_preview(run_dir):
    for d in ("review", ".", "export"):
        p = os.path.join(run_dir, d, logio.PREVIEW_PNG)
        if os.path.isfile(p):
            return p
    return None


def judge(run_dir):
    """纯判定。返回 (status, reason, checks, detail_dict)。不做 I/O 之外的副作用。"""
    checks = []
    detail = {}

    def chk(cid, ok, why=""):
        checks.append({"id": cid, "ok": bool(ok), "detail": why})
        return ok

    review_path = os.path.join(run_dir, "review", logio.EVIDENCE_VISUAL_REVIEW)
    img = find_preview(run_dir)
    detail["review_path"] = os.path.relpath(review_path, run_dir).replace("\\", "/")
    detail["image"] = (os.path.relpath(img, run_dir).replace("\\", "/")
                       if img else None)

    # --- 1. 图必须存在：没图，签认就无从谈起 ---
    # 注意 detail 要跟着结论走：ok=True 却写着「找不到」，比不写更误导。
    if not chk("preview_present", img is not None,
               ("在 review/ 下找不到 %s" % logio.PREVIEW_PNG) if img is None
               else os.path.basename(img)):
        return VISUAL_NO_IMAGE, (
            "没有 %s：从头到尾没人看得见这个东西，目视闸不可能通过"
            % logio.PREVIEW_PNG), checks, detail

    now_hash = sha256_of(img)
    detail["image_sha256_now"] = now_hash
    detail["image_bytes"] = os.path.getsize(img)

    # --- 2. 签认必须存在 ---
    rv = _read_json(review_path)
    if not chk("review_present", rv is not None,
               ("没有 %s" % logio.EVIDENCE_VISUAL_REVIEW) if rv is None
               else "已读取 %s" % logio.EVIDENCE_VISUAL_REVIEW):
        return VISUAL_UNSIGNED, (
            "没有签认记录：图有了（%s），但没有任何人看过它 —— "
            "这正是 6204 事故的形态，四灯全绿而图是错的"
            % os.path.basename(img)), checks, detail

    detail["reviewer"] = rv.get("reviewer")
    detail["signed_at"] = rv.get("signed_at")
    detail["verdict"] = rv.get("verdict")
    detail["findings"] = rv.get("findings")

    # --- 3. 结构完整 ---
    missing = [k for k in ("status", "verdict", "reviewer", "signed_at",
                           "image_sha256", "findings") if not rv.get(k)]
    chk("structure_complete", not missing,
        "缺字段：%s" % "、".join(missing) if missing else "字段齐备")
    if missing:
        return VISUAL_MALFORMED, "签认记录缺字段：%s" % "、".join(missing), checks, detail

    # --- 4. 签认人必须是能定位的主体，不是「自动」 ---
    m = REVIEWER_RE.match(str(rv.get("reviewer", "")).strip())
    method = rv.get("method") or "human_eye"
    who_ok = bool(m) and (method not in METHOD_PREFIX
                          or m.group(1) in METHOD_PREFIX[method])
    chk("reviewer_identifiable", who_ok,
        "reviewer=%r method=%s" % (rv.get("reviewer"), method))
    if not who_ok:
        return VISUAL_MALFORMED, (
            "签认人 %r 不合格：必须是 human:/user:/agent: 加主体名，"
            "裸词（auto/self/agent）不算有人看过" % rv.get("reviewer")), checks, detail

    # --- 5. findings 不能是空签 ---
    good = []
    for f in (rv.get("findings") or []):
        if len(re.sub(r"[\s\W_]+", "", str(f or ""))) >= MIN_FINDING_CHARS:
            good.append(f)
    chk("findings_substantive", bool(good),
        "有效 finding %d/%d 条" % (len(good), len(rv.get("findings") or [])))
    if not good:
        return VISUAL_MALFORMED, (
            "签认没有实质 findings：它和「没看」在证据上无法区分"), checks, detail

    # --- 6. 签的是不是现在这张图（本闸的核心） ---
    signed_hash = rv.get("image_sha256")
    detail["image_sha256_signed"] = signed_hash
    same = signed_hash == now_hash
    chk("same_image", same,
        ("签认 %s… / 现图 %s…" % (str(signed_hash)[:12], str(now_hash)[:12])))
    if not same:
        return VISUAL_STALE, (
            "签认对应的图已被替换（签认 %s… 现图 %s…）：那次目视针对的不是现在这张图，"
            "签认作废，必须重新看图" % (str(signed_hash)[:12], str(now_hash)[:12])), \
            checks, detail

    # --- 7. 结论 ---
    if str(rv.get("verdict")).strip().lower() != "pass":
        return VISUAL_REJECTED, (
            "签认结论为不通过：%s" % (rv.get("problem") or "(未写原因)")), checks, detail
    chk("verdict_pass", True, "verdict=pass")

    return VISUAL_OK, ("签认有效：%s 于 %s 看过 %s，并记录了 %d 条所见"
                       % (rv.get("reviewer"), rv.get("signed_at"),
                          os.path.basename(img), len(good))), checks, detail


def main(argv=None):
    ap = argparse.ArgumentParser(description="目视闸判官：复核人工签认")
    ap.add_argument("run_dir", help="运行目录")
    ap.add_argument("--report", help="结论落盘路径（默认 review/visual_verdict.json）")
    args = ap.parse_args(argv)

    run_dir = os.path.abspath(args.run_dir)
    if not os.path.isdir(run_dir):
        sys.stderr.write("不是目录：%s\n" % run_dir)
        return 1

    status, reason, checks, detail = judge(run_dir)
    payload = {
        "status": status,
        "reason": reason,
        "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "checks": checks,
        "reviewer": detail.get("reviewer"),
        "signed_at": detail.get("signed_at"),
        "signed_verdict": detail.get("verdict"),
        "findings": detail.get("findings"),
        "image": detail.get("image"),
        "image_sha256_signed": detail.get("image_sha256_signed"),
        "image_sha256_now": detail.get("image_sha256_now"),
        "judge": "verify_visual.py",
    }
    out = args.report or os.path.join(run_dir, "review",
                                      logio.EVIDENCE_VISUAL_VERDICT)
    os.makedirs(os.path.dirname(os.path.abspath(out)) or ".", exist_ok=True)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")

    print("%s  %s" % (status, reason))
    for c in checks:
        print("  %s %s  %s" % ("OK " if c["ok"] else "NG ", c["id"], c["detail"]))
    print("-> %s" % out)
    return STATUS_EXIT.get(status, 1)


def selftest():
    """判官自己必须能红：六种状态都要造得出来。"""
    import shutil
    import tempfile

    results = []

    def case(name, ok, ev=""):
        results.append((name, bool(ok), ev))

    tmp = tempfile.mkdtemp(prefix="vv-")
    try:
        # 基准图的字节常量：good() 直接对它算哈希，不依赖临时目录的布局
        # （早先按路径算，少拼一层 review/ 就静默拿到 None，两个正例假红）。
        PNG_BYTES = b"\x89PNG\r\n\x1a\nAAA"
        PNG_HASH = hashlib.sha256(PNG_BYTES).hexdigest()

        def mk(name, png=True, review=None, png_bytes=PNG_BYTES):
            d = os.path.join(tmp, name)
            os.makedirs(os.path.join(d, "review"), exist_ok=True)
            if png:
                with open(os.path.join(d, "review", logio.PREVIEW_PNG), "wb") as fh:
                    fh.write(png_bytes)
            if review is not None:
                with open(os.path.join(d, "review", logio.EVIDENCE_VISUAL_REVIEW),
                          "w", encoding="utf-8") as fh:
                    json.dump(review, fh, ensure_ascii=False)
            return d

        def good(**kw):
            base = {
                "status": "SIGNED", "verdict": "pass", "reviewer": "human:zhang",
                "method": "human_eye", "signed_at": "2026-10-26T21:00:00+08:00",
                "image_sha256": PNG_HASH,
                "findings": ["左右轴承座同轴", "无悬空件"],
            }
            base.update(kw)
            return base

        d = mk("ok", review=good())
        st, why, _, _ = judge(d)
        case("正向：合格签认 → VISUAL_OK", st == VISUAL_OK, st)

        d = mk("noimg", png=False, review=good())
        st, why, _, _ = judge(d)
        case("负向：没有 preview.png → VISUAL_NO_IMAGE",
             st == VISUAL_NO_IMAGE, st)

        d = mk("unsigned")
        st, why, _, _ = judge(d)
        case("负向：没有签认 → VISUAL_UNSIGNED（图有、没人看）",
             st == VISUAL_UNSIGNED, st)

        d = mk("stale", review=good(image_sha256="0" * 64))
        st, why, _, _ = judge(d)
        case("负向：图被换掉 → VISUAL_STALE（签认作废）", st == VISUAL_STALE, st)
        case("负向：STALE 的理由必须点明「针对的不是现在这张图」",
             "不是现在这张图" in why, why[:60])

        d = mk("auto", review=good(reviewer="auto"))
        st, why, _, _ = judge(d)
        case("负向：reviewer=auto → VISUAL_MALFORMED", st == VISUAL_MALFORMED, st)

        d = mk("empty", review=good(findings=["ok", "√"]))
        st, why, _, _ = judge(d)
        case("负向：空签 findings=[ok,√] → VISUAL_MALFORMED",
             st == VISUAL_MALFORMED, st)

        d = mk("fail", review=good(verdict="fail", problem="左端盖偏心 3mm"))
        st, why, _, _ = judge(d)
        case("负向：签认结论 fail → VISUAL_REJECTED", st == VISUAL_REJECTED, st)

        d = mk("nohash", review={k: v for k, v in good().items()
                                 if k != "image_sha256"})
        st, why, _, _ = judge(d)
        case("负向：签认缺 image_sha256 → VISUAL_MALFORMED",
             st == VISUAL_MALFORMED, st)

        d = mk("methodmix", review=good(method="agent_vision"))
        st, why, _, _ = judge(d)
        case("负向：human: 签认却标 agent_vision → VISUAL_MALFORMED",
             st == VISUAL_MALFORMED, st)

        # 篡改：签认文件被换成损坏 JSON
        d = mk("broken")
        with open(os.path.join(d, "review", logio.EVIDENCE_VISUAL_REVIEW),
                  "w", encoding="utf-8") as fh:
            fh.write("{not json")
        st, why, _, _ = judge(d)
        case("负向：签认文件损坏 → VISUAL_UNSIGNED（fail-closed）",
             st == VISUAL_UNSIGNED, st)

        case("正向：每个状态都有独立退出码",
             len(set(STATUS_EXIT.values())) == len(STATUS_EXIT), "")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    fails = [r for r in results if not r[1]]
    for name, ok, ev in results:
        print("  %s %s%s" % ("PASS" if ok else "FAIL", name,
                             ("  [%s]" % ev) if ev else ""))
    print()
    if fails:
        print("VISUAL_JUDGE_SELFTEST_FAILED %d/%d" % (len(fails), len(results)))
        return 1
    print("VISUAL_JUDGE_SELFTEST_OK %d/%d" % (len(results), len(results)))
    return 0


if __name__ == "__main__":
    raise SystemExit(selftest() if "--selftest" in sys.argv else main())
