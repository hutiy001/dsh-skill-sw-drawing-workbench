#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""人工目视签认：把「必须人眼看」从一句嘱咐变成一条可复核的证据。

为什么需要这个文件
------------------
`review/visual.json` 里的 `PREVIEW_OK` 由渲染器 `render_preview.py` 自己写。
它证明的是「图生成了、且不是白图」，**不证明有人看过**。6204 事故（两个
同心光环四绿全过）就是从这个缝里漏过去的：用户一秒钟看出不对，流水线一路
绿灯，因为七道门禁验证的全是「装配是否自洽」，而一个画错但自洽的东西在
装配层面完全合法。

本工具只做一件事：把「谁、何时、看了哪张图、看到了什么、结论」落成
`review/visual_review.json`，并把图片的 sha256 钉进去。判官
`verify_visual.py` 独立复核它（不 import 本文件），图一旦变的签认自动失效。

刻意不做的事
------------
- 不判断图对不对（机器判不了，这就是要人看的原因）；
- 不调用 verify_visual.py（生产证据的脚本不该顺手给自己发合格证）；
- 不在没有图的时候允许签认（没图签个字，比不签更坏）。

用法
----
  python scripts/visual_signoff.py --queue RUN [RUN ...]
  python scripts/visual_signoff.py --sign RUN --reviewer "human:张三" \\
      --verdict pass --finding "左右轴承座同轴" --finding "无悬空件"
  python scripts/visual_signoff.py --sign RUN --reviewer "agent:claude" \\
      --method agent_vision --verdict pass --finding "六个视图均已逐个查看"
  python scripts/visual_signoff.py --selftest

退出码
------
  0    成功
  110  没有 preview.png（没图不能签）
  111  findings 为空 / 每条不足 4 个有效字符（空签）
  112  reviewer 不合格（裸词 / 无主体名 / 与 method 不一致）
  113  verdict 非法 / 失败却没写 problem
  114  已存在签认且未加 --force（改签须显式）
  1    参数或读写错误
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
EXIT_NO_IMAGE = 110
EXIT_EMPTY_FINDINGS = 111
EXIT_BAD_REVIEWER = 112
EXIT_BAD_VERDICT = 113
EXIT_ALREADY_SIGNED = 114

TOOL = "visual_signoff.py/1"

# 主体前缀白名单：签认必须能定位到「谁」。裸词（auto / self / agent）一律拒绝，
# 因为「自动通过」不是看一眼，而「agent」是谁也说不清。
REVIEWER_RE = re.compile(r"^(human|user|agent):(\S{2,})$")
METHOD_PREFIX = {"human_eye": ("human", "user"), "agent_vision": ("agent",)}

# 一条 finding 至少要有这么多有效字符。挡的是 "ok" / "√" / "看了" 这类空签。
MIN_FINDING_CHARS = 4


# ---------------------------------------------------------------------------
# 基础件
# ---------------------------------------------------------------------------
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


def _write_json(path, obj):
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def find_preview(run_dir):
    """按 dirs × 文件名的规矩找 preview.png（与总线契约同口径）。"""
    for d in ("review", ".", "export"):
        p = os.path.join(run_dir, d, logio.PREVIEW_PNG)
        if os.path.isfile(p):
            return p
    return None


def review_path(run_dir):
    return os.path.join(run_dir, "review", logio.EVIDENCE_VISUAL_REVIEW)


def run_id_of(run_dir):
    p = os.path.join(run_dir, "cad_job.yaml")
    try:
        import yaml

        with open(p, "r", encoding="utf-8") as fh:
            doc = yaml.safe_load(fh) or {}
        jid = ((doc.get("job") or {}).get("id") or "").strip()
        if jid:
            return jid
    except Exception:
        pass
    return os.path.basename(os.path.abspath(run_dir))


# ---------------------------------------------------------------------------
# 校验（这些函数就是判官 verify_visual.py 会独立重写一遍的东西）
# ---------------------------------------------------------------------------
def validate_reviewer(reviewer, method):
    """返回问题描述，空串表示合格。"""
    if not reviewer or not reviewer.strip():
        return "reviewer 为空"
    m = REVIEWER_RE.match(reviewer.strip())
    if not m:
        return ("reviewer=%r 不合格：必须是 `human:主体` / `user:主体` / `agent:主体`，"
                "裸词（auto / self / agent）不算签认" % reviewer)
    allowed = METHOD_PREFIX.get(method)
    if allowed and m.group(1) not in allowed:
        return ("reviewer=%r 与 method=%s 不一致：人眼签认必须由 human:/user: 落笔，"
                "机器看图必须标 agent_vision" % (reviewer, method))
    return ""


def validate_findings(findings):
    """挡空签。返回问题描述，空串表示合格。"""
    if not findings:
        return ("没有 findings：签认必须写清「看到了什么」，"
                "否则它和「没看」在证据上无法区分")
    bad = []
    for i, f in enumerate(findings):
        s = re.sub(r"[\s\W_]+", "", str(f or ""))
        if len(s) < MIN_FINDING_CHARS:
            bad.append("第 %d 条 %r 有效字符不足 %d 个" % (i + 1, f, MIN_FINDING_CHARS))
    if bad:
        return "；".join(bad)
    return ""


def build_review(run_dir, reviewer, method, verdict, findings, problem="",
                 supersedes=None):
    """拼签认记录。不做 I/O 之外的判断，便于自检。"""
    img = find_preview(run_dir)
    payload = {
        "status": "SIGNED",
        "verdict": verdict,
        "reviewer": reviewer.strip(),
        "method": method,
        "signed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "run_id": run_id_of(run_dir),
        "image": None,
        "image_sha256": None,
        "image_bytes": None,
        "image_mtime": None,
        "findings": [str(f).strip() for f in findings],
        "problem": (problem or "").strip(),
        "tool": TOOL,
    }
    if img:
        st = os.stat(img)
        payload["image"] = os.path.relpath(img, run_dir).replace("\\", "/")
        payload["image_sha256"] = sha256_of(img)
        payload["image_bytes"] = st.st_size
        payload["image_mtime"] = int(st.st_mtime)
    if supersedes:
        payload["supersedes"] = supersedes
    return payload


def inspect(run_dir):
    """给队列用：这个运行目录的签认现在是什么状态。不写任何文件。"""
    img = find_preview(run_dir)
    rv = _read_json(review_path(run_dir))
    out = {
        "run_dir": os.path.abspath(run_dir),
        "run_id": run_id_of(run_dir),
        "image": os.path.relpath(img, run_dir).replace("\\", "/") if img else None,
        "image_sha256": sha256_of(img) if img else None,
        "state": "unsigned",
        "detail": "",
        "reviewer": None,
        "signed_at": None,
        "verdict": None,
    }
    if not img:
        out["state"] = "no_image"
        out["detail"] = "没有 preview.png —— 没人看得见的东西不能签认"
        return out
    if not rv:
        out["detail"] = "未签认（占比最高的失败形态：图有了，没人看）"
        return out
    out["reviewer"] = rv.get("reviewer")
    out["signed_at"] = rv.get("signed_at")
    out["verdict"] = rv.get("verdict")
    signed = rv.get("image_sha256")
    if not signed:
        out["state"] = "malformed"
        out["detail"] = "签认记录里没有 image_sha256 —— 无法确认签的是哪张图"
        return out
    if signed != out["image_sha256"]:
        out["state"] = "stale"
        out["detail"] = ("图已重渲染（签认 sha256=%s… 现为 %s…），"
                         "签认失效，必须重新看图" % (signed[:12], out["image_sha256"][:12]))
        return out
    if rv.get("verdict") != "pass":
        out["state"] = "rejected"
        out["detail"] = "签认结论为不通过：%s" % (rv.get("problem") or "(未写原因)")
        return out
    out["state"] = "signed_ok"
    out["detail"] = "签认有效"
    return out


# ---------------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------------
def cmd_queue(runs):
    rows = [inspect(r) for r in runs]
    if not rows:
        sys.stderr.write("没有给出运行目录\n")
        return 1
    label = {"unsigned": "未签认", "no_image": "无图", "stale": "图已变",
             "rejected": "不通过", "malformed": "记录残缺", "signed_ok": "有效"}
    print("%-22s %-10s %-8s %-22s %s" % ("run", "id", "状态", "签认人", "说明"))
    print("-" * 92)
    for r in rows:
        print("%-22s %-10s %-8s %-22s %s" % (
            os.path.basename(r["run_dir"])[:22], (r["run_id"] or "")[:10],
            label.get(r["state"], r["state"]), (r["reviewer"] or "-")[:22],
            r["detail"][:52]))
    need = [r for r in rows if r["state"] != "signed_ok"]
    print("\n%d 个运行目录：需处理 %d 个" % (len(rows), len(need)))
    for r in need:
        if r["image"]:
            print("  待看：%s" % os.path.join(r["run_dir"], r["image"].replace("/", os.sep)))
    # 队列是给人看的清单，存在待办不等于失败；「有没有人签」由判官说。
    return EXIT_OK


def cmd_sign(args):
    run = args.sign
    if not os.path.isdir(run):
        sys.stderr.write("不是目录：%s\n" % run)
        return 1
    img = find_preview(run)
    if not img:
        sys.stderr.write("[110] 没有 %s：先跑 render_preview.py 出图，再签认。\n"
                         "      没图签字比不签更坏 —— 它会让「有人看过」变成一句谎话。\n"
                         % logio.PREVIEW_PNG)
        return EXIT_NO_IMAGE

    verdict = (args.verdict or "").strip().lower()
    if verdict not in ("pass", "fail"):
        sys.stderr.write("[113] --verdict 只接受 pass / fail，收到 %r\n" % args.verdict)
        return EXIT_BAD_VERDICT
    if verdict == "fail" and not (args.problem or "").strip():
        sys.stderr.write("[113] 判不通过必须写 --problem：只说「不行」等于让人去猜。\n")
        return EXIT_BAD_VERDICT

    bad = validate_reviewer(args.reviewer or "", args.method)
    if bad:
        sys.stderr.write("[112] %s\n" % bad)
        return EXIT_BAD_REVIEWER

    bad = validate_findings(args.finding or [])
    if bad:
        sys.stderr.write("[111] %s\n" % bad)
        return EXIT_EMPTY_FINDINGS

    path = review_path(run)
    old = _read_json(path)
    if old and not args.force:
        sys.stderr.write("[114] 已存在签认（%s, %s），改签必须加 --force。\n"
                         "      覆盖会把旧签认记进 supersedes，但「悄悄改结论」不该是默认行为。\n"
                         % (old.get("reviewer"), old.get("signed_at")))
        return EXIT_ALREADY_SIGNED

    payload = build_review(run, args.reviewer, args.method, verdict,
                          args.finding, args.problem,
                          supersedes=old if old else None)
    _write_json(path, payload)
    print("签认已落盘：%s" % path)
    print("  reviewer=%s  method=%s  verdict=%s" % (payload["reviewer"],
                                                    payload["method"], verdict))
    print("  图=%s  sha256=%s…" % (payload["image"], (payload["image_sha256"] or "")[:16]))
    print("  看到了：%s" % " / ".join(payload["findings"]))
    print("\n下一步：python scripts/verify_visual.py %s   # 独立复核这份签认" % run)
    return EXIT_OK


# ---------------------------------------------------------------------------
# 自检：这道工具自己必须能红
# ---------------------------------------------------------------------------
def run_selftest():
    import shutil
    import tempfile

    results = []

    def case(name, ok, ev=""):
        results.append((name, bool(ok), ev))

    tmp = tempfile.mkdtemp(prefix="vs-")
    # 子命令会往 stdout/stderr 打提示与拒绝理由，自检过程本身要静音，
    # 否则真正的 PASS/FAIL 行会被几十行提示淹没。
    _so, _se = sys.stdout, sys.stderr
    try:
        import io

        sys.stdout, sys.stderr = io.StringIO(), io.StringIO()
        # 1) 没有图 → 拒绝
        d0 = os.path.join(tmp, "no_img")
        os.makedirs(os.path.join(d0, "review"))
        case("负向：无 preview.png 时签认被拒（110）",
             cmd_sign(argparse.Namespace(sign=d0, reviewer="human:zhang",
                                         method="human_eye", verdict="pass",
                                         finding=["看了"], problem="", force=False))
             == EXIT_NO_IMAGE, "")

        d1 = os.path.join(tmp, "img")
        os.makedirs(os.path.join(d1, "review"))
        png = os.path.join(d1, "review", logio.PREVIEW_PNG)
        with open(png, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n" + b"fakepixels" * 10)

        # 2) 空签 → 拒绝
        def ns(**kw):
            base = dict(sign=d1, reviewer="human:zhang", method="human_eye",
                        verdict="pass", finding=["看了"], problem="", force=False)
            base.update(kw)
            return argparse.Namespace(**base)
        case("负向：finding 只有「看了」→ 空签被拒（111）",
             cmd_sign(ns(finding=["看了"])) == EXIT_EMPTY_FINDINGS, "")
        case("负向：没有 finding → 空签被拒（111）",
             cmd_sign(ns(finding=[])) == EXIT_EMPTY_FINDINGS, "")

        # 3) 裸词当签认人 → 拒绝
        case("负向：reviewer=auto → 被拒（112）",
             cmd_sign(ns(reviewer="auto")) == EXIT_BAD_REVIEWER, "")
        case("负向：reviewer=agent（无主体）→ 被拒（112）",
             cmd_sign(ns(reviewer="agent")) == EXIT_BAD_REVIEWER, "")
        case("负向：人眼签认却标 agent_vision → 不一致被拒（112）",
             cmd_sign(ns(reviewer="human:zhang", method="agent_vision"))
             == EXIT_BAD_REVIEWER, "")

        # 4) 判不通过却不写原因 → 拒绝
        case("负向：verdict=fail 但没写 problem → 被拒（113）",
             cmd_sign(ns(verdict="fail", problem="")) == EXIT_BAD_VERDICT, "")

        # 5) 正常签认 → 落盘且能读回
        rc = cmd_sign(ns(finding=["左右轴承座同轴", "无悬空件"]))
        rv = _read_json(os.path.join(d1, "review", logio.EVIDENCE_VISUAL_REVIEW))
        case("正向：合格签认落盘（0）", rc == EXIT_OK and rv is not None, "rc=%s" % rc)
        case("正向：签认钉住了图片 sha256",
             rv and rv.get("image_sha256") == sha256_of(png), "")
        case("正向：inspect 认出「有效」", inspect(d1)["state"] == "signed_ok",
             inspect(d1)["state"])

        # 6) 重复签认 → 拒绝；--force 才覆盖且留 supersedes
        case("负向：重复签认被拒（114）",
             cmd_sign(ns(finding=["再次逐视图确认"])) == EXIT_ALREADY_SIGNED, "")
        shutil.copyfile(png, png + ".bak")
        with open(png, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n" + b"NEWPIXELS" * 10)
        rc2 = cmd_sign(ns(force=True, finding=["重新看了新图"]))
        rv2 = _read_json(os.path.join(d1, "review", logio.EVIDENCE_VISUAL_REVIEW))
        case("正向：--force 改签成功且旧签进 supersedes",
             rc2 == EXIT_OK and (rv2 or {}).get("supersedes", {}).get("reviewer")
             == "human:zhang", "rc=%s" % rc2)

        # 7) 图被换掉 → 签认自动失效（这一条是整个机制的意义所在）
        with open(png, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n" + b"THIRD_PIXELS" * 10)
        st = inspect(d1)
        case("负向：重渲染后签认变 stale（不得继续算通过）",
             st["state"] == "stale", st["state"])

        # 8) 判不通过 → rejected
        _write_json(os.path.join(d1, "review", logio.EVIDENCE_VISUAL_REVIEW),
                    build_review(d1, "human:li", "human_eye", "fail",
                                 ["左端盖明显偏心"], problem="左端盖偏心 3mm"))
        st = inspect(d1)
        case("负向：签认结论 fail → rejected",
             st["state"] == "rejected", st["state"])

        # 9) 无图目录的 inspect
        case("负向：无图目录 inspect 报 no_image", inspect(d0)["state"] == "no_image", "")
    finally:
        sys.stdout, sys.stderr = _so, _se
        shutil.rmtree(tmp, ignore_errors=True)

    fails = [r for r in results if not r[1]]
    for name, ok, ev in results:
        print("  %s %s%s" % ("PASS" if ok else "FAIL", name,
                             ("  [%s]" % ev) if ev else ""))
    print()
    if fails:
        print("VISUAL_SIGNOFF_SELFTEST_FAILED %d/%d" % (len(fails), len(results)))
        return 1
    print("VISUAL_SIGNOFF_SELFTEST_OK %d/%d" % (len(results), len(results)))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="人工目视签认")
    ap.add_argument("--queue", nargs="+", metavar="RUN", help="列出待签认清单")
    ap.add_argument("--sign", metavar="RUN", help="为某运行目录写签认")
    ap.add_argument("--reviewer", help="签认人，形如 human:张三 / agent:claude")
    ap.add_argument("--method", default="human_eye",
                    choices=["human_eye", "agent_vision"], help="看图方式")
    ap.add_argument("--verdict", help="pass / fail")
    ap.add_argument("--finding", action="append", default=[],
                    help="看到了什么（可多次给，至少一条）")
    ap.add_argument("--problem", default="", help="verdict=fail 时必填")
    ap.add_argument("--force", action="store_true", help="覆盖已有签认（旧签进 supersedes）")
    ap.add_argument("--selftest", action="store_true", help="跑自检")
    args = ap.parse_args(argv)

    if args.selftest:
        return run_selftest()
    if args.queue:
        return cmd_queue(args.queue)
    if args.sign:
        return cmd_sign(args)
    ap.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
