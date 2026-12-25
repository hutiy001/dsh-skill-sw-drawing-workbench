#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sw_model_router.py — SW工作台模型调用记录器（2026-12-01 降级）

**2026-12-01 用户拍板**：「sw工作台一律只使用我选择的模型，不要四个模型了」。

历史沿革：
- 本脚本原为「四模型白名单 + 八工位自动路由 + 升级切换」调度器；
- 2026-11-15 随 strata 删除收缩为三模型（llama/glm/deepseek）；
- 2026-12-01 整体废除模型白名单与自动路由——SW 工作台**只使用用户在
  当前会话中选定的模型**，用户选了什么就用什么，不替用户做模型选择。

本脚本因此降级为**纯记录器**：
- `record` 手动登记一次模型使用（对账事实；`ok=true` 真用了 /
  `ok=false` 如实记录没用的原因——不许伪造成功）；
- `use` 仅当用户当前选定本地 llama 时，确保它已加载（调 llama-local-autopilot
  技能的 lifecycle，端点/参数以那个技能为准，本脚本不再硬编码任何模型名）；
- `log-tail` / `log-clear` 对账与清空调用记录，不参与判定。

任何模型输出都不作为门禁结论，门禁只认 scripts/ 落盘证据（这条不变）。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

SKILL_ROOT = os.path.dirname(os.path.abspath(__file__))

ROUTER_LOG = os.path.join(
    os.path.expanduser("~"), ".dsh", "skills", "sw-drawing-workbench",
    "runtime", "router_calls.jsonl")

# 加载本地 llama 的唯一入口：llama-local-autopilot 技能的 lifecycle。
# 本脚本不硬编码 model_id——「用户选定的模型是什么」只有那个技能的
# config.json 是真源（2026-11-15 Gemma4/Hermes 硬编码就与现状对不上的教训）。
LIFECYCLE = os.path.expanduser(
    "~/.workbuddy/skills/llama-local-autopilot/scripts/llama_lifecycle.py")

EXIT_OK = 0
EXIT_INPUT = 2
EXIT_NO_LIFECYCLE = 7


def append_record(kind: str, model: str, task: str = "", ok: bool = True,
                  detail: str = "", elapsed_s: float | None = None) -> None:
    """追加一条调用记录。**永不抛异常**（日志失败不能影响主流程）。"""
    rec = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "kind": kind,              # session_record / local_use / log_clear
        "model": model,
        "task": task or "",
        "ok": bool(ok),
        "elapsed_s": elapsed_s,
        "detail": (detail or "")[:300],
        "pid": os.getpid(),
    }
    try:
        os.makedirs(os.path.dirname(ROUTER_LOG), exist_ok=True)
        with open(ROUTER_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def read_calls(limit: int = 0) -> list:
    """读回调用记录（时间正序）。limit=0 表示全部。"""
    if not os.path.isfile(ROUTER_LOG):
        return []
    out = []
    try:
        with open(ROUTER_LOG, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
    except Exception:
        return out
    return out[-limit:] if limit else out


def _fail(code: int, msg: str, extra: dict | None = None) -> int:
    payload = {"ok": False, "error": msg}
    if extra:
        payload.update(extra)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


# ---------------- 记录（被动事实，不选模型） ----------------

def cmd_record(args) -> int:
    """登记一次模型使用。模型名由调用方（agent）按用户当前会话的实际模型填写。"""
    if not args.model:
        return _fail(EXIT_INPUT, "必须给 --model（当前会话实际使用的模型名）")
    if not args.ok:
        # 没真用也要如实登记：ok=false 就是「如实承认没调」，这本身是记录器存在的意义
        append_record("session_record", args.model, task=args.task or "",
                      ok=False, detail=args.detail or "未实际调用，如实登记")
        print(json.dumps({"ok": True, "recorded": False,
                          "note": "已如实登记「未调用」，不伪造成功"},
                         ensure_ascii=False, indent=2))
        return EXIT_OK
    append_record("session_record", args.model, task=args.task or "",
                  ok=True, detail=args.detail or "", elapsed_s=args.elapsed_s)
    print(json.dumps({"ok": True, "recorded": True, "model": args.model,
                      "task": args.task or ""}, ensure_ascii=False, indent=2))
    return EXIT_OK


# ---------------- 加载本地模型（仅当用户选定的是本地 llama） ----------------

def cmd_use(args) -> int:
    """确保本地 llama 已加载。模型 key 由用户当前选择决定（config.json 真源）。"""
    if not os.path.isfile(LIFECYCLE):
        return _fail(EXIT_NO_LIFECYCLE,
                     "找不到 llama_lifecycle.py：%s" % LIFECYCLE,
                     {"hint": "本地模型接入以 llama-local-autopilot 技能为准"})
    cmd = [sys.executable, LIFECYCLE, "use", "--model", args.model]
    if args.no_wait:
        cmd.append("--no-wait")
    env = {**os.environ, "PYTHONUTF8": "1"}
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=600, env=env)
    except Exception as e:
        return _fail(EXIT_INPUT, "调用 lifecycle 失败: %s" % e)
    try:
        out = proc.stdout.decode("utf-8", "replace")
    except Exception:
        out = ""
    append_record("local_use", args.model, ok=(proc.returncode == 0),
                  detail=("rc=%d %s" % (proc.returncode, out.strip()[:200])))
    print(out or json.dumps({"ok": proc.returncode == 0,
                             "rc": proc.returncode}, ensure_ascii=False))
    return proc.returncode


def cmd_log_tail(args) -> int:
    """读回模型调用记录——对账用，不参与判定。"""
    calls = read_calls(limit=args.limit or 0)
    if not calls:
        print(json.dumps({
            "ok": True, "count": 0, "log": ROUTER_LOG,
            "note": "没有任何模型调用记录。若本轮 SW 任务全程没登记，"
                    "汇报时须如实承认未使用任何模型。",
        }, ensure_ascii=False, indent=2))
        return EXIT_OK

    by_model = {}
    by_kind = {}
    for c in calls:
        by_model[c.get("model", "?")] = by_model.get(c.get("model", "?"), 0) + 1
        by_kind[c.get("kind", "?")] = by_kind.get(c.get("kind", "?"), 0) + 1

    report = {
        "ok": True,
        "count": len(calls),
        "log": ROUTER_LOG,
        "by_model": by_model,
        "by_kind": by_kind,
        "first": calls[0].get("ts"),
        "last": calls[-1].get("ts"),
        "calls": calls if args.verbose else calls[-20:],
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_log_clear(args) -> int:
    """清空调用记录（新一轮任务开工前用）。"""
    try:
        if os.path.isfile(ROUTER_LOG):
            os.remove(ROUTER_LOG)
        print(json.dumps({"ok": True, "cleared": True, "log": ROUTER_LOG},
                         ensure_ascii=False, indent=2))
        return EXIT_OK
    except Exception as e:
        return _fail(EXIT_INPUT, "清空失败: %s" % e)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(
        description="SW工作台模型调用记录器（2026-12-01 起：只记录用户选定模型的调用，不选模型）")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("record", help="登记一次模型使用（对账事实）")
    s.add_argument("--model", required=True, help="当前会话实际使用的模型名")
    s.add_argument("--task", help="工位（W0–W7）或用途")
    s.add_argument("--ok", action="store_true", help="是否真的调用了（没调也要登记 ok=false）")
    s.add_argument("--detail", help="这次调用做了什么")
    s.add_argument("--elapsed-s", dest="elapsed_s", type=float)
    s.set_defaults(fn=cmd_record)

    s = sub.add_parser("use", help="确保本地 llama 已加载（仅当用户选定本地模型时）")
    s.add_argument("--model", required=True, help="config.json 里的 models key（如 llama/qwenpaw）")
    s.add_argument("--no-wait", dest="no_wait", action="store_true")
    s.set_defaults(fn=cmd_use)

    s = sub.add_parser("log-tail", help="读回模型调用记录（对账用）")
    s.add_argument("--limit", type=int, default=0, help="只看最近 N 条，0=全部")
    s.add_argument("--verbose", action="store_true", help="输出全部明细")
    s.set_defaults(fn=cmd_log_tail)

    s = sub.add_parser("log-clear", help="清空调用记录（新一轮开工前用）")
    s.set_defaults(fn=cmd_log_clear)

    args = p.parse_args(argv)
    return int(args.fn(args) or 0)


if __name__ == "__main__":
    sys.exit(main())